"""Drive the graph / list editors with real mouse events, offscreen.
   QT_QPA_PLATFORM=offscreen python3 tests/test_gui.py"""
from __future__ import annotations
import json, sys, tempfile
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
core.CONFIG_DIR = d; core.STATE_FILE = d / "state.json"; core.LAYOUT_FILE = d / "layout.json"
core.LINK_CACHE_FILE = d / ".link_cache.json"; core.V1_BACKUP_FILE = d / "state.v1.backup.json"
RESTARTS = []
core.notify_daemon = lambda: RESTARTS.append(1)

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import qt_ui_kit as kit
app = QApplication(sys.argv); kit.install(app)
from conduit_layout import Layout
from conduit_controller import Controller
from conduit_gui import ConduitWindow
import conduit_graph as cg

st = core.default_state()
core.add_conduit(st, "Game Mix")
spotify = core.new_cell(st, "spotify", "speaker")
ryzen = core.new_cell(st, "Ryzen HD Audio Controller Analog Stereo", "speaker", speaker=True)
discord = core.new_cell(st, "Chromium input", "mic")
core.save_state(st)

layout = Layout()
layout.set_ui("auto_refresh", False)
c = Controller(layout)
pw, ids = standard_graph()
c.set_snapshot(core.Snapshot(pw.dump()))
w = ConduitWindow(c); w.resize(1500, 950); w.show()
QTest.qWait(400)
g = w.graph

def view(box): return g.box_widgets[box].view
def item(box, cid): return view(box).cells[cid]
def port_global(box, cid, side, ch):
    it = item(box, cid); v = view(box)
    r = it.port_rect(side, ch); sp = it.mapToScene(r.center())
    return v.viewport().mapToGlobal(v.mapFromScene(sp))
def send(widget, etype, gpos, button, buttons, mods=Qt.NoModifier):
    local = widget.mapFromGlobal(gpos)
    ev = QMouseEvent(etype, QPointF(local), QPointF(gpos), button, buttons, mods)
    QApplication.sendEvent(widget, ev)
def drag(src_box, a_gpos, b_gpos, button=Qt.LeftButton, mods=Qt.NoModifier):
    vp = view(src_box).viewport()
    send(vp, QEvent.MouseButtonPress, a_gpos, button, button, mods)
    for t in (0.25, 0.5, 0.75, 1.0):
        p = a_gpos + (b_gpos - a_gpos) * t
        send(vp, QEvent.MouseMove, QPoint(int(p.x()), int(p.y())), Qt.NoButton, button, mods)
    send(vp, QEvent.MouseButtonRelease, b_gpos, button, Qt.NoButton, mods)
    QTest.qWait(50)
def click(box, gpos, button=Qt.LeftButton, mods=Qt.NoModifier):
    vp = view(box).viewport()
    send(vp, QEvent.MouseButtonPress, gpos, button, button, mods)
    send(vp, QEvent.MouseButtonRelease, gpos, button, Qt.NoButton, mods)
    QTest.qWait(30)

for box in ("speaker", "mic", "custom.1"):
    view(box).fit()
QTest.qWait(100)

# 1. Both -> Both drag: spotify -> virtual speaker makes L and R links
drag("speaker", port_global("speaker", spotify["id"], "out", "*"), port_global("speaker", core.HUB_SPEAKER, "in", "*"))
links = [l for l in c.state["links"] if l["src"] == spotify["id"] and l["dst"] == core.HUB_SPEAKER]
check(sorted((l["src_port"], l["dst_port"]) for l in links) == [("FL", "FL"), ("FR", "FR")], "Both drag makes L+R links")
check(json.loads(core.STATE_FILE.read_text())["links"], "auto-apply wrote state.json")
QTest.qWait(700)
check(RESTARTS, "auto-apply notified the daemon (debounced)")

# 2. single port: spotify L -> ryzen R (bypass) -> anti-link created
drag("speaker", port_global("speaker", spotify["id"], "out", "FL"), port_global("speaker", ryzen["id"], "in", "FR"))
check(any(l["src"] == spotify["id"] and l["dst"] == ryzen["id"] and l["src_port"] == "FL" and l["dst_port"] == "FR"
          for l in c.state["links"]), "single-port link L -> R")
anti = [l for l in c.state["links"] if l.get("anti")]
check(len(anti) == 1 and anti[0]["dst"] == core.HUB_SPEAKER and anti[0]["blocked"], "bypass made a default anti-link")

