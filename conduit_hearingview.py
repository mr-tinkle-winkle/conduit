"""
conduit_hearingview.py -- Headphone Level inside Conduit: everything the Plasma widget does, for
Conduit's own tray icon.

  HearingPanel   a window laid out like the widget's popup: the live level (tall pill, big
                 number, OK / Loud), Last 7 Days (average, weekly-limit bar, listening time, a
                 bar a day), Reduce Loud Audio (the Loudness Limit on/off and level, live while
                 you drag) and Devices and Calibration
  TrayHearing    the tray side: a level pill drawn on the tray icon while headphones play, the
                 level in its tooltip, and a "Headphone Level" section in its menu (level and
                 7-day summary, Reduce Loud Audio, the limit's level, each device's kind and
                 calibration, and the panel)

Both read conduit-hearing's status file ($XDG_RUNTIME_DIR/conduit-hearing.json) directly;
device settings go through conduit_hearing's own setters, the limiter through the controller
(state.json), exactly like the widget.
"""
from __future__ import annotations

import json
import time

from PySide6.QtCore import QPoint, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QSlider, QVBoxLayout, QWidget

import qt_ui_kit as kit

import conduit_core as core
import conduit_dialogs as dlg
import conduit_hearing as hearing

OK = QColor("#34C759")
LOUD = QColor("#FFD60A")
IDLE = QColor(127, 140, 141)


# --------------------------------------------------------------------------- state

_feed = {"down_until": 0.0}


def _read_live():
    """The service's live state (127.0.0.1, ~2 ms) -- the file is only written ~twice a second."""
    import urllib.request
    if time.monotonic() < _feed["down_until"]:
        return None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{hearing.HTTP_PORT}/status", timeout=0.2) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        _feed["down_until"] = time.monotonic() + 10.0     # not serving: use the file for a while
        return None


def read_level():
    """Just the meter, measured per audio chunk -- asking for it is what keeps the service
    measuring that fast (for a second after the last ask).  None: not available."""
    import urllib.request
    if time.monotonic() < _feed["down_until"]:
        return None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{hearing.HTTP_PORT}/level", timeout=0.1) as r:
            lv = json.loads(r.read())
    except (OSError, ValueError):
        return None                            # an older service (404) or not running
    return lv if isinstance(lv, dict) and lv.get("live") else None


def read_status() -> dict:
    st = _read_live()
    if st is None:
        try:
            st = json.loads(hearing.status_path().read_text())
        except (OSError, ValueError):
            return {"running": False}
    if not isinstance(st, dict):
        return {"running": False}
    if st.get("running") and st.get("t") and time.time() - float(st["t"]) > 15:
        st["running"] = False                  # the service stopped without cleaning up
    return st


def frac(db, lo=40.0, hi=110.0):
    return 0.0 if db is None else max(0.0, min(1.0, (db - lo) / (hi - lo)))


def playing(st):
    return bool(st.get("running")) and st.get("level") is not None


def is_loud(st):
    return playing(st) and st["level"] > (st.get("limit") or 80)


def level_color(st):
    return IDLE if not playing(st) else (LOUD if is_loud(st) else OK)


def status_text(st):
    if not st.get("running"):
        return "Not running"
    if not playing(st):
        return "Not playing" if st.get("headphones") else "No headphones"
    return "Loud" if is_loud(st) else "OK"


def hm(s):
    s = int(s or 0)
    h, m = s // 3600, round((s % 3600) / 60)
    return f"{h} h {m} m" if h else f"{max(m, 1 if s else 0)} m"


def summary_line(st):
    w = st.get("week") or {}
    if w.get("avg") is None:
        return "Last 7 days: no listening yet"
    return (f"Last 7 days: {w['avg']:.0f} dB average · {w.get('dose', 0):.0f}% of the weekly limit · "
            f"{hm(w.get('seconds'))}")


