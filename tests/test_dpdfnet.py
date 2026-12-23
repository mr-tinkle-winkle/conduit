"""DPDFNet helper tests: the streaming STFT / model / overlap-add loop, the strength (attenuation
limit), the pass-through until the model is ready, and the pw-record / pw-play commands.

The real models come from HuggingFace at first use, so these use stand-in ONNX models with the
same streaming signature (spec [1,1,481,2] + state in, spec + state out, the init-state
metadata).  Needs numpy, onnx and onnxruntime; skipped without them.

    python3 tests/test_dpdfnet.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import conduit_dpdfnet as dp  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def stand_in_model(path, gain=1.0, bins=481, state_size=8):
    """spec_out = spec * gain, state_out = state + 1 -- with DPDFNet's metadata keys."""
    import numpy as np
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    g = helper.make_graph(
        [helper.make_node("Mul", ["spec", "g"], ["spec_e"]), helper.make_node("Add", ["state", "one"], ["state_out"])],
        "standin",
        [helper.make_tensor_value_info("spec", TensorProto.FLOAT, [1, 1, bins, 2]),
         helper.make_tensor_value_info("state", TensorProto.FLOAT, [state_size])],
        [helper.make_tensor_value_info("spec_e", TensorProto.FLOAT, [1, 1, bins, 2]),
         helper.make_tensor_value_info("state_out", TensorProto.FLOAT, [state_size])],
        [numpy_helper.from_array(np.array(gain, dtype=np.float32), "g"),
         numpy_helper.from_array(np.ones(state_size, dtype=np.float32), "one")])
    m = helper.make_model(g, opset_imports=[helper.make_opsetid("", 17)])
    m.ir_version = 8
    for k, v in {"state_size": str(state_size), "erb_norm_state_size": "2", "spec_norm_state_size": "2",
                 "erb_norm_init": "0.5,0.25", "spec_norm_init": "0.125,0.0625"}.items():
        e = m.metadata_props.add()
        e.key, e.value = k, v
    onnx.save(m, str(path))
    return path


def best_lag(x, y, max_lag=3000):
    import numpy as np
    best = (0, -1.0)
    for lag in range(0, max_lag):
        a = x[: len(x) - lag]
        b = y[lag:lag + len(a)]
        c = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-12))
        if c > best[1]:
            best = (lag, c)
    return best


def run_through(enh, x):
    import numpy as np
    return np.concatenate([enh.process_hop(x[i:i + enh.hop]) for i in range(0, len(x) - enh.hop + 1, enh.hop)])


def test_enhancer():
    import numpy as np
    print("-- streaming STFT / model / overlap-add")
    d = Path(tempfile.mkdtemp())
    enh = dp.Enhancer(stand_in_model(d / "id.onnx"))
    check(enh.win == 960 and enh.hop == 480, f"48 kHz: 20 ms window, 10 ms hop ({enh.win}/{enh.hop})")
    check(list(enh.state[:4]) == [0.5, 0.25, 0.125, 0.0625], "initial state from the model's metadata")
    rng = np.random.default_rng(1)
    x = (rng.standard_normal(48000) * 0.1).astype(np.float32)
    y = run_through(enh, x)
    check(enh.state[0] == 0.5 + 100 and len(y) == 48000, "state carried hop to hop; one hop out per hop in")
    lag, corr = best_lag(x[:24000], y[:27000])
    check(corr > 0.999, f"an identity model gives back the input (corr {corr:.5f})")
    check(lag == enh.win - enh.hop, f"...delayed by one hop of buffering ({lag} samples)")
    err = np.max(np.abs(y[lag + 960:40000] - x[960:40000 - lag]))
    check(err < 1e-4, f"...sample-exact after the first window (max error {err:.2e})")

    print("-- strength (attenuation limit)")
    mute = dp.Enhancer(stand_in_model(d / "zero.onnx", gain=0.0))     # a model that removes everything
    mute.set_strength(100)
    check(float(np.max(np.abs(run_through(mute, x)))) == 0.0, "Maximum (100 dB): nothing of the noise is kept")
    for db, want in ((6.0, 10 ** (-6 / 20)), (24.0, 10 ** (-24 / 20))):
        mute.reset()
        mute.set_strength(db)
        z = run_through(mute, x)
        ratio = float(np.sqrt(np.mean(z[4000:] ** 2)) / np.sqrt(np.mean(x[4000:] ** 2)))
        check(abs(ratio - want) < 0.02 * want + 1e-3, f"{db:g} dB: the noisy signal comes back at {ratio:.3f} (want {want:.3f})")
    mute.set_strength(6.0)
    lag, corr = best_lag(x[:20000], run_through(mute, x)[:23000])
    check(corr > 0.999 and lag == enh.win - enh.hop + dp.ATTN_FRAME_OFFSET * enh.hop,
          f"...aligned to the model's output, {dp.ATTN_FRAME_OFFSET} frames back (lag {lag}, corr {corr:.4f})")