# 3. cross-box drag: virtual mic out (mic box) -> custom conduit hub in (custom.1)
drag("mic", port_global("mic", core.HUB_MIC, "out", "*"), port_global("custom.1", core.hub_custom(1), "in", "*"))
x = [l for l in c.state["links"] if l["src"] == core.HUB_MIC and l["dst"] == core.hub_custom(1)]
check(len(x) == 2, "cross-box link by dragging between boxes")
QTest.qWait(50)
check(any(k for k, *_ in g._cross if k == x[0]["id"]), "cross-box link drawn by the overlay")

# 4. middle click a cell -> blocked; again -> unblocked
it = item("speaker", spotify["id"]); v = view("speaker")
center = v.viewport().mapToGlobal(v.mapFromScene(it.mapToScene(QPointF(cg.CELL_W / 2, 8))))
click("speaker", center, Qt.MiddleButton)
check(core.cell_by_id(c.state, spotify["id"])["blocked"], "middle click blocks a cell")
check(c.cell_status(spotify["id"]) == "blocked", "blocked state wins")
click("speaker", center, Qt.MiddleButton)
check(not core.cell_by_id(c.state, spotify["id"])["blocked"], "middle click again unblocks")

# 5. click a link to select, middle-click to block, Delete removes
lk = next(l for l in c.state["links"] if l["src"] == spotify["id"] and l["dst"] == core.HUB_SPEAKER)
li = view("speaker").links[lk["id"]]
mid = li.path.pointAtPercent(0.5)
gmid = v.viewport().mapToGlobal(v.mapFromScene(mid))
click("speaker", gmid)
check(g.selected == {lk["id"]}, "click selects a link")
click("speaker", gmid, Qt.MiddleButton)
check(core.link_by_id(c.state, lk["id"])["blocked"], "middle click blocks a link")
g.selected = {lk["id"]}
g.delete_selected()
check(core.link_by_id(c.state, lk["id"]) is None, "Delete removes the selected link")

# 6. rubber band selects links
r0 = v.viewport().mapToGlobal(QPoint(2, 2)); r1 = v.viewport().mapToGlobal(QPoint(v.viewport().width() - 3, v.viewport().height() - 3))
drag("speaker", r0, r1)
check(len(g.selected) >= 2, f"rectangle drag selects several links ({len(g.selected)})")

# 7. drag a cell into another box
it = item("speaker", spotify["id"])
start = v.viewport().mapToGlobal(v.mapFromScene(it.mapToScene(QPointF(cg.CELL_W / 2, 10))))
mv = view("mic"); target = mv.viewport().mapToGlobal(mv.viewport().rect().center())
drag("speaker", start, target)
QTest.qWait(50)
check(core.cell_by_id(c.state, spotify["id"])["box"] == "mic", "dragging a cell onto another box moves it there")
check(spotify["id"] in view("mic").cells, "...and it's drawn there")

# 8. positions persist in layout.json, not state.json
layout.save_now()
lay = json.loads(core.LAYOUT_FILE.read_text())
check(spotify["id"] in lay["positions"], "cell position saved in layout.json")
check("positions" not in json.loads(core.STATE_FILE.read_text()), "state.json has no positions")

# 9. zoom per box
before = view("speaker").zoom, view("mic").zoom
view("speaker").set_zoom(view("speaker").zoom * 1.5)
check(view("mic").zoom == before[1] and view("speaker").zoom != before[0], "zoom is per box")

# 9b. the wheel eases into the new zoom; drawing is cached
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QGraphicsItem, QGraphicsView
sv = view("speaker"); z0 = sv.zoom
vp = sv.viewport(); c0 = QPointF(vp.width() / 2, vp.height() / 2)
QApplication.sendEvent(vp, QWheelEvent(c0, QPointF(vp.mapToGlobal(c0.toPoint())), QPoint(0, 0), QPoint(0, 120),
                                       Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False))
mid = sv.zoom
QTest.qWait(400)
check(z0 < mid < z0 * 1.15 - 1e-6 and abs(sv.zoom - z0 * 1.15) < 1e-6, f"wheel zoom eases in ({z0:.3f} -> {mid:.3f} -> {sv.zoom:.3f})")
cells = [x for x in sv.cells.values() if not x.ghost]
check(all(x.cacheMode() == QGraphicsItem.DeviceCoordinateCache for x in cells) and
      sv.cacheMode() == QGraphicsView.CacheBackground, "cells and background are cached")
