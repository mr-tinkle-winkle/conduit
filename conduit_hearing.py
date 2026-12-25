"""
conduit_hearing.py -- headphone level and exposure, for the "Headphone Level" Plasma widget
(and the loudness limiter's ceiling, which the daemon works out with the same math).

    conduit-hearing run        the measuring service (systemd user unit conduit-hearing)
    conduit-hearing status     the live state as JSON (what the widget shows)
    conduit-hearing set ...    change a setting:
        set calibration <sink> <dB>        a full-scale sine at 100% volume, in dB SPL
        set kind <sink> auto|headphones|speakers
        set notify on|off                  a notification when the 7-day limit is reached
        set limiter on|off                 Conduit's loudness limiter on the Virtual Speaker
        set limiter-db <dB>                ...and its ceiling (estimated dB SPL)
        set limiter-style hard|elastic     elastic: squeezed above the level instead of cut off
        set limiter-ratio <n>              ...how much (2 = 2:1: 95 -> 90, 105 -> 95 at 85 dB)

How it measures (as close to iOS's Headphone Level as Linux allows):

  - Every output that counts as headphones (Bluetooth, a headset, an analog jack set to its
    "Headphones" port, or one you marked) gets a small passive pw-record tap on its monitor
    ports: stereo, 16 kHz, f32.  Passive links never keep a device awake, so with nothing
    playing it costs nothing.
  - Each 128 ms block is A-weighted (FFT, the IEC 61672 curve) per channel; the louder ear wins.
  - dB SPL is *estimated*: iOS knows how loud AirPods get, Linux only knows the digital level
    and the volume slider, so

        level = calibration + 10*log10(2 * mean square, A-weighted) + 20*log10(volume)

    where calibration is what that device plays a full-scale sine at, at 100% volume (100 dB
    by default -- typical for headphones; set it per device for a better estimate).
  - Exposure is kept per hour for 8 days (~/.local/state/conduit/hearing-history.json) and
    reported the way Apple Health does: the 7-day average while listening, and the share of
    the WHO / ITU-T H.870 allowance used (80 dB(A) for 40 hours a week, 3 dB exchange rate:
    every +3 dB halves the time).

State goes to $XDG_RUNTIME_DIR/conduit-hearing.json (tmpfs) every half second while something
plays, every 5 s otherwise; the widget just reads that file.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RATE = 16000
BLOCK = 1024                       # 64 ms
NODE_PREFIX = "conduit_hearing_"
DEFAULT_CALIBRATION = 100.0        # dB SPL of a full-scale sine at 100% volume
DEFAULT_LIMIT = 80.0               # "Loud" above this (iOS / WHO)
WEEK_ALLOWANCE_S = 40 * 3600       # at 80 dB(A)
SILENT_MS = 1e-10                  # digital silence (paused / nothing playing)
QUIET_DB = 25.0                    # below this (estimated) nothing is really audible
SILENT_HOLD_S = 30.0               # nothing audible this long: the meter says "--"
FLOOR_POWER = 1.0                  # 0 dB: a quiet moment falls this far, no lower (no negatives)
DISPLAY_TAU_S = 0.25               # the live number: responsive, not jumpy
HTTP_PORT = int(os.environ.get("CONDUIT_HEARING_PORT", "47823"))   # 127.0.0.1 only: the widget polls it
KEEP_HOURS = 8 * 24
HEADPHONE_WORDS = re.compile(r"headphone|headset|earbud|earphone|\bbuds\b|airpods|in-ear", re.I)
HEADPHONE_FORMS = {"headphone", "headset", "handset", "hands-free", "earbuds", "earbud"}
LIMITER_MIN_DB, LIMITER_MAX_DB, LIMITER_DEFAULT_DB = 60.0, 110.0, 85.0


def log(msg):
    print(f"conduit-hearing: {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- paths / settings

def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "conduit"


def settings_path() -> Path:
    return config_dir() / "hearing.json"


def history_path() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "conduit" / "hearing-history.json"


def status_path() -> Path:
    run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(run) / "conduit-hearing.json"


def atomic_write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_json(path: Path, default):
    try:
        v = json.loads(path.read_text())
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def load_settings() -> dict:
    s = load_json(settings_path(), {})
    devs = s.get("devices") if isinstance(s.get("devices"), dict) else {}
    out = {}
    for name, d in devs.items():
        if not isinstance(d, dict):
            continue
        kind = d.get("kind") if d.get("kind") in ("auto", "headphones", "speakers") else "auto"
        try:
            cal = float(d.get("calibration", DEFAULT_CALIBRATION))
        except (TypeError, ValueError):
            cal = DEFAULT_CALIBRATION
        out[name] = {"kind": kind, "calibration": max(60.0, min(140.0, cal))}
    try:
        limit = float(s.get("limit", DEFAULT_LIMIT))
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    return {"devices": out, "limit": limit, "notify": s.get("notify", True) is not False}


def calibration(settings: dict, sink_name: str) -> float:
    return settings["devices"].get(sink_name, {}).get("calibration", DEFAULT_CALIBRATION)


# --------------------------------------------------------------------------- the math

def a_weight_db(f: float) -> float:
    """IEC 61672 A-weighting in dB (0 at 1 kHz)."""
    if f <= 0:
        return -200.0
    f2 = f * f
    ra = (12194.0 ** 2 * f2 * f2) / ((f2 + 20.6 ** 2) * math.sqrt((f2 + 107.7 ** 2) * (f2 + 737.9 ** 2)) * (f2 + 12194.0 ** 2))
    return 20.0 * math.log10(ra) + 2.0


class Analyzer:
    """A-weighted mean square of one block (per channel), by FFT."""

    def __init__(self, rate=RATE, block=BLOCK):
        import numpy as np
        self.np = np
        self.block = block
        self.window = np.hanning(block).astype(np.float64)
        freqs = np.fft.rfftfreq(block, 1.0 / rate)
        w = np.array([10 ** (a_weight_db(f) / 10.0) for f in freqs])      # power weights
        w[1:-1] *= 2.0                                                    # one-sided spectrum
        self.weights = w / (block * float(np.sum(self.window ** 2)))

    def mean_square(self, x):
        """x: [block, channels] float -> A-weighted mean square per channel."""
        np = self.np
        X = np.fft.rfft(x * self.window[:, None], axis=0)
        return (np.abs(X) ** 2 * self.weights[:, None]).sum(axis=0)


def level_db(mean_square: float, volume_linear: float, cal: float) -> float | None:
    """Estimated dB SPL, or None for silence / a muted or zero-volume device."""
    if mean_square <= SILENT_MS or volume_linear <= 0:
        return None
    return cal + 10.0 * math.log10(2.0 * mean_square) + 20.0 * math.log10(volume_linear)


def limiter_ceiling_dbfs(target_db: float, cal: float, volume_linear: float) -> float:
    """The peak level (dBFS, before the device's volume) that plays at `target_db` estimated
    SPL: a full-scale sine at 100% volume is `cal`.  0 when nothing needs limiting."""
    if volume_linear <= 0:
        return 0.0
    return min(0.0, target_db - cal - 20.0 * math.log10(volume_linear))


def dose_fraction(energy: float) -> float:
    """Share of the weekly allowance: energy = sum(10^(L/10) * seconds)."""
    return energy / (10 ** (DEFAULT_LIMIT / 10.0) * WEEK_ALLOWANCE_S)


def average_db(energy: float, seconds: float):
    return 10.0 * math.log10(energy / seconds) if seconds > 0 and energy > 0 else None


# --------------------------------------------------------------------------- PipeWire

def _props(o):
    return (o.get("info") or {}).get("props") or {}


def _truthy(v):
    return v is True or str(v).lower() in ("true", "1")


def outputs_from_dump(dump: list, settings: dict) -> list:
    """Hardware outputs: [{id, name, description, kind, counted, volume (linear, per channel
    list), muted, monitor_ports [(port id, channel)], post_volume_monitor, running}]."""
    devices = {o["id"]: o for o in dump if o.get("type") == "PipeWire:Interface:Device"}
    ports = {}
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Port":
            continue
        p = _props(o)
        if p.get("port.direction") == "out" and (_truthy(p.get("port.monitor"))
                                                 or str(p.get("port.name", "")).startswith("monitor_")):
            try:
                ports.setdefault(int(p.get("node.id")), []).append((o["id"], p.get("audio.channel", "MONO")))
            except (TypeError, ValueError):
                pass
    out = []
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = _props(o)
        name = str(p.get("node.name", ""))
        if p.get("media.class") != "Audio/Sink" or name.startswith("conduit_"):
            continue
        info = o.get("info") or {}
        vols, muted = [1.0], False
        for pr in (info.get("params") or {}).get("Props") or []:
            if isinstance(pr, dict) and pr.get("channelVolumes"):
                vols = [float(v) for v in pr["channelVolumes"]]
                muted = bool(pr.get("mute", False))
                break
        desc = str(p.get("node.description") or p.get("node.nick") or name)
        dev = devices.get(_int(p.get("device.id")))
        kind = settings["devices"].get(name, {}).get("kind", "auto")
        auto = classify(p, _props(dev) if dev else {}, active_route(dev, p))
        out.append({
            "id": o["id"], "name": name, "description": desc,
            "kind": kind, "auto": auto, "counted": (auto if kind == "auto" else kind) == "headphones",
            "volume": vols, "muted": muted,
            "monitor_ports": sorted(ports.get(o["id"], [])),
            "post_volume_monitor": _truthy(p.get("monitor.channel-volumes")),
            "running": info.get("state") == "running",
        })
    return out


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def active_route(dev, node_props):
    """(name, description) of the output port in use on the device (e.g. the analog jack's
    "analog-output-headphones"), or ("", "")."""
    if not dev:
        return "", ""
    want = _int(node_props.get("card.profile.device"))
    for r in ((dev.get("info") or {}).get("params") or {}).get("Route") or []:
        if not isinstance(r, dict) or r.get("direction") != "Output":
            continue
        if want is None or r.get("device") == want:
            return str(r.get("name", "")), str(r.get("description", ""))
    return "", ""


def classify(node_props, dev_props, route) -> str:
    """'headphones' or 'speakers' -- what iOS would count as headphone audio."""
    form = str(node_props.get("device.form-factor") or dev_props.get("device.form-factor") or "").lower()
    if form in HEADPHONE_FORMS:
        return "headphones"
    if form in ("speaker", "tv", "hifi", "computer", "car"):
        return "speakers"
    if HEADPHONE_WORDS.search(" ".join(route)):
        return "headphones"
    api = str(node_props.get("device.api") or dev_props.get("device.api") or "")
    name = str(node_props.get("node.name", ""))
    if api.startswith("bluez") or name.startswith("bluez_output"):
        return "headphones"
    text = " ".join(str(x) for x in (name, node_props.get("node.description"), dev_props.get("device.description"),
                                       dev_props.get("device.product.name")) if x)
    if "hdmi" in text.lower() or "displayport" in text.lower():
        return "speakers"
    return "headphones" if HEADPHONE_WORDS.search(text) else "speakers"


def ear_level(o, ms, vols, cal):
    """One block's level: each ear through its own volume; the louder ear counts."""
    best = None
    for ch, m in enumerate(ms[:2]):
        v = 1.0 if o["post_volume_monitor"] else vols[min(ch, len(vols) - 1)]
        lv = level_db(float(m), v, cal)
        if lv is not None and (best is None or lv > best):
            best = lv
    return best


def _die_with_parent():
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)    # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass


