"""
conduit_dpdfnet.py -- DPDFNet noise suppression as a PipeWire node pair (started by the daemon).

DPDFNet (Ceva, 2025: DeepFilterNet2 + dual-path RNN blocks) ships as streaming ONNX models, not
as a LADSPA plugin, so this small process stands in for the filter-chain the other suppressors
use:

    <in name>  (Audio/Sink, FL FR)    pw-record --raw f32 48 kHz  --stdout-->  this process
    <out name> (Audio/Source, FL FR)  pw-play   --raw f32 48 kHz  <--stdin--   (mono model, both channels)

The daemon links them exactly like a filter-chain's capture / playback nodes.  Every 10 ms hop
the two channels are averaged, run through the model (the causal STFT / ONNX / overlap-add loop
from the dpdfnet package's StreamEnhancer, Apache-2.0, reimplemented here on numpy +
onnxruntime only so it needs no librosa), and written to both output channels.

  strength   the attenuation limit in dB, like DeepFilterNet's: the noisy signal is mixed back
             in at -<strength> dB (the dpdfnet package's apply_attn_limit, done per frame).
             Changed live: the daemon writes "strength <dB>" lines to this process's stdin.
  models     dpdfnet2 / dpdfnet8 (the 48 kHz "hr" builds), downloaded once from HuggingFace
             (Ceva-IP/DPDFNet) into ~/.cache/conduit/dpdfnet.  Until the model is ready the
             audio passes through unprocessed (never a dead mic).
  exits      when its stdin closes (the daemon went away) or either pw-cat process ends, and
             takes both with it, so its nodes never outlive it.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import signal
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

RATE = 48000
CHANNELS = 2
MODEL_FILES = {"dpdfnet2": "dpdfnet2_48khz_hr.onnx", "dpdfnet8": "dpdfnet8_48khz_hr.onnx"}
HF_URL = "https://huggingface.co/Ceva-IP/DPDFNet/resolve/main/onnx/{file}?download=true"
ATTN_FRAME_OFFSET = 4          # frames between a noisy spectrum and the enhanced one made from it
MAX_QUEUED_S = 0.25            # if pw-play falls this far behind, catch up (one hop, faded)
CUSHION_FRAMES = 2048          # ~43 ms primed into pw-play: a busy CPU doesn't starve it (crackle)
FADE = 48                      # 1 ms fade-in after a dropped hop: no click where audio was cut


def log(msg):
    print(f"conduit-dpdfnet: {msg}", file=sys.stderr, flush=True)


def model_dir() -> Path:
    d = os.environ.get("CONDUIT_DPDFNET_MODEL_DIR")
    if d:
        return Path(d)
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache) / "conduit" / "dpdfnet"


def ensure_model(name: str) -> Path:
    file = MODEL_FILES[name]
    path = model_dir() / file
    if path.is_file() and path.stat().st_size > 0:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    url = HF_URL.format(file=file)
    log(f"downloading {file} (once) from {url.split('?')[0]}")
    fd, tmp = tempfile.mkstemp(prefix=f".{file}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(url, timeout=60) as r:
            while chunk := r.read(1 << 20):
                out.write(chunk)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    log(f"saved {path}")
    return path


def vorbis_window(n):
    import numpy as np
    h = n / 2
    i = np.arange(n)
    s = np.sin(0.5 * np.pi * (i + 0.5) / h)
    return np.sin(0.5 * np.pi * s * s).astype(np.float32)


class Enhancer:
    """One mono stream through a DPDFNet streaming ONNX model, one hop at a time."""

    def __init__(self, onnx_path, session=None):
        import numpy as np
        self.np = np
        if session is None:
            import onnxruntime as ort
            opt = ort.SessionOptions()
            opt.intra_op_num_threads = 1
            opt.inter_op_num_threads = 1
            opt.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            session = ort.InferenceSession(str(onnx_path), sess_options=opt, providers=["CPUExecutionProvider"])
        self.s = session
        ins, outs = session.get_inputs(), session.get_outputs()
        self.in_spec, self.in_state = ins[0].name, ins[1].name
        self.out_spec, self.out_state = outs[0].name, outs[1].name
        bins = ins[0].shape[-2]
        self.win = int((bins - 1) * 2) if isinstance(bins, int) and bins > 1 else int(RATE * 0.02)
        self.hop = self.win // 2
        self.window = vorbis_window(self.win)
        meta = session.get_modelmeta().custom_metadata_map
        state = np.zeros(int(meta["state_size"]), dtype=np.float32)
        e, sp = int(meta["erb_norm_state_size"]), int(meta["spec_norm_state_size"])
        state[:e] = np.array([float(x) for x in meta["erb_norm_init"].split(",")], dtype=np.float32)
        state[e:e + sp] = np.array([float(x) for x in meta["spec_norm_init"].split(",")], dtype=np.float32)
        self.init_state = np.ascontiguousarray(state)
        self.alpha = 0.0
        self.reset()

    def reset(self):
        np = self.np
        self.state = self.init_state.copy()
        self.in_buf = np.zeros(self.win, dtype=np.float32)
        self.out_buf = np.zeros(self.win, dtype=np.float32)
        self.noisy = [None] * ATTN_FRAME_OFFSET           # the last few input spectra (attn limit)

    def set_strength(self, db: float):
        """Attenuation limit: mix the noisy signal back in at -db dB (>= ~100 dB: none)."""
        self.alpha = 0.0 if db >= 100 else float(10.0 ** (-max(0.0, db) / 20.0))

    def process_hop(self, x):
        """`hop` new mono samples in -> `hop` enhanced samples out."""
        np = self.np
        self.in_buf[:-self.hop] = self.in_buf[self.hop:]
        self.in_buf[-self.hop:] = x
        spec = np.fft.rfft(self.in_buf * self.window, n=self.win)
        ri = np.empty((1, 1, spec.shape[0], 2), dtype=np.float32)
        ri[0, 0, :, 0], ri[0, 0, :, 1] = spec.real, spec.imag
        enh, self.state = self.s.run([self.out_spec, self.out_state],
                                     {self.in_spec: ri, self.in_state: self.state})
        e = enh[0, 0]
        frame = e[:, 0] + 1j * e[:, 1]
        old = self.noisy.pop(0)
        self.noisy.append(spec)
        if self.alpha > 0.0 and old is not None:
            frame = self.alpha * old + (1.0 - self.alpha) * frame
        t = (np.fft.irfft(frame, n=self.win) * self.window).astype(np.float32)
        self.out_buf += t
        out = self.out_buf[:self.hop].copy()
        self.out_buf[:-self.hop] = self.out_buf[self.hop:]
        self.out_buf[-self.hop:] = 0.0
        return out


def _die_with_parent():
    """Children (pw-record / pw-play) get SIGTERM if this process dies, even by SIGKILL."""
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)    # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass


def pw_commands(in_name, out_name, description, latency="1024"):
    """`latency` in samples: 1024 is PipeWire's usual quantum.  (10 ms used to pull the whole
    audio graph down to tiny buffers, which crackles -- "pixelly" pops -- whenever the CPU is busy,
    e.g. right after a rebuild.)"""
    desc = description.replace('"', "'")
    common = ["--target", "0", "--rate", str(RATE), "--channels", str(CHANNELS), "--format", "f32",
              "--latency", latency, "--raw"]
    rec = ["pw-record", *common, "-P",
           f'{{ node.name = "{in_name}" node.description = "{desc}" media.name = "{desc}" '
           'media.class = Audio/Sink audio.position = [ FL FR ] node.autoconnect = false '
           'node.dont-reconnect = true }', "-"]
    play = ["pw-play", *common, "-P",
            f'{{ node.name = "{out_name}" node.description = "{desc}" media.name = "{desc}" '
            'media.class = Audio/Source audio.position = [ FL FR ] node.autoconnect = false '
            'node.dont-reconnect = true }', "-"]
    return rec, play


def queued_bytes(fd) -> int:
    """Bytes written to pw-play's stdin that it hasn't read yet."""
    try:
        import fcntl
        import termios
        buf = ctypes.c_int(0)
        fcntl.ioctl(fd, termios.FIONREAD, buf)
        return buf.value
    except (OSError, ImportError):
        return 0


class Pump:
    """Reads interleaved stereo f32 from `src_fd`, writes processed stereo f32 to `dst` (a
    binary file object).  The model is attached later (`enhancer`); until then it passes
    through."""

    def __init__(self, src_fd, dst, hop=480):
        import numpy as np
        self.np = np
        self.src, self.dst = src_fd, dst
        self.hop = hop
        self.enhancer = None
        self.strength = 100.0
        self.lock = threading.Lock()
        self.dropped = 0

    def attach(self, enhancer):
        with self.lock:
            enhancer.set_strength(self.strength)
            self.hop = enhancer.hop
            self.enhancer = enhancer

    def set_strength(self, db):
        with self.lock:
            self.strength = float(db)
            if self.enhancer is not None:
                self.enhancer.set_strength(self.strength)

    def prime(self, frames):
        self.dst.write(b"\0" * (frames * CHANNELS * 4))
        self.dst.flush()

    def run(self):
        np = self.np
        buf = bytearray()
        max_q = int(MAX_QUEUED_S * RATE) * CHANNELS * 4
        while True:
            data = os.read(self.src, 65536)
            if not data:
                return
            buf += data
            step = self.hop * CHANNELS * 4
            out = []
            while len(buf) >= step:
                x = np.frombuffer(bytes(buf[:step]), dtype=np.float32).reshape(-1, CHANNELS)
                del buf[:step]
                with self.lock:
                    enh = self.enhancer
                    if enh is None:
                        out.append(x.tobytes())
                        continue
                    y = enh.process_hop(x.mean(axis=1))
                out.append(np.repeat(y[:, None], CHANNELS, axis=1).astype(np.float32).tobytes())
            if out:
                if len(out) > 1 and queued_bytes(self.dst.fileno()) > max_q:
                    # pw-play fell behind: catch up by ONE hop (10 ms), faded back in -- not a
                    # whole batch cut out mid-waveform, which pops
                    self.dropped += 1
                    out = out[1:]
                    first = np.frombuffer(out[0], dtype=np.float32).reshape(-1, CHANNELS).copy()
                    n = min(FADE, first.shape[0])
                    first[:n] *= np.linspace(0.0, 1.0, n, dtype=np.float32)[:, None]
                    out[0] = first.tobytes()
                self.dst.write(b"".join(out))
                self.dst.flush()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--in", dest="in_name", required=True)
    ap.add_argument("--out", dest="out_name", required=True)
    ap.add_argument("--description", default="Conduit Noise Suppression (DPDFNet)")
    ap.add_argument("--model", choices=sorted(MODEL_FILES), default="dpdfnet2")
    ap.add_argument("--strength", type=float, default=100.0)
    ap.add_argument("--download-only", action="store_true", help="fetch the model and exit")
    a = ap.parse_args(argv)
    if a.download_only:
        print(ensure_model(a.model))
        return 0

    rec_cmd, play_cmd = pw_commands(a.in_name, a.out_name, a.description)
    rec = subprocess.Popen(rec_cmd, stdout=subprocess.PIPE, preexec_fn=_die_with_parent)
    play = subprocess.Popen(play_cmd, stdin=subprocess.PIPE, preexec_fn=_die_with_parent)

    def quit_(*_):
        for p in (rec, play):
            try:
                p.terminate()
            except OSError:
                pass
        os._exit(0)
    signal.signal(signal.SIGTERM, quit_)
    signal.signal(signal.SIGINT, quit_)

    pump = Pump(rec.stdout.fileno(), play.stdin)
    pump.set_strength(a.strength)
    pump.prime(CUSHION_FRAMES)    # cushion so pw-play isn't starved when this process is late

    def load():
        try:
            path = ensure_model(a.model)
            enh = Enhancer(path)
            pump.attach(enh)
            log(f"{a.model} ready ({enh.win}-sample window, {enh.hop}-sample hop)")
        except Exception as e:                     # noqa: BLE001 -- keep passing audio through
            log(f"can't load {a.model}: {e} -- passing audio through unprocessed")
    threading.Thread(target=load, daemon=True).start()

    def control():
        for line in sys.stdin:
            parts = line.split()
            if len(parts) == 2 and parts[0] == "strength":
                try:
                    pump.set_strength(float(parts[1]))
                except ValueError:
                    pass
        quit_()                                    # the daemon closed our stdin: it's gone
    threading.Thread(target=control, daemon=True).start()

    try:
        pump.run()
    except (BrokenPipeError, OSError) as e:
        log(f"audio pipe closed: {e}")
    log("pw-record / pw-play ended")
    quit_()


if __name__ == "__main__":
    sys.exit(main())