linked = lambda x, l: getattr(l, "ends", None) is not None and (l.ends[0] is x or l.ends[2] is x)

# 9c. close to tray / launching again: one window, one tray icon
import os, conduit_gui
conduit_gui.SINGLE_INSTANCE = f"conduit-gui-test-{os.getpid()}"
conduit_gui._windows[:] = [w]
srv = conduit_gui.serve_instance(app)
w.close_to_tray(); QTest.qWait(30)
first_tray = w._tray
w._restore(); QTest.qWait(30)
w.close_to_tray(); w.close_to_tray(); QTest.qWait(30)
check(w._tray is first_tray and not w.isVisible(), "closing to the tray again reuses the one tray icon")
check(conduit_gui.raise_running_instance(), "a second launch finds the running instance")
QTest.qWait(150)
check(w.isVisible() and not w._tray.isVisible(), "...which shows its window (and leaves the tray) instead of starting another copy")
srv.close()
conduit_gui.SINGLE_INSTANCE = f"conduit-gui-none-{os.getpid()}"
check(not conduit_gui.raise_running_instance(), "with nothing running, a launch starts normally")

# 10. fullscreen
g.toggle_fullscreen("custom.1"); QTest.qWait(50)
check(not g.box_widgets["speaker"].isVisible() and g.box_widgets["custom.1"].isVisible(), "fullscreen hides other boxes")
g.escape(); QTest.qWait(50)
check(g.box_widgets["speaker"].isVisible(), "Esc restores")

# 11. hub disable dims box
g._toggle_box_enabled("speaker"); QTest.qWait(50)
check(not c.state["speaker"]["enabled"], "hub right-click disable")
g._toggle_box_enabled("speaker"); QTest.qWait(50)

# 12. outcome mode
cid = discord["id"]
g.start_outcome(cid, [{"kind": "active", "outcomes": {}}], 0)
target_cell = spotify["id"]   # now in mic box
tit = item("mic", target_cell); mvv = view("mic")
pt = mvv.viewport().mapToGlobal(mvv.mapFromScene(tit.mapToScene(QPointF(cg.CELL_W / 2, 8))))
click("mic", pt, Qt.MiddleButton)
check(g.outcome["outcomes"].get(target_cell) == "block", "outcome: middle click once = block")
click("mic", pt, Qt.MiddleButton)
check(g.outcome["outcomes"].get(target_cell) == "unblock", "outcome: twice = unblock")
click("mic", pt, Qt.MiddleButton); click("mic", pt, Qt.MiddleButton)
import conduit_dialogs
orig = conduit_dialogs.EventDialog.exec
conduit_dialogs.EventDialog.exec = lambda self: 1
g.finish_outcome(True); QTest.qWait(80)
conduit_dialogs.EventDialog.exec = orig
ev = core.cell_by_id(c.state, cid)["events"]
check(ev and ev[0]["outcomes"] == {target_cell: "block"}, "outcome saved onto the event")

# 13. manual save mode
w.auto_apply.setChecked(False)
n_before = len(RESTARTS)
core.cell_by_id(c.state, cid)["volume"] = 2.0; c.commit()
check(c.dirty and w.save_btn.isVisible() and w.save_btn.isEnabled(), "auto-apply off: edit is pending, Save enabled")
check(json.loads(core.STATE_FILE.read_text()) != c.state, "...not written yet")
w.save_btn.click(); QTest.qWait(120)
check(not c.dirty and core.cell_by_id(core.load_state(), cid)["volume"] == 2.0, "Save writes it")
w.auto_apply.setChecked(True)

# 14. external change (daemon event) is picked up
raw = json.loads(core.STATE_FILE.read_text())
for cc in raw["cells"]:
    if cc["id"] == ryzen["id"]: cc["blocked"] = True
core.atomic_write_json(core.STATE_FILE, raw)
for _ in range(20):
    QTest.qWait(50)
    if core.cell_by_id(c.state, ryzen["id"])["blocked"]: break
check(core.cell_by_id(c.state, ryzen["id"])["blocked"], "daemon's event block shows up in the GUI")

