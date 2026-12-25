"""conduit_hearing tests: A-weighting, the dB estimate, the limiter's ceiling math, exposure /
dose, which outputs count as headphones, the service's tick, and the CLI.  Needs numpy.

    python3 tests/test_hearing.py
"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import conduit_hearing as h  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def tmp_env():
    d = Path(tempfile.mkdtemp())
    os.environ["XDG_CONFIG_HOME"] = str(d / "config")
    os.environ["XDG_STATE_HOME"] = str(d / "state")
    os.environ["XDG_RUNTIME_DIR"] = str(d / "run")
    (d / "run").mkdir()
    return d


def sine(f, amp=1.0, n=h.BLOCK, rate=h.RATE):
    import numpy as np
    t = np.arange(n) / rate
    x = amp * np.sin(2 * np.pi * f * t)
    return np.stack([x, x], axis=1)


def test_math():
    print("-- A-weighting and the dB estimate")
    check(abs(h.a_weight_db(1000)) < 0.01, f"A(1 kHz) = 0 dB ({h.a_weight_db(1000):.3f})")
    check(abs(h.a_weight_db(100) + 19.1) < 0.1, f"A(100 Hz) = -19.1 dB ({h.a_weight_db(100):.2f})")
    check(abs(h.a_weight_db(4000) - 1.0) < 0.1, f"A(4 kHz) = +1.0 dB ({h.a_weight_db(4000):.2f})")
    an = h.Analyzer()
    ms = an.mean_square(sine(1000))
    lv = h.level_db(float(ms[0]), 1.0, 100.0)
    check(abs(lv - 100.0) < 0.2, f"a full-scale 1 kHz sine at 100% volume = the calibration ({lv:.2f} dB)")
    lv = h.level_db(float(an.mean_square(sine(1000, 0.1))[0]), 1.0, 100.0)
    check(abs(lv - 80.0) < 0.2, f"-20 dBFS -> 80 dB ({lv:.2f})")
    lv = h.level_db(float(an.mean_square(sine(1000))[0]), 0.5, 100.0)
    check(abs(lv - (100 + 20 * math.log10(0.5))) < 0.2, f"half the volume (linear) -> -6 dB ({lv:.2f})")
    lv = h.level_db(float(an.mean_square(sine(100))[0]), 1.0, 100.0)
    check(abs(lv - 80.9) < 0.6, f"bass counts less, like a dB(A) meter: 100 Hz full scale = {lv:.1f} dB")
    check(h.level_db(0.0, 1.0, 100) is None and h.level_db(0.5, 0.0, 100) is None, "silence / zero volume: no level")

    print("-- the limiter's ceiling")
    check(h.limiter_ceiling_dbfs(85, 100, 1.0) == -15.0, "85 dB on a 100 dB device at full volume: peaks at -15 dBFS")
    check(abs(h.limiter_ceiling_dbfs(85, 100, 0.5) - (-15 + 6.0206)) < 1e-3, "half volume: 6 dB more room")
    check(h.limiter_ceiling_dbfs(85, 100, 0.1) == 0.0, "quiet enough already: no limiting")

    print("-- exposure (WHO / ITU-T H.870: 80 dB(A) for 40 h a week)")
    e80 = 10 ** 8 * 40 * 3600
    check(abs(h.dose_fraction(e80) - 1.0) < 1e-9, "80 dB for 40 h = 100%")
    e83 = 10 ** 8.3 * 20 * 3600
    check(abs(h.dose_fraction(e83) - 1.0) < 0.01, "83 dB for 20 h = 100% too (3 dB halves the time)")
    check(abs(h.average_db(10 ** 7.5 * 10, 10) - 75) < 1e-9, "average while listening")


def dump(*objs):
    return list(objs)


def node(i, name, desc, cls="Audio/Sink", vols=(1.0, 1.0), mute=False, state="running", **props):
    return {"id": i, "type": "PipeWire:Interface:Node",
            "info": {"state": state, "props": {"node.name": name, "node.description": desc, "media.class": cls, **props},
                     "params": {"Props": [{"channelVolumes": list(vols), "mute": mute}]}}}


def monitor(i, nid, ch):
    return {"id": i, "type": "PipeWire:Interface:Port",
            "info": {"props": {"node.id": nid, "port.direction": "out", "port.monitor": True,
                               "port.name": f"monitor_{ch}", "audio.channel": ch}}}


def device(i, routes=(), **props):
    return {"id": i, "type": "PipeWire:Interface:Device", "info": {"props": props, "params": {"Route": list(routes)}}}


def test_devices():
    print("-- which outputs count as headphones")
    tmp_env()
    s = h.load_settings()
    d = dump(
        node(40, "bluez_output.AA_BB.1", "WH-1000XM4", **{"device.api": "bluez5"}),
        node(41, "alsa_output.pci-0000_00_1f.3.analog-stereo", "Built-in Audio Analog Stereo",
             **{"device.id": 30, "card.profile.device": 4}),
        device(30, [{"direction": "Output", "device": 4, "name": "analog-output-headphones", "description": "Headphones"}]),
        node(42, "alsa_output.pci-0000_01_00.1.hdmi-stereo", "HDMI / DisplayPort", **{"device.id": 31}),
        device(31),
        node(43, "alsa_output.usb-SteelSeries_Arctis_7-00.analog-stereo", "Arctis 7 Game", **{"device.form-factor": "headset"}),
        node(44, "alsa_output.pci-0000_00_1f.3.analog-stereo.2", "Speakers", **{"device.id": 32, "card.profile.device": 4}),
        device(32, [{"direction": "Output", "device": 4, "name": "analog-output-speaker", "description": "Speakers"}]),
        node(45, "conduit_virtual_speaker", "Conduit Virtual Speaker"),
        node(46, "spotify", "spotify", cls="Stream/Output/Audio"),
        monitor(100, 40, "FL"), monitor(101, 40, "FR"),
    )
    outs = {o["id"]: o for o in h.outputs_from_dump(d, s)}
    check(set(outs) == {40, 41, 42, 43, 44}, "real outputs only (not Conduit's, not app streams)")
    check(outs[40]["counted"] and outs[41]["counted"] and outs[43]["counted"],
          "Bluetooth, the jack's Headphones port and a headset count")
    check(not outs[42]["counted"] and not outs[44]["counted"], "HDMI and the Speakers port don't")
    check(outs[40]["monitor_ports"] == [(100, "FL"), (101, "FR")], "its monitor ports")
    s2 = {"devices": {"alsa_output.pci-0000_01_00.1.hdmi-stereo": {"kind": "headphones", "calibration": 95.0},
                      "bluez_output.AA_BB.1": {"kind": "speakers", "calibration": 100.0}}, "limit": 80, "notify": True}
    outs = {o["id"]: o for o in h.outputs_from_dump(d, s2)}
    check(outs[42]["counted"] and not outs[40]["counted"] and outs[40]["auto"] == "headphones",
          "your choice wins over the guess (and the guess is still shown)")


def test_service():
    print("-- the service: level, exposure, status")
    tmp_env()

    class FakeTap:
        def __init__(self, sid):
            self.sink_id, self.blocks = sid, []
    d = dump(node(40, "bluez_output.X", "Buds", **{"device.api": "bluez5"}, vols=(0.5, 0.5)),
             monitor(100, 40, "FL"), monitor(101, 40, "FR"))
    svc = h.Service.__new__(h.Service)
    svc.analyzer = h.Analyzer()
    svc.settings = h.load_settings()
    svc.history = h.History()
    svc.outputs = {o["id"]: o for o in h.outputs_from_dump(d, svc.settings)}
    svc.taps = {40: FakeTap(40)}
    svc.display, svc.levels, svc.last_audio = {}, {}, {}
    ms = svc.analyzer.mean_square(sine(1000, 0.5))          # -6 dBFS at 50% (linear) volume: 100-6-6 = 88
    now = time.time()
    for k in range(20):                                     # 10 s of it
        svc.taps[40].blocks = [ms] * 4
        sid, lvl = svc.tick(100.0 + k * 0.5, now)
    check(sid == 40 and abs(lvl - 87.96) < 0.3, f"88 dB: -6 dBFS through a 50% volume on a 100 dB device ({lvl:.2f})")
    st = svc.status(sid, lvl, now)
    check(st["status"] == "loud" and st["device"] == "Buds" and st["headphones"], "over 80: Loud")
    secs = 20 * 4 * h.BLOCK / h.RATE
    check(abs(st["today"]["seconds"] - secs) <= 1 and abs(st["week"]["avg"] - 88.0) < 0.3,
          f"exposure counted: {st['today']['seconds']} s at {st['week']['avg']} dB")
    want = 10 ** (st["week"]["avg"] / 10) * secs / (10 ** 8 * 144000) * 100
    check(abs(st["week"]["dose"] - want) < 0.05, f"dose {st['week']['dose']}% of the week")
    check(len(st["days"]) == 7 and st["days"][-1]["seconds"] > 0, "7 days for the chart, today last")
    t = 110.0
    svc.taps[40].blocks = [ms * 0] * 4                      # a paused player: its stream plays silence
    _sid, lvl = svc.tick(t, now)
    check(lvl is not None, "just gone quiet: the level falls for a moment")
    for k in range(1, 20):
        svc.taps[40].blocks = [ms * 0] * 4
        _sid, lvl = svc.tick(t + k * 0.5, now)
    check(lvl is not None and abs(lvl - h.QUIET_DB) < 0.01,
          f"a quiet stretch (10 s) rests at the floor instead of flicking to -- ({lvl:.1f} dB)")
    _sid, lvl = svc.tick(t + 20, now)
    check(lvl is not None, "...even with no audio arriving at all (the output went idle)")
    _sid, lvl = svc.tick(t + 31, now)
    check(lvl is None and svc.status(_sid, lvl, now)["status"] == "idle", "silent for 30 s: the meter says --")
    quiet = svc.analyzer.mean_square(sine(1000, 0.0005))
    for k in range(5):
        svc.taps[40].blocks = [quiet * 1e-2] * 4             # ~8 dB: technically sound, not audible
        _sid, lvl = svc.tick(t + 32 + k * 0.5, now)
    check(lvl is None, "barely-there noise (below 25 dB) doesn't count as sound")
    svc.taps[40].blocks = [ms] * 4
    _sid, lvl = svc.tick(t + 36, now)
    check(lvl is not None and lvl > 85, f"sound again: straight back to its level ({lvl:.1f} dB, no slow climb from zero)")
    svc.outputs[40]["muted"] = True
    svc.taps[40].blocks = [ms] * 4
    svc.tick(200.0, now)
    sid, lvl = svc.tick(202.0, now)
    check(lvl is None and svc.status(sid, lvl, now)["status"] == "idle", "muted: nothing reaches your ears")
    svc.history.save()
    again = h.History()
    check(again.summary(now)["today"]["seconds"] == svc.history.summary(now)["today"]["seconds"], "history saved and read back")


def test_server():
    print("-- the widget's live feed (127.0.0.1)")
    import socket
    import urllib.request
    sk = socket.socket(); sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]; sk.close()
    srv = h._StatusServer(port)
    srv.publish({"running": True, "level": 77.7})
    t0 = time.monotonic()
    for _ in range(20):
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=2).read()
    dt = (time.monotonic() - t0) / 20
    check(json.loads(body) == {"running": True, "level": 77.7}, "serves the live state")
    check(dt < 0.05, f"fast enough to poll 10x a second ({dt * 1000:.1f} ms a request, no process started)")
    srv.publish({"running": True, "level": 80.1})
    check(json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/status").read())["level"] == 80.1, "always the latest")
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/other")
        check(False, "only /status")
    except Exception:
        check(True, "only /status")
    srv.close()
    sk = socket.socket(); sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]; sk.close()
    # settings straight from the widget
    d = tmp_env()
    (d / "config" / "conduit").mkdir(parents=True, exist_ok=True)
    (d / "config" / "conduit" / "state.json").write_text(json.dumps({"version": 2, "speaker": {"volume": 1.0}}))
    svc = h.Service.__new__(h.Service)
    svc._changed = False
    srv = h._StatusServer(port, on_set=svc.apply_setting)

    def post(args):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/set", data=json.dumps({"args": args}).encode(),
                                     method="POST")
        try:
            return json.loads(urllib.request.urlopen(req, timeout=2).read())
        except urllib.error.HTTPError as e:
            return json.loads(e.read())
    import urllib.error
    r = post(["limiter-style", "elastic"])
    check(r == {"ok": True, "error": None} and h.limiter_settings()["style"] == "elastic" and svc._changed,
          "POST /set applies a setting and asks for an immediate republish")
    post(["limiter", "on"]); post(["limiter-db", 72])
    check(h.limiter_settings()["enabled"] and h.limiter_settings()["db"] == 72.0, "numbers too")
    r = post(["nonsense", "x"])
    check(r["ok"] is False and r["error"], f"a bad setting says so instead of failing silently ({r['error']!r})")
    busy = h._StatusServer(port)
    check(busy.httpd is None, "port taken: falls back to the status file instead of failing")
    srv.close()


def test_live_meter():
    print("-- the 60 fps meter (/level)")
    import socket
    import urllib.request
    import numpy as np
    tmp_env()
    d = dump(node(40, "bluez_output.X", "Buds", **{"device.api": "bluez5"}, vols=(0.5, 0.5)),
             monitor(100, 40, "FL"), monitor(101, 40, "FR"))
    tap = h.Tap({"id": 40, "name": "bluez_output.X", "monitor_ports": []})
    x = sine(1000, 0.5).astype(np.float32).tobytes()         # one BLOCK of stereo -6 dBFS
    an = h.Analyzer()
    tap.feed(x, an)
    check(tap.fresh == [] and tap.recent == b"", "not measured per chunk while nobody watches")
    tap.set_live(True)
    chunk = 341 * 8                                          # ~21 ms at 16 kHz, like PipeWire's quantum
    stream = x * 3
    for i in range(0, len(stream) - 5, chunk - 3):           # chunks that split frames, too
        tap.feed(stream[i:i + chunk - 3], an)
    check(len(tap.fresh) >= 4, f"a reading per chunk once the window is full ({len(tap.fresh)} readings)")
    check(all(abs(float(m[0]) - float(an.mean_square(sine(1000, 0.5))[0])) < 0.02 * float(m[0]) for m, _s in tap.fresh),
          "split frames reassembled: every reading is the same tone")
    tap.set_live(False)
    check(tap.fresh == [] and tap.recent == b"", "off again: buffers dropped")

    svc = h.Service.__new__(h.Service)
    svc.analyzer = an
    svc.settings = h.load_settings()
    svc.history = h.History()
    svc.outputs = {o["id"]: o for o in h.outputs_from_dump(d, svc.settings)}
    svc.taps = {40: tap}
    svc.display, svc.levels, svc.last_audio = {}, {}, {}
    svc.live_display, svc.live_last, svc.live_until = {}, {}, 0.0
    svc.live_body = b"{}"
    check(not svc.watched(), "nobody watching at first")
    svc.watch()
    check(svc.watched(), "asking for /level turns the fast meter on for a second")
    ms = an.mean_square(sine(1000, 0.5))
    for k in range(150):                                     # ~3 s of 21 ms chunks
        tap.fresh = [(ms, 341 / h.RATE)]
        svc.live_tick(100.0 + k * 0.021, time.time())
    lv = json.loads(svc.live_body)
    check(lv["live"] and abs(lv["level"] - 87.96) < 0.3 and lv["status"] == "loud" and lv["device"] == "Buds",
          f"same number as the slow meter: {lv['level']} dB on Buds")
    tap.fresh = [(ms * 0, 341 / h.RATE)] * 3
    svc.live_tick(104.0, time.time())
    lv2 = json.loads(svc.live_body)["level"]
    check(lv2 < lv["level"] - 0.5 and lv2 > 60, f"falls smoothly when it goes quiet ({lv2} dB after 64 ms)")
    tap.blocks = [ms] * 2
    svc.live_display[40] = 10 ** 7.0
    svc.live_until = 1e18                                   # (fake clock: watched for sure)
    _sid, lvl = svc.tick(104.05, time.time())
    check(abs(lvl - 70.0) < 0.01, "while watched, the full status shows the fast meter's number (no flicker)")

    sk = socket.socket(); sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]; sk.close()
    svc.live_until = 0.0
    srv = h._StatusServer(port, on_level=svc.watch)
    body = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/level", timeout=2).read())
    check(body.get("live") is True and svc.watched(), "GET /level serves the meter and keeps it measuring")
    t0 = time.monotonic()
    for _ in range(60):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/level", timeout=2).read()
    dt = (time.monotonic() - t0) / 60
    check(dt < 0.016, f"cheap enough for 60 a second ({dt * 1000:.2f} ms a request)")
    srv.close()


def test_cli():
    print("-- conduit-hearing set / status")
    d = tmp_env()
    h.main(["set", "calibration", "bluez_output.X", "106"])
    h.main(["set", "kind", "alsa_output.y", "headphones"])
    h.main(["set", "notify", "off"])
    s = h.load_settings()
    check(s["devices"]["bluez_output.X"]["calibration"] == 106 and s["devices"]["alsa_output.y"]["kind"] == "headphones"
          and s["notify"] is False, "settings saved")
    (d / "config" / "conduit").mkdir(parents=True, exist_ok=True)
    (d / "config" / "conduit" / "state.json").write_text(json.dumps({"version": 2, "speaker": {"volume": 1.0}}))
    h.main(["set", "limiter", "on"])
    h.main(["set", "limiter-db", "92"])
    raw = json.loads((d / "config" / "conduit" / "state.json").read_text())
    check(raw["speaker"]["limiter"] == {"enabled": True, "db": 92.0} and raw["speaker"]["volume"] == 1.0,
          "the limiter is Conduit's setting (state.json), the rest of the file kept")
    h.main(["set", "limiter-style", "elastic"])
    h.main(["set", "limiter-ratio", "3:1"])
    ls = h.limiter_settings()
    check(ls["style"] == "elastic" and ls["ratio"] == 3.0, "elastic style and ratio from the CLI (the widget's switch)")
    h.main(["set", "limiter-db", "500"])
    check(h.limiter_settings()["db"] == h.LIMITER_MAX_DB, "clamped to a sane range")


if __name__ == "__main__":
    try:
        import numpy  # noqa: F401
    except ImportError:
        print("SKIP (needs numpy)")
        sys.exit(0)
    test_math()
    test_devices()
    test_service()
    test_server()
    test_live_meter()
    test_cli()
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nall passed")
    sys.exit(1 if FAILS else 0)