class Tap:
    """One passive stereo capture of an output's monitor."""

    def __init__(self, out):
        self.sink_id, self.sink_name = out["id"], out["name"]
        self.ports = tuple(out["monitor_ports"])
        safe = "".join(ch if ch.isalnum() else "_" for ch in out["name"])[:60]
        self.node = f"{NODE_PREFIX}{safe}"
        self.proc = None
        self.linked = False
        self.tries = 0
        self.buf = b""
        self.blocks = []                  # per-block (mean square per channel), since the last tick
        # the 60 fps meter (only while something is watching): a sliding window over the newest
        # audio, measured every time PipeWire hands some over (~every 21 ms)
        self.live = False
        self.recent = b""                 # the newest BLOCK frames, whole frames only
        self.partial = b""                # a frame split across two reads
        self.fresh = []                   # (mean square per channel, seconds of new audio)

    def start(self):
        props = (f'{{ node.name = "{self.node}" node.description = "Conduit Headphone Level" '
                 'media.name = "Conduit Headphone Level" node.autoconnect = false node.passive = true '
                 'node.dont-reconnect = true }')
        cmd = ["pw-record", "--target", "0", "--rate", str(RATE), "--channels", "2", "--format", "f32",
               "--latency", "32ms", "--raw", "-P", props, "-"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     preexec_fn=_die_with_parent)
        os.set_blocking(self.proc.stdout.fileno(), False)

    def link(self, run=subprocess.run):
        self.tries += 1
        ok = True
        for pid, ch in self.ports:
            targets = ("input_FL", "input_FR") if ch in ("MONO", "FC") else (
                ("input_FL",) if ch in ("FL", "SL", "RL") else ("input_FR",) if ch in ("FR", "SR", "RR") else ())
            for t in targets:
                r = run(["pw-link", "--passive", str(pid), f"{self.node}:{t}"], capture_output=True, text=True, timeout=2)
                if r.returncode != 0 and "exists" not in (r.stderr or ""):
                    ok = False
        self.linked = ok
        return ok

    def feed(self, data, analyzer):
        np = analyzer.np
        self.buf += data
        step = BLOCK * 2 * 4
        while len(self.buf) >= step:
            x = np.frombuffer(self.buf[:step], dtype=np.float32).reshape(-1, 2).astype(np.float64)
            self.buf = self.buf[step:]
            self.blocks.append(analyzer.mean_square(x))
        if self.live:
            pending = self.partial + data
            n = len(pending) // 8 * 8
            self.partial = pending[n:]
            if n:
                self.recent = (self.recent + pending[:n])[-step:]
                if len(self.recent) == step:
                    x = np.frombuffer(self.recent, dtype=np.float32).reshape(-1, 2).astype(np.float64)
                    self.fresh.append((analyzer.mean_square(x), (n // 8) / RATE))

    def set_live(self, on):
        if on != self.live:
            self.live = on
            self.recent, self.partial, self.fresh = b"", b"", []

    def stop(self):
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(1)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self.proc.kill()
                except OSError:
                    pass


# --------------------------------------------------------------------------- exposure history

class History:
    """Hourly buckets {hour epoch: [energy, seconds]} for the last 8 days."""

    def __init__(self, path=None):
        self.path = path or history_path()
        raw = load_json(self.path, {})
        self.hours = {}
        for k, v in (raw.get("hours") or {}).items():
            try:
                self.hours[int(k)] = [float(v[0]), float(v[1])]
            except (TypeError, ValueError, IndexError):
                pass
        self.notified_day = raw.get("notified_day")
        self.dirty = False

    def add(self, now, level, seconds):
        h = int(now // 3600) * 3600
        b = self.hours.setdefault(h, [0.0, 0.0])
        b[0] += 10 ** (level / 10.0) * seconds
        b[1] += seconds
        self.dirty = True
        self._changed_hour = h

    def prune(self, now):
        cut = int(now // 3600) * 3600 - KEEP_HOURS * 3600
        for h in [h for h in self.hours if h < cut]:
            del self.hours[h]

    def dirty_since(self, t):
        """Has exposure been added in an hour the cached summary didn't cover yet?"""
        return getattr(self, "_changed_hour", None) is not None and self._changed_hour > int(t // 3600) * 3600

    def save(self):
        if self.dirty:
            self.prune(time.time())
            atomic_write(self.path, {"hours": {str(k): v for k, v in sorted(self.hours.items())},
                                     "notified_day": self.notified_day})
            self.dirty = False

    def summary(self, now):
        """Today, the last 7 days, and each of those days (local time)."""
        lt = time.localtime(now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        days = []
        for i in range(6, -1, -1):
            start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - i, 0, 0, 0, 0, 0, -1))
            end = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - i + 1, 0, 0, 0, 0, 0, -1))
            e = s = 0.0
            for h, (he, hs) in self.hours.items():
                if start <= h < end:
                    e += he
                    s += hs
            days.append({"date": time.strftime("%Y-%m-%d", time.localtime(start)),
                         "label": time.strftime("%a", time.localtime(start))[:1],
                         "avg": _r(average_db(e, s)), "seconds": round(s), "energy": e})
        week_e = sum(d["energy"] for d in days)
        week_s = sum(d["seconds"] for d in days)
        for d in days:
            del d["energy"]
        today = days[-1]
        del midnight
        return {"today": {"avg": today["avg"], "seconds": today["seconds"]},
                "week": {"avg": _r(average_db(week_e, week_s)), "seconds": round(week_s),
                         "dose": round(dose_fraction(week_e) * 100.0, 1)},
                "days": days}


def _r(v, n=1):
    return None if v is None else round(v, n)


# --------------------------------------------------------------------------- the service

class _StatusServer:
    """GET http://127.0.0.1:47823/status -> the live state, straight from memory.  The Plasma
    widget polls this ten times a second; reading the status file meant starting a process
    (`cat`) every time, which is why it used to update so slowly."""

    def __init__(self, port=HTTP_PORT, on_set=None, on_level=None):
        import http.server
        import threading
        self.body = b'{"running":true}'
        self.on_set = on_set
        self.on_level = on_level
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/level" and outer.on_level is not None:
                    body = outer.on_level()          # just the meter, 60 times a second while watched
                elif path == "/status":
                    body = outer.body
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                """POST /set {"args": ["limiter", "on"]} -- the widget's settings, applied here
                (no process per change, and the reply says whether it worked)."""
                if self.path.split("?")[0] != "/set" or outer.on_set is None:
                    self.send_error(404)
                    return
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    args = json.loads(self.rfile.read(n) or b"{}").get("args")
                    if not isinstance(args, list) or not all(isinstance(a, (str, int, float)) for a in args):
                        raise ValueError("args must be a list")
                    ok, msg = outer.on_set([str(a) for a in args])
                except (ValueError, OSError) as e:
                    ok, msg = False, str(e)
                body = json.dumps({"ok": ok, "error": None if ok else msg}).encode()
                self.send_response(200 if ok else 400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_a):
                pass
        try:
            self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        except OSError as e:
            log(f"can't serve the widget on 127.0.0.1:{port} ({e}) -- it'll read the status file instead")
            self.httpd = None
            return
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def publish(self, st):
        self.body = json.dumps(st, separators=(",", ":")).encode()

    def close(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


class Service:
    TICK_S = 0.1
    DISCOVER_BUSY_S = 5.0
    DISCOVER_IDLE_S = 15.0

    def __init__(self, dump=None, run=subprocess.run):
        self.dump = dump or (lambda: json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True,
                                                               timeout=10).stdout or "[]"))
        self.run = run
        self.analyzer = Analyzer()
        self.settings = load_settings()
        self.settings_mtime = self._mtime()
        self.history = History()
        self.outputs = {}                 # sink id -> output dict
        self.taps = {}                    # sink id -> Tap
        self.display = {}                 # sink id -> smoothed power (display)
        self.levels = {}                  # sink id -> last tick's level
        self.last_audio = {}              # sink id -> time audio last arrived
        self.last_heard = {}              # sink id -> time something audible last arrived
        self.sel = selectors.DefaultSelector()
        self.last_discover = -1e9
        self.last_status = -1e9
        self.last_save = time.monotonic()
        self.server = None
        self._summary = (0.0, None)          # (when, History.summary) -- recomputed every 5 s
        self._changed = False                # a setting changed (the widget): republish now
        # the 60 fps meter: on only while a meter asked for /level within the last second
        self.live_until = 0.0
        self.live_display = {}               # sink id -> smoothed power, updated per audio chunk
        self.live_last = {}                  # sink id -> when it last got audio
        self.live_body = b'{"running":true,"live":false}'

    def _mtime(self):
        try:
            return settings_path().stat().st_mtime
        except OSError:
            return None

    # -- devices
    def discover(self):
        try:
            outs = outputs_from_dump(self.dump(), self.settings)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            log(f"pw-dump failed: {e}")
            return
        self.outputs = {o["id"]: o for o in outs}
        want = {o["id"]: o for o in outs if o["counted"] and o["monitor_ports"]}
        for sid, tap in list(self.taps.items()):
            o = want.get(sid)
            if o is None or tuple(o["monitor_ports"]) != tap.ports:
                self._stop_tap(sid)
        for sid, o in want.items():
            if sid not in self.taps:
                tap = Tap(o)
                try:
                    tap.start()
                except OSError as e:
                    log(f"can't start pw-record: {e}")
                    continue
                self.taps[sid] = tap
                self.sel.register(tap.proc.stdout, selectors.EVENT_READ, tap)
                log(f"measuring {o['description']!r}")

    def _stop_tap(self, sid):
        tap = self.taps.pop(sid)
        try:
            self.sel.unregister(tap.proc.stdout)
        except (KeyError, ValueError):
            pass
        tap.stop()
        self.display.pop(sid, None)
        self.levels.pop(sid, None)

    # -- one tick
    def tick(self, now_mono, now_wall):
        self.silent(None, now_mono)                # (makes sure last_heard exists)
        loud_sid, loud = None, None
        heard = []                                 # (level, seconds) per device with audio
        for sid, tap in self.taps.items():
            o = self.outputs.get(sid)
            if o is None:
                continue
            blocks, tap.blocks = tap.blocks, []
            if blocks:
                self.last_audio[sid] = now_mono
            if o["muted"]:
                blocks = []
            vols = o["volume"] or [1.0]
            cal = calibration(self.settings, o["name"])
            secs = 0.0
            power = 0.0
            for ms in blocks:
                best = ear_level(o, ms, vols, cal)
                if best is not None and best >= QUIET_DB:
                    self.last_heard[sid] = now_mono
                secs += BLOCK / RATE
                if best is not None:
                    power += 10 ** (best / 10.0) * (BLOCK / RATE)
            if secs > 0:
                lvl = 10.0 * math.log10(power / secs) if power > 0 else None
                if lvl is not None:
                    heard.append((lvl, secs))
                k = 1.0 - math.exp(-secs / DISPLAY_TAU_S)
                p = power / secs
                self.display[sid] = self.display.get(sid, p) + (p - self.display.get(sid, p)) * k
            if o["muted"] or self.silent(sid, now_mono):   # muted, or nothing audible for 30 s
                self.display.pop(sid, None)
                self.live_display.pop(sid, None)
            else:                                    # a quiet moment / pause: falls, down to 0 dB
                self.display[sid] = max(self.display.get(sid) or FLOOR_POWER, FLOOR_POWER)
            d = self.display.get(sid)
            if self.watched(now_mono) and sid in self.live_display:
                d = self.live_display[sid]        # the same number the 60 fps meter shows
            self.levels[sid] = 10.0 * math.log10(d) if d and d > 0 else None
            if self.levels[sid] is not None and (loud is None or self.levels[sid] > loud):
                loud_sid, loud = sid, self.levels[sid]
        if heard:                                  # one pair of ears: the loudest device counts
            lvl, secs = max(heard)
            self.history.add(now_wall, lvl, secs)
        return loud_sid, loud

    def silent(self, sid, now_mono):
        """Nothing audible (QUIET_DB) on this device for SILENT_HOLD_S: show "--".  Until then a
        quiet moment or a pause shows the level falling (to 0 dB at the lowest), not "--"."""
        if not hasattr(self, "last_heard"):
            self.last_heard = {}
        if not hasattr(self, "live_display"):
            self.live_display = {}
        return now_mono - self.last_heard.get(sid, -1e9) > SILENT_HOLD_S

    # -- the 60 fps meter
    def watch(self):
        """A meter asked for /level (HTTP thread): keep measuring per chunk for another second."""
        self.live_until = time.monotonic() + 1.0
        return self.live_body

    def watched(self, now_mono=None):
        return (time.monotonic() if now_mono is None else now_mono) < getattr(self, "live_until", 0.0)

    def live_tick(self, now_mono, now_wall):
        """Fold the newest chunks into each device's meter and publish just the level."""
        self.silent(None, now_mono)
        loud_sid, loud, levels = None, None, {}
        for sid, tap in self.taps.items():
            o = self.outputs.get(sid)
            if o is None:
                continue
            fresh, tap.fresh = tap.fresh, []
            if fresh:
                self.live_last[sid] = now_mono
                vols = o["volume"] or [1.0]
                cal = calibration(self.settings, o["name"])
                d = self.live_display.get(sid, self.display.get(sid))
                for ms, secs in fresh:
                    best = None if o["muted"] else ear_level(o, ms, vols, cal)
                    if best is not None and best >= QUIET_DB:
                        self.last_heard[sid] = now_mono
                    p = 10 ** (best / 10.0) if best is not None else 0.0
                    d = p if d is None else d + (p - d) * (1.0 - math.exp(-secs / DISPLAY_TAU_S))
                self.live_display[sid] = d
            if o["muted"] or self.silent(sid, now_mono):
                self.live_display.pop(sid, None)
            else:
                self.live_display[sid] = max(self.live_display.get(sid) or FLOOR_POWER, FLOOR_POWER)
            d = self.live_display.get(sid)
            lvl = 10.0 * math.log10(d) if d and d > 0 else None
            levels[o["name"]] = _r(lvl)
            if lvl is not None and (loud is None or lvl > loud):
                loud_sid, loud = sid, lvl
        limit = self.settings["limit"]
        o = self.outputs.get(loud_sid) if loud_sid is not None else None
        self.live_body = json.dumps({
            "running": True, "live": True, "t": round(now_wall, 3), "level": _r(loud, 2),
            "status": "idle" if loud is None else ("loud" if loud > limit else "ok"),
            "device": o["description"] if o else None, "levels": levels,
        }, separators=(",", ":")).encode()

    def status(self, loud_sid, loud, now_wall):
        cached = getattr(self, "_summary", (0.0, None))
        if cached[1] is None or now_wall - cached[0] > 5.0 or self.history.dirty_since(cached[0]):
            self._summary = (now_wall, self.history.summary(now_wall))
        s = self._summary[1]
        limit = self.settings["limit"]
        playing = loud is not None
        o = self.outputs.get(loud_sid) if loud_sid is not None else None
        st = {
            "running": True, "t": round(now_wall, 2),
            "level": _r(loud), "status": "idle" if not playing else ("loud" if loud > limit else "ok"),
            "device": o["description"] if o else None, "limit": limit,
            "headphones": any(x["counted"] for x in self.outputs.values()),
            "devices": [{"name": x["name"], "description": x["description"], "kind": x["kind"], "auto": x["auto"],
                         "counted": x["counted"], "calibration": calibration(self.settings, x["name"]),
                         "level": _r(self.levels.get(x["id"])), "muted": x["muted"]}
                        for x in sorted(self.outputs.values(), key=lambda x: x["description"].lower())],
            "notify": self.settings["notify"],
            "limiter": limiter_settings(),
            **s,
        }
        return st

    def maybe_notify(self, st, now_wall):
        if not self.settings["notify"] or st["week"]["dose"] < 100.0:
            return
        day = time.strftime("%Y-%m-%d", time.localtime(now_wall))
        if self.history.notified_day == day:
            return
        self.history.notified_day = day
        self.history.dirty = True
        msg = (f"You've used {st['week']['dose']:.0f}% of the 7-day sound allowance "
               f"(7-day average {st['week']['avg'] or 0:.0f} dB). Turning it down protects your hearing.")
        try:
            subprocess.run(["notify-send", "-a", "Conduit", "-i", "audio-headphones", "Headphone audio is loud",
                            msg], timeout=5)
        except (OSError, subprocess.SubprocessError):
            log("notify-send isn't available")

    def apply_setting(self, args):
        """A setting from the widget (HTTP thread): written exactly like `conduit-hearing set`,
        then the main loop reloads and republishes within a tick."""
        try:
            cmd_set(args)
        except SystemExit as e:
            return False, str(e).splitlines()[0] if str(e) else "invalid setting"
        except (OSError, ValueError) as e:
            return False, str(e)
        log(f"set {' '.join(args)}")
        self._changed = True
        return True, ""

    def loop(self):
        log("started")
        self.server = _StatusServer(on_set=self.apply_setting, on_level=self.watch)
        while True:
            now = time.monotonic()
            busy = any(now - t < 2.0 for t in self.last_audio.values())
            changed, self._changed = self._changed, False
            if changed:                            # a setting just changed: show it right away
                self.settings, self.settings_mtime = load_settings(), self._mtime()
                self._summary = (0.0, None)
                self.last_discover = -1e9
                self.last_status = -1e9
            if now - self.last_discover > (self.DISCOVER_BUSY_S if busy else self.DISCOVER_IDLE_S):
                m = self._mtime()
                if m != self.settings_mtime:
                    self.settings, self.settings_mtime = load_settings(), m
                self.discover()
                self.last_discover = now
            for tap in self.taps.values():
                if not tap.linked and tap.tries < 25:
                    tap.link(self.run)
            live = self.watched(now)
            for tap in self.taps.values():
                tap.set_live(live)
            if not live:
                self.live_display.clear()
            deadline = now + self.TICK_S
            while (left := deadline - time.monotonic()) > 0:
                got = False
                for key, _ev in self.sel.select(left):
                    tap = key.data
                    try:
                        data = os.read(key.fileobj.fileno(), 1 << 16)
                    except BlockingIOError:
                        continue
                    except OSError:
                        data = b""
                    if data:
                        tap.feed(data, self.analyzer)
                        got = got or tap.live
                    else:                              # pw-record ended: start again next discover
                        self._stop_tap(tap.sink_id)
                        self.last_discover = -1e9
                        break
                if got:                                # a meter is watching: publish this chunk now
                    self.live_tick(time.monotonic(), time.time())
            now, wall = time.monotonic(), time.time()
            loud_sid, loud = self.tick(now, wall)
            busy = loud is not None
            if busy or now - self.last_status > 5.0:
                st = self.status(loud_sid, loud, wall)
                if self.server is not None:
                    self.server.publish(st)
                # the file (the tray, conduit-hearing status, an older widget): not every tick
                if not busy or now - getattr(self, "_last_file", -1e9) > 0.45:
                    self._last_file = now
                    try:
                        atomic_write(status_path(), st)
                    except OSError as e:
                        log(f"can't write status: {e}")
                self.maybe_notify(st, wall)
                self.last_status = now
            if now - self.last_save > 60.0:
                self._save()
                self.last_save = now

    def _save(self):
        try:
            self.history.save()
        except OSError as e:
            log(f"can't save history: {e}")

    def shutdown(self):
        self._save()
        if self.server is not None:
            self.server.close()
        for sid in list(self.taps):
            self._stop_tap(sid)
        try:
            os.unlink(status_path())
        except OSError:
            pass


# --------------------------------------------------------------------------- the limiter's settings (state.json)

def _state_file():
    return config_dir() / "state.json"


def limiter_settings() -> dict:
    raw = load_json(_state_file(), {})
    lim = (raw.get("speaker") or {}).get("limiter") if isinstance(raw.get("speaker"), dict) else None
    lim = lim if isinstance(lim, dict) else {}
    ratio = lim.get("ratio")
    return {"enabled": bool(lim.get("enabled", False)),
            "db": float(lim.get("db", LIMITER_DEFAULT_DB)) if isinstance(lim.get("db"), (int, float)) else LIMITER_DEFAULT_DB,
            "style": lim.get("style") if lim.get("style") in ("hard", "elastic") else "hard",
            "ratio": float(ratio) if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) else 2.0}


def set_limiter(enabled=None, db=None, style=None, ratio=None):
    raw = load_json(_state_file(), {})
    if not isinstance(raw.get("speaker"), dict):
        raise SystemExit("no Conduit state.json yet -- open Conduit once first")
    lim = raw["speaker"].get("limiter") if isinstance(raw["speaker"].get("limiter"), dict) else {}
    if enabled is not None:
        lim["enabled"] = bool(enabled)
    if db is not None:
        lim["db"] = max(LIMITER_MIN_DB, min(LIMITER_MAX_DB, float(db)))
    if style is not None:
        if style not in ("hard", "elastic"):
            raise SystemExit("limiter-style is hard or elastic")
        lim["style"] = style
    if ratio is not None:
        lim["ratio"] = round(max(1.2, min(10.0, float(ratio))), 2)
    lim.setdefault("db", LIMITER_DEFAULT_DB)
    lim.setdefault("enabled", False)
    raw["speaker"]["limiter"] = lim
    atomic_write_pretty(_state_file(), raw)


def atomic_write_pretty(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- CLI

def _onoff(v):
    if v.lower() in ("on", "true", "1", "yes"):
        return True
    if v.lower() in ("off", "false", "0", "no"):
        return False
    raise SystemExit(f"expected on/off, got {v!r}")


def cmd_set(args):
    if not args:
        raise SystemExit(__doc__)
    key, rest = args[0], args[1:]
    if key == "limiter" and len(rest) == 1:
        set_limiter(enabled=_onoff(rest[0]))
        return
    if key == "limiter-db" and len(rest) == 1:
        set_limiter(db=float(rest[0]))
        return
    if key == "limiter-style" and len(rest) == 1:
        set_limiter(style=rest[0])
        return
    if key == "limiter-ratio" and len(rest) == 1:
        set_limiter(ratio=float(rest[0].replace(":1", "")))
        return
    raw = load_json(settings_path(), {})
    devs = raw.setdefault("devices", {}) if isinstance(raw.get("devices"), dict) else raw.setdefault("devices", {})
    if key == "calibration" and len(rest) == 2:
        devs.setdefault(rest[0], {})["calibration"] = max(60.0, min(140.0, float(rest[1])))
    elif key == "kind" and len(rest) == 2 and rest[1] in ("auto", "headphones", "speakers"):
        devs.setdefault(rest[0], {})["kind"] = rest[1]
    elif key == "notify" and len(rest) == 1:
        raw["notify"] = _onoff(rest[0])
    elif key == "limit" and len(rest) == 1:
        raw["limit"] = max(60.0, min(110.0, float(rest[0])))
    else:
        raise SystemExit(f"unknown setting: {' '.join(args)}\n\n{__doc__}")
    atomic_write_pretty(settings_path(), raw)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        p = status_path()
        try:
            print(p.read_text())
        except OSError:
            print(json.dumps({"running": False, "limiter": limiter_settings()}))
        return 0
    if cmd == "set":
        cmd_set(argv[1:])
        return 0
    if cmd == "run":
        svc = Service()

        def stop(*_):
            svc.shutdown()
            os._exit(0)
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            svc.loop()
        finally:
            svc.shutdown()
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