# 15. list editor: add, toggle, remove; preserves graph-only data
w.mode_group.button(1).click(); QTest.qWait(300)
le = w.list
sec = le.panels["speaker"].inputs
idx = next(i for i in range(sec.combo.count()) if sec.combo.itemData(i) == "Chromium")
sec._add(idx); QTest.qWait(50)
chrome = next(cc for cc in c.state["cells"] if cc["label"] == "Chromium" and cc["box"] == "speaker")
cl = [l for l in c.state["links"] if l["src"] == chrome["id"] and l["dst"] == core.HUB_SPEAKER]
check(len(cl) == 2, "list Add makes per-port links to the hub")
row = sec.rows[chrome["id"]]
row.enabled.setChecked(False)
check(all(core.link_by_id(c.state, l["id"])["blocked"] for l in cl), "list checkbox blocks the links")
n_links = len(c.state["links"])
ev_cell = core.cell_by_id(c.state, cid)
row._remove(); QTest.qWait(50)
check(len(c.state["links"]) == n_links - 2 and core.cell_by_id(c.state, chrome["id"]) is None, "list ✕ removes its links (and the unused cell)")
check(core.cell_by_id(c.state, cid)["events"], "events untouched by list edits")
check(any(l.get("anti") for l in c.state["links"]), "bypass anti-link untouched by list edits")

# 15b. conduits can be added to each other from the list (hub to hub)
gbox = core.all_boxes(c.state)[2]
gid = gbox.split(".")[1]
gout = le.panels[gbox].outputs
datas = [gout.combo.itemData(i) for i in range(gout.combo.count())]
check(any(d and d.endswith(core.HUB_SPEAKER) for d in datas) and any(d and d.endswith(core.HUB_MIC) for d in datas),
      f"a Custom Conduit's Output offers the Speaker and Microphone ({[gout.combo.itemText(i) for i in range(gout.combo.count())][:4]})")
sout = le.panels["speaker"].outputs
sdatas = [sout.combo.itemData(i) for i in range(sout.combo.count())]
check(any(d and d.endswith(core.hub_custom(gid)) for d in sdatas), "the Speaker's Output offers the Custom Conduit")
mout = le.panels["mic"].outputs
check(core.hub_custom(gid) in mout.rows or
      any(d and d.endswith(core.hub_custom(gid)) for d in (mout.combo.itemData(i) for i in range(mout.combo.count()))),
      "the Microphone's Output offers the Custom Conduit (or already lists it)")
gout._add(next(i for i, d in enumerate(datas) if d and d.endswith(core.HUB_SPEAKER))); QTest.qWait(80)
hl = [l for l in c.state["links"] if l["src"] == core.hub_custom(gid) and l["dst"] == core.HUB_SPEAKER]
check(len(hl) == 2 and core.HUB_SPEAKER in gout.rows, "adding it links the conduit's hub to the Virtual Speaker (L and R)")
check(not any((gout.combo.itemData(i) or "").endswith(core.HUB_SPEAKER) for i in range(gout.combo.count())),
      "...and it leaves the dropdown")
check(core.hub_custom(gid) in le.panels["speaker"].inputs.rows, "it shows as an Input of the Speaker")
gout.rows[core.HUB_SPEAKER]._remove(); QTest.qWait(50)
check(not [l for l in c.state["links"] if l["src"] == core.hub_custom(gid) and l["dst"] == core.HUB_SPEAKER],
      "✕ removes the hub-to-hub links again")

# 16. unmanaged toggle produces ghosts
w.mode_group.button(0).click(); QTest.qWait(200)
w.unmanaged.setChecked(True); QTest.qWait(100)
check(len(g.ghost_links) > 0, f"unmanaged links shown ({len(g.ghost_links)})")
gk = next(iter(g.ghost_links)); gl = g.ghost_links[gk]
n = len(c.state["links"])
g._adopt_ghost_link(gl, blocked=False); QTest.qWait(50)
check(len(c.state["links"]) == n + 1, "unmanaged link adopted into Conduit")

# 17. no unscoped stylesheets (kit lesson 7.1)
bad = []
for wdg in w.findChildren(__import__("PySide6.QtWidgets", fromlist=["QWidget"]).QWidget):
    ss = wdg.styleSheet().strip()
    if ss and "{" not in ss:
        bad.append((type(wdg).__name__, ss[:40]))
check(not bad, f"no unscoped stylesheets {bad[:3]}")