def _paint_pill(p, rect, value, fill, mark=-1.0, track=QColor(255, 255, 255, 40)):
    r = rect.width() / 2
    path = QPainterPath()
    path.addRoundedRect(rect, r, r)
    p.fillPath(path, track)
    if value > 0:
        h = max(rect.width(), rect.height() * value)
        fr = QRectF(rect.x(), rect.bottom() - h, rect.width(), h)
        fp = QPainterPath()
        fp.addRoundedRect(fr, r, r)
        p.fillPath(fp.intersected(path), fill)
    if mark >= 0:
        y = rect.bottom() - rect.height() * mark
        p.fillRect(QRectF(rect.center().x() - rect.width() * 0.25, y - 1, rect.width() * 0.5, 2),
                   QColor(0, 0, 0, 150))


# --------------------------------------------------------------------------- panel pieces

class LevelPill(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.value, self.fill, self.mark = 0.0, IDLE, -1.0
        self.setFixedSize(62, 180)

    def set(self, value, fill, mark):
        self.value, self.fill, self.mark = value, fill, mark
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        _paint_pill(p, QRectF(self.rect()).adjusted(1, 1, -1, -1), self.value, self.fill, self.mark,
                    QColor(255, 255, 255, 38))


class Bar(QWidget):
    """The weekly-limit bar."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.value, self.fill = 0.0, OK
        self.setFixedHeight(10)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        path = QPainterPath()
        path.addRoundedRect(r, r.height() / 2, r.height() / 2)
        p.fillPath(path, QColor(255, 255, 255, 38))
        if self.value > 0:
            f = QPainterPath()
            f.addRoundedRect(QRectF(0, 0, max(r.height(), r.width() * min(1.0, self.value)), r.height()),
                             r.height() / 2, r.height() / 2)
            p.fillPath(f.intersected(path), self.fill)


class DayBars(QWidget):
    """A bar a day: height = that day's average (55-100 dB), yellow above the Loud threshold."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.days, self.limit = [], 80
        self.setFixedHeight(86)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        n = max(1, len(self.days))
        gap = 8
        cw = (self.width() - gap * (n - 1)) / n
        area = self.height() - 20
        text = QColor(kit.Theme().text())
        for i, d in enumerate(self.days):
            x = i * (cw + gap)
            bw = min(cw, 22)
            bx = x + (cw - bw) / 2
            avg = d.get("avg")
            h = bw * 0.4 if avg is None else max(bw * 0.4, area * frac(avg, 55, 100))
            path = QPainterPath()
            path.addRoundedRect(QRectF(bx, area - h, bw, h), bw / 3, bw / 3)
            p.fillPath(path, QColor(255, 255, 255, 38) if avg is None else (LOUD if avg > self.limit else OK))
            f = p.font()
            f.setBold(i == n - 1)
            p.setFont(f)
            c = QColor(text)
            c.setAlphaF(1.0 if i == n - 1 else 0.6)
            p.setPen(c)
            p.drawText(QRectF(x, area + 2, cw, 18), Qt.AlignHCenter | Qt.AlignTop, d.get("label", ""))


# --------------------------------------------------------------------------- the panel

class HearingPanel(kit.ThemedDialog):
    def __init__(self, controller, parent=None):
        super().__init__("Headphone Level", parent)
        self.c = controller
        self.setModal(False)
        self.st = {"running": False}
        self._dev_key = None
        self._loading = False

        self.device = dlg.dim_label("", wrap=False)
        self.lay.addWidget(self.device)

        # not running
        self.off = dlg.dim_label("conduit-hearing isn't running -- it's the service that measures your "
                                 "headphones. Turn on services.conduit.hearing.enable and rebuild, or run: "
                                 "systemctl --user start conduit-hearing")
        self.lay.addWidget(self.off)

        # the live level
        self.live = QWidget()
        lv = QHBoxLayout(self.live)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(18)
        self.pill = LevelPill()
        lv.addWidget(self.pill)
        col = QVBoxLayout()
        col.setSpacing(4)
        num = QHBoxLayout()
        num.setSpacing(6)
        self.number = QLabel("--")
        self.number.setStyleSheet("QLabel { font-size: 56px; font-weight: 600; }")
        unit = dlg.dim_label("dB", wrap=False)
        unit.setStyleSheet(unit.styleSheet() + " QLabel { font-size: 24px; }")
        num.addWidget(self.number)
        num.addWidget(unit, 0, Qt.AlignBottom)
        num.addStretch(1)
        col.addStretch(1)
        col.addLayout(num)
        srow = QHBoxLayout()
        self.dot = QLabel()
        self.dot.setFixedSize(13, 13)
        self.status = QLabel("")
        self.status.setStyleSheet("QLabel { font-size: 19px; font-weight: 700; }")
        srow.addWidget(self.dot)
        srow.addWidget(self.status)
        srow.addStretch(1)
        col.addLayout(srow)
        self.note = dlg.dim_label("")
        col.addWidget(self.note)
        col.addStretch(1)
        lv.addLayout(col, 1)
        self.lay.addWidget(self.live)

        # last 7 days
        self.week = QWidget()
        wv = QVBoxLayout(self.week)
        wv.setContentsMargins(0, 6, 0, 0)
        wv.setSpacing(5)
        head = QHBoxLayout()
        head.addWidget(dlg.bold_label("Last 7 Days"))
        head.addStretch(1)
        self.avg = dlg.dim_label("", wrap=False)
        head.addWidget(self.avg)
        wv.addLayout(head)
        self.dose = Bar()
        wv.addWidget(self.dose)
        sub = QHBoxLayout()
        self.dose_text = dlg.dim_label("", wrap=False)
        self.listen_text = dlg.dim_label("", wrap=False)
        sub.addWidget(self.dose_text)
        sub.addStretch(1)
        sub.addWidget(self.listen_text)
        wv.addLayout(sub)
        self.days = DayBars()
        wv.addWidget(self.days)
        self.lay.addWidget(self.week)

        # Reduce Loud Audio = the Virtual Speaker's Loudness Limit
        self.reduce = QWidget()
        rv = QVBoxLayout(self.reduce)
        rv.setContentsMargins(0, 6, 0, 0)
        rv.setSpacing(4)
        top = QHBoxLayout()
        tl = QVBoxLayout()
        tl.setSpacing(0)
        tl.addWidget(dlg.bold_label("Reduce Loud Audio"))
        tl.addWidget(dlg.dim_label("Loud sounds are held down so nothing plays above this level"))
        top.addLayout(tl, 1)
        self.lim_on = kit.CustomCheckBox("On")
        self.lim_on.toggled.connect(self._lim_toggled)
        top.addWidget(self.lim_on, 0, Qt.AlignTop)
        rv.addLayout(top)
        srow = QHBoxLayout()
        self.lim = QSlider(Qt.Horizontal)
        self.lim.setRange(int(core.LIMITER_MIN_DB), int(core.LIMITER_MAX_DB))
        self.lim.valueChanged.connect(self._lim_slid)
        self.lim_val = QLabel("")
        self.lim_val.setMinimumWidth(56)
        self.lim_val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        srow.addWidget(self.lim, 1)
        srow.addWidget(self.lim_val)
        rv.addLayout(srow)
        erow = QHBoxLayout()
        self.elastic = kit.CustomCheckBox("Elastic")
        self.elastic.setToolTip("Louder stays louder, just much less so: squeezed above the level instead of cut off")
        self.elastic.toggled.connect(self._elastic_toggled)
        self.ratio = kit.CustomComboBox()
        for r, name in core.LIMITER_RATIOS:
            self.ratio.addItem(f"{name} ({r:g}:1)", r)
        self.ratio.activated.connect(self._ratio_picked)
        self.mapping = dlg.dim_label("", wrap=False)
        erow.addWidget(self.elastic)
        erow.addWidget(self.ratio)
        erow.addWidget(self.mapping, 1)
        rv.addLayout(erow)
        self.lay.addWidget(self.reduce)
        self._lim_commit = QTimer(self)
        self._lim_commit.setSingleShot(True)
        self._lim_commit.setInterval(120)
        self._lim_commit.timeout.connect(self.c.commit)

        # devices and calibration
        self.dev_toggle = kit.CustomButton("Devices and Calibration ▸")
        self.dev_toggle.setCheckable(True)
        self.dev_toggle.toggled.connect(self._dev_toggled)
        self.lay.addWidget(self.dev_toggle)
        self.devs = QWidget()
        dv = QVBoxLayout(self.devs)
        dv.setContentsMargins(0, 0, 0, 0)
        dv.addWidget(dlg.dim_label("Calibration: how loud the device plays a full-scale tone at 100% volume. "
                                   "Most headphones are 95-110 dB; check its \"max SPL\" or sensitivity spec."))
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(8)
        dv.addLayout(self.grid)
        self.devs.setVisible(False)
        self.lay.addWidget(self.devs)

        self._timer = QTimer(self)
        self._timer.setInterval(100)               # everything: ten times a second while it's open
        self._timer.timeout.connect(self.refresh)
        self._fast = QTimer(self)                  # the meter itself: 60 fps while it's open
        self._fast.setTimerType(Qt.PreciseTimer)
        self._fast.setInterval(16)
        self._fast.timeout.connect(self._fast_level)
        self._live = None                          # (monotonic, /level reply) -- the newest meter reading
        self.c.state_changed.connect(self._sync_limiter)
        self.setMinimumWidth(440)
        self.refresh()
        self._sync_limiter()

    def showEvent(self, e):
        super().showEvent(e)
        self._timer.start()
        self._fast.start()
        self.refresh()

    def hideEvent(self, e):
        self._timer.stop()
        self._fast.stop()
        super().hideEvent(e)

    def _fast_level(self):
        if not self.st.get("running"):
            return
        lv = read_level()
        if lv is None:
            self._live = None
            if self._fast.interval() == 16:        # no fast feed (older service): don't keep asking
                self._fast.setInterval(2000)
            return
        self._fast.setInterval(16)
        self._live = (time.monotonic(), lv)
        self._show_level(self.st)

    def _with_live(self, st):
        """The full status with the newest meter reading in place of its (slower) level."""
        if self._live is None or time.monotonic() - self._live[0] > 0.5:
            return st
        lv = self._live[1]
        st = dict(st)
        st["level"], st["status"] = lv.get("level"), lv.get("status") or st.get("status")
        if lv.get("device"):
            st["device"] = lv["device"]
        return st

    def _show_level(self, st):
        st = self._with_live(st)
        col = level_color(st)
        limit = st.get("limit") or 80
        self.pill.set(frac(st.get("level")), col, frac(limit))
        self.number.setText(f"{st['level']:.0f}" if playing(st) else "--")
        if getattr(self, "_dot_col", None) != col.name():  # a stylesheet per frame would be costly
            self._dot_col = col.name()
            self.dot.setStyleSheet(f"QLabel {{ background: {col.name()}; border-radius: 6px; }}")
        self.status.setText(status_text(st))

    # -- the live / weekly part
    def refresh(self, st=None):
        st = read_status() if st is None else st
        self.st = st
        run = bool(st.get("running"))
        self.off.setVisible(not run)
        for w in (self.live, self.week, self.dev_toggle):
            w.setVisible(run)
        self.devs.setVisible(run and self.dev_toggle.isChecked())
        self.device.setText(st.get("device") or "")
        if not run:
            return
        limit = st.get("limit") or 80
        self._show_level(st)
        cur = next((d for d in st.get("devices") or [] if d.get("description") == st.get("device")), None)
        self.note.setText(f"Above {limit:.0f} dB. Listening this loud for a long time can damage your hearing."
                          if is_loud(st) else
                          f"Estimated from the volume and this device's calibration "
                          f"({(cur or {}).get('calibration', 100):g} dB).")
        w = st.get("week") or {}
        self.avg.setText(f"{w['avg']:.0f} dB average" if w.get("avg") is not None else "No listening yet")
        self.dose.value = (w.get("dose") or 0) / 100.0
        self.dose.fill = LOUD if (w.get("dose") or 0) >= 100 else OK
        self.dose.update()
        self.dose_text.setText(f"{w.get('dose', 0):.0f}% of the weekly limit")
        self.listen_text.setText(f"{hm(w.get('seconds'))} listening")
        self.days.days, self.days.limit = st.get("days") or [], limit
        self.days.update()
        self._sync_devices(st.get("devices") or [])

    # -- Reduce Loud Audio
    def _sync_limiter(self, *_):
        if self.lim.isSliderDown() or self._lim_commit.isActive():
            return                             # don't yank the handle while you drag
        lim = core.limiter_settings(self.c.state, "speaker")
        self._loading = True
        self.lim_on.setChecked(lim["enabled"])
        self.lim.setValue(int(round(lim["db"])))
        self.elastic.setChecked(lim["style"] == "elastic")
        i = min(range(len(core.LIMITER_RATIOS)), key=lambda k: abs(core.LIMITER_RATIOS[k][0] - lim["ratio"]))
        self.ratio.setCurrentIndex(i)
        self._loading = False
        self.lim_val.setText(f"{self.lim.value()} dB")
        self._show_mapping()

    def _show_mapping(self):
        on = self.elastic.isChecked()
        self.ratio.setVisible(on)
        self.mapping.setText(core.elastic_examples(self.lim.value(), self.ratio.currentData() or 2.0) if on else "")

    def _elastic_toggled(self, on):
        self._show_mapping()
        if self._loading:
            return
        core.set_limiter(self.c.state, "speaker", enabled=True, style="elastic" if on else "hard")
        self._lim_commit.start()

    def _ratio_picked(self, _i):
        self._show_mapping()
        core.set_limiter(self.c.state, "speaker", ratio=float(self.ratio.currentData()))
        self._lim_commit.start()

    def _lim_toggled(self, on):
        if self._loading:
            return
        core.set_limiter(self.c.state, "speaker", enabled=on)
        self._lim_commit.start()

    def _lim_slid(self, v):
        self.lim_val.setText(f"{v} dB")
        self._show_mapping()
        if self._loading:
            return
        if not self.lim_on.isChecked():            # setting a level means you want it on
            self._loading = True
            self.lim_on.setChecked(True)
            self._loading = False
        core.set_limiter(self.c.state, "speaker", enabled=True, db=float(v))
        self._lim_commit.start()

    # -- devices
    def _dev_toggled(self, on):
        self.dev_toggle.setText("Devices and Calibration ▾" if on else "Devices and Calibration ▸")
        self.devs.setVisible(on)
        self.adjustSize()

    def _sync_devices(self, devices):
        key = json.dumps([{k: v for k, v in d.items() if k != "level"} for d in devices], sort_keys=True)
        if key == self._dev_key:
            return                             # rebuilt only when they change: open combos stay open
        if any(w.hasFocus() for w in self.devs.findChildren(QWidget)):
            return                             # ...and never under your cursor
        self._dev_key = key
        while self.grid.count():
            it = self.grid.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        for row, d in enumerate(devices):
            name = QLabel(d.get("description", d.get("name", "")))
            name.setStyleSheet("QLabel { font-weight: 600; }" if d.get("counted") else "")
            kind = kit.CustomComboBox()
            guess = "headphones" if d.get("auto") == "headphones" else "speakers"
            kind.addItems([f"Auto ({guess})", "Headphones", "Speakers"])
            kind.setCurrentIndex({"headphones": 1, "speakers": 2}.get(d.get("kind"), 0))
            kind.activated.connect(lambda i, n=d["name"]: set_device(n, kind=("auto", "headphones", "speakers")[i]))
            cal = kit.CustomSpinBox()
            cal.setRange(60, 140)
            cal.setSuffix(" dB")
            cal.setValue(int(round(d.get("calibration", 100))))
            cal.setEnabled(bool(d.get("counted")))
            cal.editingFinished.connect(lambda n=d["name"], s=cal: set_device(n, calibration=s.value()))
            self.grid.addWidget(name, row, 0)
            self.grid.addWidget(kind, row, 1)
            self.grid.addWidget(cal, row, 2)
        self.grid.setColumnStretch(0, 1)

    def closeEvent(self, e):
        try:
            self.c.state_changed.disconnect(self._sync_limiter)
        except (RuntimeError, TypeError):
            pass
        if self._lim_commit.isActive():
            self._lim_commit.stop()
            self.c.commit()
        _open.pop(id(self.c), None)
        super().closeEvent(e)


def set_device(name, kind=None, calibration=None):
    """The same settings `conduit-hearing set kind / calibration` writes (the service reloads)."""
    if kind is not None:
        hearing.cmd_set(["kind", name, kind])
    if calibration is not None:
        hearing.cmd_set(["calibration", name, str(float(calibration))])


_open: dict = {}


def open_panel(parent, controller) -> HearingPanel:
    d = _open.get(id(controller))
    if d is None:
        d = _open[id(controller)] = HearingPanel(controller, parent)
    d.show()
    d.raise_()
    d.activateWindow()
    return d


# --------------------------------------------------------------------------- tray

def tray_icon(base: QIcon, st: dict, size: int = 64) -> QIcon:
    """Conduit's icon with a level pill on its right edge while headphones play."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    if playing(st):
        logo = int(size * 0.74)                     # the logo shrinks left to make room
        base.paint(p, 0, (size - logo) // 2, logo, logo)
        w = size * 0.2
        rect = QRectF(size - w - 1, size * 0.08, w, size * 0.84)
        back = QPainterPath()
        back.addRoundedRect(rect.adjusted(-2, -2, 2, 2), w / 2 + 2, w / 2 + 2)
        p.fillPath(back, QColor(0, 0, 0, 170))
        _paint_pill(p, rect, frac(st.get("level")), level_color(st), track=QColor(255, 255, 255, 60))
    else:
        base.paint(p, 0, 0, size, size)
    p.end()
    return QIcon(pm)


class TrayHearing:
    """Keeps a QSystemTrayIcon's icon and tooltip live and fills the Headphone Level part of
    its menu.  Polls once a second, only while the tray icon is shown."""

    def __init__(self, tray, controller, base_icon, window):
        self.tray, self.c, self.base, self.win = tray, controller, base_icon, window
        self.st = {"running": False}
        self._last = None
        self.timer = QTimer(window)
        self.timer.setInterval(400)
        self.timer.timeout.connect(self.tick)

    def start(self):
        self.timer.start()
        self.tick()

    def stop(self):
        self.timer.stop()

    def show_level(self) -> bool:
        return self.c.layout.ui("tray_level") is not False

    def tick(self):
        self.st = read_status()
        st = self.st
        tip = "Conduit"
        if st.get("running"):
            tip += "\nHeadphone Level: " + (f"{st['level']:.0f} dB · {status_text(st)}" if playing(st)
                                            else status_text(st))
            if st.get("device") and playing(st):
                tip += f" ({st['device']})"
            tip += "\n" + summary_line(st)
        self.tray.setToolTip(tip)
        key = (round(st["level"]) if playing(st) and self.show_level() else None, status_text(st))
        if key != self._last:
            self._last = key
            self.tray.setIcon(tray_icon(self.base, st if self.show_level() else {"running": False}))

    def fill_menu(self, menu):
        """The Headphone Level section (called each time the menu opens, so it's current)."""
        st = self.st = read_status()
        head = menu.addAction("Headphone Level")
        head.setEnabled(False)
        f = head.font()
        f.setBold(True)
        head.setFont(f)
        if st.get("running"):
            lvl = f"{st['level']:.0f} dB · {status_text(st)}" if playing(st) else status_text(st)
            if playing(st) and st.get("device"):
                lvl += f" — {st['device']}"
            a = menu.addAction(lvl)
            a.setEnabled(False)
            a = menu.addAction(summary_line(st))
            a.setEnabled(False)
        else:
            a = menu.addAction("conduit-hearing isn't running")
            a.setEnabled(False)

        lim = core.limiter_settings(self.c.state, "speaker")
        red = menu.addAction("Reduce Loud Audio")
        red.setCheckable(True)
        red.setChecked(lim["enabled"])
        red.toggled.connect(lambda on: self._limit(enabled=on))
        sub = menu.addMenu(f"Limit Level: {lim['db']:g} dB")
        for db in core.LIMITER_PRESETS:
            x = sub.addAction(f"{db:g} dB" + ("  (WHO safe level)" if db == 80 else ""))
            x.setCheckable(True)
            x.setChecked(abs(lim["db"] - db) < 1e-6)
            x.triggered.connect(lambda _=False, d=db: self._limit(enabled=True, db=d))
        sub.addSeparator()
        sub.addAction("Adjust…", self._adjust)
        el = menu.addAction("Elastic (louder stays louder)")
        el.setCheckable(True)
        el.setChecked(lim["style"] == "elastic")
        el.setToolTip(core.elastic_examples(lim["db"], lim["ratio"]))
        el.toggled.connect(lambda on: self._limit(enabled=True, style="elastic" if on else "hard"))
        if lim["style"] == "elastic":
            rs = menu.addMenu(f"Elasticity: {lim['ratio']:g}:1")
            for r, name in core.LIMITER_RATIOS:
                x = rs.addAction(f"{name} ({r:g}:1) — {core.elastic_examples(lim['db'], r)}")
                x.setCheckable(True)
                x.setChecked(abs(lim["ratio"] - r) < 1e-6)
                x.triggered.connect(lambda _=False, rr=r: self._limit(ratio=rr))

        if st.get("running") and st.get("devices"):
            dm = menu.addMenu("Devices and Calibration")
            for d in st["devices"]:
                m = dm.addMenu(("● " if d.get("counted") else "") + d.get("description", d["name"]))
                guess = "headphones" if d.get("auto") == "headphones" else "speakers"
                for k, label in (("auto", f"Auto ({guess})"), ("headphones", "Headphones"), ("speakers", "Speakers")):
                    x = m.addAction(label)
                    x.setCheckable(True)
                    x.setChecked(d.get("kind", "auto") == k)
                    x.triggered.connect(lambda _=False, n=d["name"], kk=k: set_device(n, kind=kk))
                m.addSeparator()
                c = m.addAction(f"Calibration: {d.get('calibration', 100):g} dB…")
                c.setEnabled(bool(d.get("counted")))
                c.triggered.connect(lambda _=False, dd=d: QTimer.singleShot(0, lambda: self._calibrate(dd)))
        show = menu.addAction("Show Level on Tray Icon")
        show.setCheckable(True)
        show.setChecked(self.show_level())
        show.toggled.connect(self._toggle_icon_level)
        menu.addAction("Headphone Level…", lambda: open_panel(None, self.c))

    def _limit(self, **kw):
        core.set_limiter(self.c.state, "speaker", **kw)
        self.c.commit()

    def _adjust(self):
        import conduit_limitview
        conduit_limitview.open_limit(None, self.c, "speaker")

    def _calibrate(self, d):
        txt = kit.ask_text(None, "Calibration", f"{d.get('description', d['name'])}: dB SPL of a full-scale "
                           "tone at 100% volume (60-140)", f"{d.get('calibration', 100):g}", "Set")
        if not txt:
            return
        try:
            set_device(d["name"], calibration=float(txt.replace("dB", "").strip()))
        except ValueError:
            pass

    def _toggle_icon_level(self, on):
        self.c.layout.set_ui("tray_level", bool(on))
        self._last = None
        self.tick()