def test_pump():
    import numpy as np
    print("-- the audio pump")
    d = Path(tempfile.mkdtemp())
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    dst = os.fdopen(w_out, "wb")
    pump = dp.Pump(r_in, dst)
    t = threading.Thread(target=pump.run, daemon=True)
    t.start()
    stereo = np.stack([np.full(480, 0.25, np.float32), np.full(480, -0.25, np.float32)], axis=1)
    os.write(w_in, stereo.tobytes())
    got = np.frombuffer(os.read(r_out, 480 * 8), dtype=np.float32).reshape(-1, 2)
    check(got.shape == (480, 2) and np.allclose(got, stereo), "before the model is ready: stereo passes through")
    pump.attach(dp.Enhancer(stand_in_model(d / "id.onnx")))
    pump.set_strength(12)
    check(abs(pump.enhancer.alpha - 10 ** (-12 / 20)) < 1e-9, "strength reaches the model")
    left = np.sin(np.arange(4800) / 10).astype(np.float32) * 0.5
    sig = np.stack([left, left], axis=1)
    pump.set_strength(100)
    os.write(w_in, sig.tobytes()[: 4800 * 8 - 100])      # not a whole number of hops: the rest waits
    os.write(w_in, sig.tobytes()[4800 * 8 - 100:])
    want = 4800 * 8
    buf = b""
    while len(buf) < want:
        buf += os.read(r_out, want - len(buf))
    out = np.frombuffer(buf, dtype=np.float32).reshape(-1, 2)
    check(np.array_equal(out[:, 0], out[:, 1]), "mono model -> the same audio on both channels")
    check(np.allclose(out[480 + 480:, 0], left[480:4800 - 480], atol=1e-4), "...the (identity) model's output, in order")
    os.close(w_in)
    t.join(2)
    check(not t.is_alive(), "ends when pw-record's stream closes")


def test_catch_up():
    import numpy as np
    print("-- falling behind: catch up quietly")
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    dst = os.fdopen(w_out, "wb")
    pump = dp.Pump(r_in, dst)                           # pass-through (no model): easy to check
    real = dp.queued_bytes
    dp.queued_bytes = lambda fd: 10 ** 9                # pw-play looks badly behind
    try:
        t = threading.Thread(target=pump.run, daemon=True)
        t.start()
        sig = np.full((480 * 5, 2), 0.5, np.float32)    # 5 hops in one read
        os.write(w_in, sig.tobytes())
        got = np.frombuffer(os.read(r_out, 480 * 5 * 8), dtype=np.float32).reshape(-1, 2)
    finally:
        dp.queued_bytes = real
    check(got.shape[0] == 480 * 4 and pump.dropped == 1, f"drops ONE 10 ms hop, not the batch ({got.shape[0] // 480} of 5 kept)")
    check(got[0, 0] == 0.0 and abs(got[dp.FADE - 1, 0] - 0.5) < 1e-6 and np.all(got[dp.FADE:, 0] == 0.5),
          "...faded back in over 1 ms (no click where it was cut)")
    os.close(w_in)
    rec, play = dp.pw_commands("a", "b", "c")
    check(rec[rec.index("--latency") + 1] == "1024" and play[play.index("--latency") + 1] == "1024",
          "asks for PipeWire's usual 1024-sample buffers, not 10 ms (tiny buffers crackle when the CPU is busy)")
    check(dp.CUSHION_FRAMES >= 2048, "~43 ms of cushion primed")


def test_commands():
    print("-- pw-record / pw-play")
    rec, play = dp.pw_commands("conduit_ns_mic_dpdfnet_in", "conduit_ns_mic_dpdfnet_out", 'Conduit "NS"')
    check(rec[0] == "pw-record" and play[0] == "pw-play", "pw-record in, pw-play out")
    for cmd, name, cls in ((rec, "conduit_ns_mic_dpdfnet_in", "Audio/Sink"), (play, "conduit_ns_mic_dpdfnet_out", "Audio/Source")):
        props = cmd[cmd.index("-P") + 1]
        check(f'node.name = "{name}"' in props and f"media.class = {cls}" in props
              and "node.autoconnect = false" in props and "audio.position = [ FL FR ]" in props
              and '"' not in props.split("node.description = ")[1].split('" ')[0][1:],
              f"{name}: a {cls} the daemon links itself")
        check(cmd[cmd.index("--rate") + 1] == "48000" and cmd[cmd.index("--format") + 1] == "f32"
              and cmd[cmd.index("--channels") + 1] == "2" and "--raw" in cmd and cmd[-1] == "-",
              "raw 48 kHz stereo f32 over a pipe")
    os.environ["CONDUIT_DPDFNET_MODEL_DIR"] = "/x/models"
    check(dp.model_dir() == Path("/x/models"), "model dir can be overridden")
    del os.environ["CONDUIT_DPDFNET_MODEL_DIR"]
    check(dp.HF_URL.format(file=dp.MODEL_FILES["dpdfnet8"]).startswith(
        "https://huggingface.co/Ceva-IP/DPDFNet/resolve/main/onnx/dpdfnet8_48khz_hr.onnx"), "downloads from Ceva-IP/DPDFNet")


if __name__ == "__main__":
    try:
        import numpy  # noqa: F401
        import onnx  # noqa: F401
        import onnxruntime  # noqa: F401
    except ImportError as e:
        print(f"SKIP (needs numpy, onnx, onnxruntime: {e})")
        sys.exit(0)
    test_enhancer()
    test_pump()
    test_catch_up()
    test_commands()
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nall passed")
    sys.exit(1 if FAILS else 0)