# ---- narrow windows: the headers and toolbar wrap instead of setting the window's minimum width
print("-- minimum width")
mw = w.minimumSizeHint().width()
check(mw <= 600, f"the window goes down to {mw} px (was 1031 before the headers wrapped)")
from conduit_header import BoxHeader
w.btn_list.click(); QTest.qWait(200)
hs = {h.box: h for h in w.findChildren(BoxHeader) if h.isVisible()}
check(hs["speaker"].limit.isVisible() and hs["mic"].limit.isVisible(),
      "the List tab has the Loudness Limit button (the mic too)")
from conduit_list import Row as _Row
_rows = [r for r in w.findChildren(_Row) if r.isVisible() and not core.is_hub(r.endpoint)]
check(_rows and all(r.lim.isVisible() for r in _rows), "...and every app / device row has its own")
core.set_limiter(w.c.state, "speaker", True, 90); w.c.commit(); QTest.qWait(100)
check(hs["speaker"].limit.text() == "Limit 90 dB ●", f"it shows the level when on ({hs['speaker'].limit.text()})")
w.resize(520, 800); QTest.qWait(300)
mh = hs["mic"]
check(all(x.isVisible() and x.geometry().bottom() <= mh.height() for x in (mh.mute, mh.vol)),
      "at 520 px every header control still fits (the header grows taller instead)")
w.btn_graph.click(); w.resize(1500, 950); QTest.qWait(200)

# ---- the Loudness Limit panel: drag to set, presets, +/-, scroll the button
print("-- loudness limit panel")
import conduit_limitview
from PySide6.QtGui import QWheelEvent
from PySide6.QtCore import QPointF
core.set_limiter(w.c.state, "speaker", False, 85); w.c.commit(); QTest.qWait(50)
hdr = next(h for h in w.findChildren(BoxHeader) if h.isVisible() and h.box == "speaker")
hdr.limit.click(); QTest.qWait(150)
lp = conduit_limitview._open.get((id(w.c), "speaker"))
check(lp is not None and lp.isVisible() and lp.slider.value() == 85 and not lp.on.isChecked(), "the Limit button opens the panel")
lp.slider.setValue(92); QTest.qWait(250)
st_ = core.load_state()["speaker"]["limiter"]
check({k: st_[k] for k in ("enabled", "db")} == {"enabled": True, "db": 92.0}, f"dragging sets it (and turns it on), applied while dragging: {st_}")
lp.minus.click(); lp.minus.click(); QTest.qWait(250)
check(core.load_state()["speaker"]["limiter"]["db"] == 90.0 and lp.value.text() == "90 dB", "- steps 1 dB")
next(b for b in lp.findChildren(kit.CustomButton) if b.text() == "80").click(); QTest.qWait(250)
check(core.load_state()["speaker"]["limiter"]["db"] == 80.0, "presets")
def wheel(widget, dy):
    pos = QPointF(widget.rect().center())
    ev = QWheelEvent(pos, QPointF(widget.mapToGlobal(pos.toPoint())), QPoint(0, 0), QPoint(0, dy), Qt.NoButton,
                     Qt.NoModifier, Qt.NoScrollPhase, False)
    QApplication.sendEvent(widget, ev)
wheel(hdr.limit, 120); wheel(hdr.limit, 120); QTest.qWait(100)
check(core.load_state()["speaker"]["limiter"]["db"] == 82.0 and lp.slider.value() == 82,
      "scrolling on the Limit button nudges it, and the open panel follows")
check(hdr.limit.text() == "Limit 82 dB ●", "the button shows it")
lp.elastic_btn.click(); QTest.qWait(250)
check(core.load_state()["speaker"]["limiter"]["style"] == "elastic" and "→" in lp.mapping.text(),
      f"Elastic: squeezed above the level, the mapping shown ({lp.mapping.text()})")
lp.ratio.setValue(30); QTest.qWait(250)
check(core.load_state()["speaker"]["limiter"]["ratio"] == 3.0 and lp.ratio_lab.text() == "3:1", "elasticity slider")
lp.hard_btn.click(); QTest.qWait(250)
check(core.load_state()["speaker"]["limiter"]["style"] == "hard", "back to a hard limit")
lp.on.setChecked(False); QTest.qWait(250)
check({k: core.load_state()["speaker"]["limiter"][k] for k in ("enabled", "db")} == {"enabled": False, "db": 82.0}, "off keeps the level")
lp.grab().save(str(d / "limit_panel.png"))
lp.close()
# Don't limit: leaving something out of a device's limit
core.set_limiter(w.c.state, ryzen["id"], True, 85); w.c.commit(); QTest.qWait(50)
w.c.plan.limit_feeds[ryzen["id"]] = [(core.HUB_SPEAKER, "Virtual Speaker"), ("app:mpv", "mpv")]
lr = conduit_limitview.open_limit(w, w.c, ryzen["id"]); QTest.qWait(100)
check(lr.ex_box.isVisible() and sorted(lr.ex_checks) == sorted([core.HUB_SPEAKER, "app:mpv"])
      and not any(cb.isChecked() for cb in lr.ex_checks.values()), "the panel lists what feeds the limit, none left out")
