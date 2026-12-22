"""The soundboard: library, packs, the command line and the window.
   QT_QPA_PLATFORM=offscreen python3 tests/test_soundboard.py"""
from __future__ import annotations
import json, struct, sys, tempfile, wave, zipfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent)); sys.path.insert(0, str(HERE))
import conduit_core as core
from fake_pw import standard_graph

FAILS = []
def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond: FAILS.append(msg)

d = Path(tempfile.mkdtemp())
core.CONFIG_DIR = d / "cfg"; core.STATE_FILE = core.CONFIG_DIR / "state.json"; core.LAYOUT_FILE = core.CONFIG_DIR / "layout.json"
core.LINK_CACHE_FILE = core.CONFIG_DIR / ".link_cache.json"; core.V1_BACKUP_FILE = core.CONFIG_DIR / "state.v1.backup.json"
core.notify_daemon = lambda: None
core.ensure_config_exists()
import conduit_soundboard as sbm

def make_wav(path, n=4800):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
        w.writeframes(struct.pack(f"<{n}h", *([1000, -1000] * (n // 2))))
    return path

src = d / "src"; src.mkdir()
horn = make_wav(src / "Air Horn.wav")
bruh = make_wav(src / "bruh.wav", 2400)
(src / "notes.txt").write_text("not audio")

# ---- library
st = core.load_state()
check(st["soundboard"] == core.default_soundboard() and st["mic"]["soundboard"] is False, "fresh state: empty library, soundboard off")
s1 = sbm.add_sound(st, horn)
check(s1["name"] == "Air Horn" and (sbm.sounds_dir() / "Air Horn.wav").is_file() and sbm.sound_path(s1).is_file(),
      "adding a file copies it into the sounds folder")
s2 = sbm.add_sound(st, horn, name="Horn 2")
check(sbm.sound_path(s2).name == "Air Horn (2).wav", "a second copy gets a unique file name")
added = sbm.import_path(st, src)
check([s["name"] for s in added] == ["bruh"], "importing a folder adds its audio files only (not ones already there)")
added = [s1] + added
check(sbm.find_sound(st, "air horn")["id"] == s1["id"] and sbm.find_sound(st, "bru")["name"] == "bruh"
      and sbm.find_sound(st, "zzz") is None, "find by name / unique prefix")
core.save_state(st)
st = core.load_state()
check(len(st["soundboard"]["sounds"]) == 3 and st["soundboard"]["next_id"] == 4, "library survives a save / load")
s4 = sbm.add_sound(st, horn, copy=False)
sbm.remove_sound(st, s4["id"])
check(len(st["soundboard"]["sounds"]) == 3 and horn.is_file(), "removing a sound never deletes a file outside the sounds folder")
st["soundboard"]["sounds"][0]["volume"] = 0.5
# ---- packs
pack = d / "pack.zip"
n = sbm.export_pack(st, pack)
with zipfile.ZipFile(pack) as z:
    names = z.namelist()
    man = json.loads(z.read(sbm.MANIFEST))
check(n == 3 and sbm.MANIFEST in names and len([x for x in names if x.startswith("sounds/")]) == 3
      and man["sounds"][0]["volume"] == 0.5, "export writes a pack: manifest + sound files")
st2 = core.default_state()
got = sbm.import_path(st2, pack)
check([s["name"] for s in got] == [s["name"] for s in st["soundboard"]["sounds"]] and got[0]["volume"] == 0.5,
      "importing the pack restores names and volumes")
check(sbm.import_path(st2, pack) == [], "importing the same pack again adds nothing")
plain = d / "plain.zip"
with zipfile.ZipFile(plain, "w") as z:
    z.write(bruh, "x/yeet.wav"); z.writestr("readme.txt", "hi")
check([s["name"] for s in sbm.import_path(core.default_state(), plain)] == ["yeet"], "a plain zip of audio files imports too")
try:
    sbm.import_path(st2, src / "notes.txt"); ok = False
except ValueError:
    ok = True
check(ok, "a non-audio file is refused")
# ---- devices / commands
st = core.load_state()
gm = core.add_conduit(st, "Game Mix")
check(sbm.resolve_device(st, "Mic") == "mic" and sbm.resolve_device(st, "speaker") == "speaker"
      and sbm.resolve_device(st, "game mix") == f"custom.{gm['id']}" and sbm.resolve_device(st, "nope") is None,
      "devices by name")
import shutil as _sh
_which = _sh.which
sbm.shutil.which = lambda x: "/usr/bin/ffmpeg" if x == "ffmpeg" else _which(x)
cmds = sbm.play_commands(horn, "mic", 1.0)
check(len(cmds) == 1 and cmds[0][:3] == ["pw-play", "--target", "conduit_soundboard_mic"]
      and any("conduit_sbplay_" in a for a in cmds[0]) and any("state.restore-props = false" in a for a in cmds[0]),
      "a wav at full volume plays straight into the device's soundboard sink")
cmds = sbm.play_commands(horn, "mic", 0.8)
check(len(cmds) == 2 and "volume=0.8000" in cmds[0] and "--volume" not in cmds[1],
      "a volume is baked into the audio by ffmpeg (pw-play's --volume comes too late / gets restored over)")
cmds = sbm.play_commands(src / "clip.m4a", "speaker")
check(len(cmds) == 2 and cmds[0][0] == "ffmpeg" and cmds[1][-1] == "-" and "-af" not in cmds[0],
      "formats libsndfile can't read go through ffmpeg")
sbm.shutil.which = lambda x: None if x == "ffmpeg" else _which(x)
cmds = sbm.play_commands(horn, "mic", 0.8)
check(len(cmds) == 1 and "0.800" in cmds[0], "without ffmpeg: pw-play --volume")
sbm.shutil.which = _which
core.save_state(st)

# ---- the command line
import conduit_gui
played = []
sbm.play = lambda path, box, volume=1.0, wait=False: played.append((Path(path).name, box, round(volume, 3))) or type("P", (), {"wait": lambda s: 0})()
sbm.live_sinks = lambda: {core.soundboard_node_name(b) for b in ("mic", "speaker", f"custom.{gm['id']}")}
def run(*argv):
    try:
        conduit_gui.handle_cli_args(list(argv)); return 0
    except SystemExit as e:
        return e.code
st = core.load_state(); sbm.import_path(st, src); core.save_state(st)
rc = run("--soundboard=mic", "--sound=bruh")
check(rc == 0 and played[-1] == ("bruh.wav", "mic", 1.0), f"--soundboard=mic --sound=bruh plays it into the mic ({played[-1:]})")
check(core.load_state()["mic"]["soundboard"], "...and turns the mic's soundboard on (it was off)")
rc = run("--soundboard=mic,Game Mix", f"--sound={bruh}", "--sound-volume=0.5")
check(rc == 0 and played[-2:] == [("bruh.wav", "mic", 0.5), ("bruh.wav", f"custom.{gm['id']}", 0.5)],
      "--sound takes a file; several devices; --sound-volume")
st = core.load_state()
st["mic"]["soundboard_volume"] = 5.0; st["custom"]["conduits"][0]["soundboard_volume"] = 0.5
core.save_state(st)
rc = run("--soundboard=mic,Game Mix", "--sound=bruh")
check(rc == 0 and played[-2:] == [("bruh.wav", "mic", 1.0), ("bruh.wav", f"custom.{gm['id']}", 1.0)],
      "the device volume isn't baked into the sound (it's the soundboard sink's volume, set by the daemon)")
st = core.load_state()
check(core.soundboard_volume(st, "mic") == 5.0 and core.soundboard_volume(st, "speaker") == 1.0, "soundboard volume per device is saved")
st["mic"]["soundboard_volume"] = 99
check(core.normalize(st)["mic"]["soundboard_volume"] == core.SOUNDBOARD_VOLUME_MAX, "...capped at 10")
st["mic"]["soundboard_volume"] = 1.0; st["custom"]["conduits"][0]["soundboard_volume"] = 1.0
core.save_state(st)
rc = run("--sound=bruh")
check(rc == 0 and sorted(b for _n, b, _v in played[-2:]) == sorted(["mic", f"custom.{gm['id']}"]),
      "no --soundboard: every device whose soundboard is on")
check(run("--soundboard=nowhere", "--sound=bruh") == 1, "unknown device -> error")
check(run("--soundboard=mic", "--sound=nothing-like-this") == 1, "unknown sound -> error")
check(run("--list-sounds") == 0 and run("--export-sounds", str(d / "cli.zip")) == 0 and (d / "cli.zip").is_file(),
      "--list-sounds / --export-sounds")
before = len(core.load_state()["soundboard"]["sounds"])
check(run("--import-sounds", str(plain)) == 0 and len(core.load_state()["soundboard"]["sounds"]) == before + 1, "--import-sounds")

# ---- the window
from PySide6.QtCore import Qt, QMimeData, QUrl
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import qt_ui_kit as kit
app = QApplication(sys.argv); kit.install(app)
from conduit_layout import Layout
from conduit_controller import Controller
import conduit_soundboard_view as sbv
pw, ids = standard_graph()
c = Controller(Layout())
dump = pw.dump()
for b in ("mic", "speaker"):
    nid = pw.add_node(core.soundboard_node_name(b), "sb", "Audio/Sink", ins=("FL", "FR"), outs=("FL", "FR"))
c.set_snapshot(core.Snapshot(pw.dump()))
dlg = sbv.SoundboardDialog(c); dlg.show(); QTest.qWait(80)
check(set(dlg.dev_boxes) == set(core.all_boxes(c.state)) and dlg.dev_boxes["mic"].isChecked()
      and not dlg.dev_boxes["speaker"].isChecked(), "Play into: a checkbox per device, showing its soundboard option")
check(not dlg.dev_vols["speaker"].isEnabled() and dlg.dev_vols["mic"].isEnabled(), "a volume per device (enabled when ticked)")
dlg.dev_boxes["speaker"].setChecked(True); QTest.qWait(30)
check(c.state["speaker"]["soundboard"], "ticking Speaker turns its soundboard on")
dlg.dev_vols["mic"].setValue(5.0); dlg.dev_vols["speaker"].setValue(0.5); QTest.qWait(30)
check(c.state["mic"]["soundboard_volume"] == 5.0 and c.state["speaker"]["soundboard_volume"] == 0.5,
      "the volume boxes set each device's soundboard volume")
check(len(dlg.pads) == len(c.state["soundboard"]["sounds"]), f"a pad per sound ({len(dlg.pads)})")
played.clear()
sid = next(s["id"] for s in c.state["soundboard"]["sounds"] if s["name"] == "bruh")
QTest.mouseClick(dlg.pads[sid], Qt.LeftButton); QTest.qWait(30)
check(sorted(b for _n, b, _v in played) == ["custom.%d" % gm["id"], "mic", "speaker"] or
      sorted(b for _n, b, _v in played) == ["mic", "speaker"], f"clicking a pad plays into the ticked devices ({played})")

check("--soundboard=" in dlg.command_for(sid) and '--sound="bruh"' in dlg.command_for(sid), "Copy Command gives the CLI line")
n0 = len(c.state["soundboard"]["sounds"])
md = QMimeData(); md.setUrls([QUrl.fromLocalFile(str(horn))])
dlg._add_paths([str(make_wav(src / "new one.wav", 1200))]); QTest.qWait(30)
check(len(c.state["soundboard"]["sounds"]) == n0 + 1 and len(dlg.pads) == n0 + 1, "adding files adds pads")
dlg._remove(sid); QTest.qWait(30)
check(sid not in dlg.pads and all(s["id"] != sid for s in c.state["soundboard"]["sounds"]), "remove")
dlg.search.setText("air"); QTest.qWait(30)
check(len(dlg.pads) >= 1 and all("air" in s["name"].lower() for s in c.state["soundboard"]["sounds"] if s["id"] in dlg.pads),
      "the filter narrows the pads")
dlg.grab(); dlg.close()

# ---- DeepFilterNet strength tuner (live, with A/B listening)
import conduit_nstune, conduit_listen
core.set_noise_suppression(c.state, "mic", "deepfilter"); c.commit(); QTest.qWait(30)
tun = conduit_nstune.open_tuner(None, c, "mic"); QTest.qWait(50)
check(tun.slider.isEnabled() and tun.slider.value() == 100, "the tuner shows DeepFilterNet's strength (Maximum)")
tun.slider.setValue(24); QTest.qWait(200)
check(core.load_state()["mic"]["ns_strength"] == 24.0 and "Strong" in tun.value.text(),
      "dragging the slider saves the strength (the daemon pushes it live)")
mgr = conduit_listen.manager(c)
spawned = []
mgr.spawn = lambda cmd: (spawned.append(cmd), type("P", (), {"kill": lambda s: None})())[1]
tun.listen_cb.setChecked(True); QTest.qWait(30)
check(mgr.is_on(core.NS_MIC) and not mgr.is_on(core.HUB_MIC), "Listen plays the denoised mic")
tun.orig_cb.setChecked(True); QTest.qWait(30)
check(mgr.is_on(core.HUB_MIC) and not mgr.is_on(core.NS_MIC), "Original switches to the mic before noise suppression (A/B)")
tun.close(); QTest.qWait(30)
check(not mgr.is_on(core.HUB_MIC) and not mgr.is_on(core.NS_MIC), "closing the tuner stops its listening")
mgr.spawn = mgr._spawn

# ---- model menus + DPDFNet in the tuner
import conduit_dialogs as cdlg
core.atomic_write_json(core.CONFIG_DIR / core.CAPABILITIES_FILE_NAME,
                       {"deepfilter": True, "deepfilter_full": False, "deepfilter_model": "low-latency",
                        "dpdfnet": True, "dpdfnet_model": "dpdfnet2", "rnnoise": True, "webrtc": True})
m = cdlg.noise_suppression_menu(None, "deepfilter", lambda k: None, **cdlg.ns_settings(c, "mic"))
subs = {a.text().split(":")[0]: a.menu() for a in m.actions() if a.menu() is not None}
check("DeepFilterNet Model" in subs and "DeepFilterNet Strength" in subs, f"DeepFilterNet: strength + model menus ({list(subs)})")
items = {a.text().split(" — ")[0]: a for a in subs["DeepFilterNet Model"].actions() if a.text()}
check(items["Default"].isChecked() and "Low latency" in items["Default"].text(), "Default (the NixOS config's: Low latency) is picked")
check(not items["Full"].isEnabled() and "not installed" in items["Full"].text(), "Full is greyed out until it's built")
items["Low latency"].trigger(); QTest.qWait(30)
check(core.load_state()["mic"].get("deepfilter_model") == "low-latency", "picking a model saves it for this device")
items["Default"].trigger(); QTest.qWait(30)
check("deepfilter_model" not in core.load_state()["mic"], "Default goes back to the NixOS config's")
core.set_noise_suppression(c.state, "mic", "dpdfnet"); c.commit(); QTest.qWait(30)
m = cdlg.noise_suppression_menu(None, "dpdfnet", lambda k: None, **cdlg.ns_settings(c, "mic"))
subs = {a.text().split(":")[0]: a.menu() for a in m.actions() if a.menu() is not None}
items = {a.text().split(" — ")[0]: a for a in subs.get("DPDFNet Model", m).actions() if a.text()}
check("DPDFNet Strength" in subs and "DPDFNet-8" in items and items["DPDFNet-8"].isEnabled(), "DPDFNet: strength + model menus")
items["DPDFNet-8"].trigger(); QTest.qWait(30)
check(core.load_state()["mic"].get("dpdfnet_model") == "dpdfnet8", "DPDFNet-8 picked")
labels = [a.text() for a in m.actions()]
check(any(t.startswith("DPDFNet (newest") for t in labels), "DPDFNet is in the method list")
tun = conduit_nstune.open_tuner(None, c, "mic"); QTest.qWait(50)
check(tun.slider.isEnabled() and "DPDFNet" in tun.method.text() and "DPDFNet-8" in tun.method.text(),
      f"the tuner tunes DPDFNet too ({tun.method.text()!r})")
tun.close()
core.atomic_write_json(core.CONFIG_DIR / core.CAPABILITIES_FILE_NAME, {"dpdfnet": False})
check(cdlg.method_label("dpdfnet", "DPDFNet").endswith("(not installed)"), "a method that isn't installed says so")
(core.CONFIG_DIR / core.CAPABILITIES_FILE_NAME).unlink()
core.set_noise_suppression(c.state, "mic", "none"); c.commit()

# ---- Loudness Limit menu
from PySide6.QtWidgets import QMenu as _QMenu
mm = _QMenu()
sub = cdlg.add_limiter_menu(mm, None, c, "speaker")
check(sub is not None and sub.title() == "Loudness Limit: Off", f"off by default ({sub.title() if sub else None})")
acts = {a.text(): a for a in sub.actions() if a.text()}
acts["90 dB"].trigger(); QTest.qWait(30)
check({k: core.load_state()["speaker"]["limiter"][k] for k in ("enabled", "db")} == {"enabled": True, "db": 90.0}, "a preset turns it on at that level")
mm = _QMenu(); sub = cdlg.add_limiter_menu(mm, None, c, "speaker")
check(sub.title() == "Loudness Limit: 90 dB", "the menu shows it")
{a.text(): a for a in sub.actions() if a.text()}["Limit Loud Sounds"].trigger(); QTest.qWait(30)
check(core.load_state()["speaker"]["limiter"]["enabled"] is False and core.load_state()["speaker"]["limiter"]["db"] == 90.0,
      "unchecking turns it off and keeps the level")
_keep_m = _QMenu(); msub = cdlg.add_limiter_menu(_keep_m, None, c, "mic")
macts = {a.text(): a for a in msub.actions() if a.text()}
check("-6 dBFS" in macts and "90 dB" not in macts, "the mic gets one too, in dBFS peak levels")
macts["-10 dBFS"].trigger(); QTest.qWait(30)
check(core.load_state()["mic"]["limiter"]["enabled"] and core.load_state()["mic"]["limiter"]["peak"] == -10.0,
      "a mic preset sets its peak level")
cell = core.new_cell(c.state, "spotify", "speaker"); c.commit()
_keep_c = _QMenu(); csub = cdlg.add_limiter_menu(_keep_c, None, c, cell["id"])
{a.text(): a for a in csub.actions() if a.text()}["85 dB"].trigger(); QTest.qWait(30)
check(core.cell_by_id(core.load_state(), cell["id"])["limiter"]["db"] == 85.0, "and any app or device")

# entry points
from conduit_gui import ConduitWindow
w = ConduitWindow(c); w.resize(1300, 850); w.show(); QTest.qWait(80)
QTest.mouseClick(w.sb_btn, Qt.LeftButton); QTest.qWait(60)
check(sbv._open.get(id(c)) is not None and sbv._open[id(c)].isVisible(), "the toolbar's Soundboard button opens the window")
sbv._open[id(c)].close()
w.graph.set_soundboard("mic", False); QTest.qWait(20)
check(not c.state["mic"]["soundboard"], "the hub menu's Soundboard option toggles it")
print("\nALL PASS" if not FAILS else f"\n{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