lr.ex_checks["app:mpv"].setChecked(True); QTest.qWait(250)
check(core.load_state()["cells"][[x["id"] for x in core.load_state()["cells"]].index(ryzen["id"])]["limiter"]["exclude"] == ["app:mpv"],
      "ticking one leaves it out (saved)")
w.c.plan.limit_feeds[ryzen["id"]] = [(core.HUB_SPEAKER, "Virtual Speaker")]
w.c.live_changed.emit(); QTest.qWait(50)
check("app:mpv" in lr.ex_checks and lr.ex_checks["app:mpv"].isChecked(),
      "an excluded app that stopped playing is still listed (so you can take it back)")
lr.grab().save(str(d / "limit_panel_exclude.png"))
lr.close()
from PySide6.QtWidgets import QMenu
import conduit_dialogs as dlg
_m = QMenu(); _sub = dlg.add_limiter_menu(_m, w, w.c, ryzen["id"])
_dl = next(a_ for a_ in _sub.actions() if a_.text() == "Don't Limit").menu()
_acts = {a_.text(): a_ for a_ in _dl.actions()}
check(_acts["mpv"].isChecked() and not _acts["Virtual Speaker"].isChecked(), "right-click > Loudness Limit > Don't Limit too")
_acts["Virtual Speaker"].trigger(); QTest.qWait(50)
check(core.limiter_excluded(w.c.state, ryzen["id"], core.HUB_SPEAKER), "...and ticking there works")
core.set_limiter_excluded(w.c.state, ryzen["id"], core.HUB_SPEAKER, False)
core.set_limiter_excluded(w.c.state, ryzen["id"], "app:mpv", False)
core.set_limiter(w.c.state, ryzen["id"], False); w.c.commit(); QTest.qWait(50)

# ---- Headphone Level in Conduit's tray
print("-- tray: headphone level")
import os as _os, time as _time
import conduit_hearing, conduit_hearingview as hv
_rt = Path(tempfile.mkdtemp()); _os.environ["XDG_RUNTIME_DIR"] = str(_rt)
conduit_hearing.config_dir = lambda: core.CONFIG_DIR
_st = {"running": True, "t": _time.time(), "limit": 80, "level": 88.4, "headphones": True, "device": "Analog",
       "devices": [{"name": "alsa_output.a", "description": "Analog", "kind": "auto", "auto": "speakers", "counted": False,
                    "calibration": 100, "level": 88}],
       "days": [{"date": "", "label": "M", "avg": 76, "seconds": 600}], "today": {"avg": 76, "seconds": 600},
       "week": {"avg": 77.4, "seconds": 32900, "dose": 41.3}, "limiter": {"enabled": False, "db": 85}}
(_rt / "conduit-hearing.json").write_text(json.dumps(_st))
core.set_limiter(w.c.state, "speaker", False, 85); w.c.commit()
w.close_to_tray(); QTest.qWait(100)
check("88 dB · Loud" in w._tray.toolTip() and "41% of the weekly limit" in w._tray.toolTip(), "the tooltip has the level and the week")
tm = w._tray.contextMenu(); tm.aboutToShow.emit()
def _find(m, text):
    for a in m.actions():
        if a.text().startswith(text):
            return a
        if a.menu() is not None:
            r = _find(a.menu(), text)
            if r is not None:
                return r
check(_find(tm, "88 dB · Loud") is not None and _find(tm, "Last 7 days: 77 dB") is not None, "the menu shows the level and the week")
_find(tm, "Reduce Loud Audio").trigger(); QTest.qWait(50)
check(core.load_state()["speaker"]["limiter"]["enabled"] is True, "Reduce Loud Audio turns the limiter on")
tm.aboutToShow.emit(); _find(tm, "90 dB").trigger(); QTest.qWait(50)
check(core.load_state()["speaker"]["limiter"]["db"] == 90.0, "the limit's level from the menu")
tm.aboutToShow.emit(); _find(_find(tm, "Devices and Calibration").menu(), "Headphones").trigger()
check(conduit_hearing.load_settings()["devices"]["alsa_output.a"]["kind"] == "headphones", "a device's kind from the menu")
_hp = hv.open_panel(None, w.c); QTest.qWait(100)
check(_hp.number.text() == "88" and _hp.status.text() == "Loud" and _hp.lim_on.isChecked() and _hp.lim.value() == 90,
      "the Headphone Level window shows the same as the widget")
check(_hp._fast.isActive() and _hp._fast.interval() == 2000, "no service serving /level here: asks only every 2 s")
_lv = {"running": True, "live": True, "level": 71.6, "status": "ok", "device": "Analog"}
_orig_rl = hv.read_level
hv.read_level = lambda: _lv
QTest.qWait(2100)
check(_hp._fast.interval() == 16, "the meter itself polls at 60 fps once the service answers")
check(_hp.number.text() == "72" and _hp.status.text() == "OK", "...showing each fast reading as it comes")
_hp.refresh(); check(_hp.number.text() == "72", "the slower full refresh doesn't snap it back to an older level")
hv.read_level = lambda: None
QTest.qWait(60)
check(_hp._fast.interval() == 2000, "no fast feed (older service): stops asking 60 times a second")
hv.read_level = _orig_rl
_hp.lim.setValue(95); QTest.qWait(250)
check(core.load_state()["speaker"]["limiter"]["db"] == 95.0, "...and its Reduce Loud Audio slider works")
_hp.close(); w._restore(); QTest.qWait(50)
check(not w._tray_hearing.timer.isActive(), "it stops reading when the tray icon goes away")

# ---- random theme on startup
print("-- random theme")
import random as _random
import conduit_skins as _skins
import conduit_gui as _gui
_rng = _random.Random(7)
_picks = [_skins.pick_random(["rack", "scope", "swiss:dark"], "rack", _rng) for _ in range(40)]
check(set(_picks) == {"scope", "swiss:dark"}, f"picks only from the mix, never last time's ({sorted(set(_picks))})")
check(_skins.pick_random(["rack"], "rack") == "rack", "a mix of one is just that one")
check(_skins.parse_entry("swiss:dark") == ("swiss", True) and _skins.parse_entry("rack:dark") == ("rack", False)
      and _skins.parse_entry("nope") is None, "light themes have a dark entry; dark ones don't")
lay = w.layout_
lay.set_ui("random_theme", False)
check(_gui.startup_theme(lay) == (lay.ui("theme"), bool(lay.ui("dark_mode"))), "off: opens in your theme")
lay.set_ui("random_theme", True); lay.set_ui("random_pool", ["scope", "metro:dark"]); lay.set_ui("random_last", "scope")
check(_gui.startup_theme(lay) == ("metro", True) and lay.ui("random_last") == "metro:dark",
      "on: a random theme from the mix at startup, remembered so it isn't picked twice in a row")
from qt_ui_kit import themed_menu as _tm
_m = _tm("", w); w._random_theme_items(_m)
_mix = [a.menu() for a in _m.actions() if a.menu()][0]
_acts = {a.data(): a for a in _mix.actions() if a.isCheckable()}
check(_mix.title() == "Themes in the Mix (2 of 14)" and _acts["scope"].isChecked() and not _acts["rack"].isChecked(),
      "the mix's checklist")
_acts["rack"].setChecked(True)
check(lay.ui("random_pool") == ["rack", "scope", "metro:dark"], "ticking adds a theme")
for e in ("rack", "scope", "metro:dark"):
    _acts[e].setChecked(False)
check(lay.ui("random_pool") == ["metro:dark"], "the mix can't be emptied")
_saved = (lay.ui("theme"), lay.ui("dark_mode"))
lay.set_ui("random_pool", ["scope", "arcade"])
w2 = w.shuffle_theme(); QTest.qWait(200)
check(w2 is not None and _skins.current().key in ("scope", "arcade") and (lay.ui("theme"), lay.ui("dark_mode")) == _saved,
      f"Shuffle Now switches to one ({_skins.current().key}) without replacing your chosen theme")
lay.set_ui("random_theme", False)
w = w2

print("\n" + ("ALL PASS" if not FAILS else f"{len(FAILS)} FAILED"))
w.c._auto_timer.stop()
sys.exit(1 if FAILS else 0)
