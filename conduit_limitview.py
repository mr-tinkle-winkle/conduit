"""
conduit_limitview.py -- the Loudness Limit panel: set the level by dragging, not by menus.

  On/off      "Limit loud sounds"
  Level       a slider (60-110 dB) with the number big beside it, - / + for 1 dB steps, and
              presets; every change applies while you drag (the daemon pushes it into the
              running limiter live, no restart), so you can set it by ear
  Works for anything with a limit: a box, an app or a device.  What you hear is set in
  estimated dB SPL (60-110); the mic side in dBFS peak level (-40-0), since it's what others hear.
  Opened from the Limit button in a box's header or a List row (scroll on it nudges 1 dB) and
  from right-click > Loudness Limit > Adjust….
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSlider

import qt_ui_kit as kit

import conduit_core as core
import conduit_dialogs as dlg


def target_label(state, target):
    return core.box_label(state, target) if target in core.all_boxes(state) else core.cell_label(state, target)


class LimitPanel(kit.ThemedDialog):
    def __init__(self, controller, box, parent=None):
        super().__init__(f"Loudness Limit — {target_label(controller.state, box)}", parent)
        self.c, self.box = controller, box          # `box`: any target (a box or a cell id)
        self.setModal(False)
        self._loading = False
        self.peak = core.limiter_mode(controller.state, box) == "peak"

        self.on = kit.CustomCheckBox("Limit loud sounds")
        self.on.setToolTip("Hold loud sounds down so nothing plays above this level")
        self.on.toggled.connect(self._toggled)
        self.lay.addWidget(self.on)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.minus = kit.CustomButton("−")
        self.minus.setToolTip("1 dB quieter")
        self.minus.clicked.connect(lambda: self._nudge(-1))
        self.slider = QSlider(Qt.Horizontal)
        lo, hi = ((core.LIMITER_PEAK_MIN, core.LIMITER_PEAK_MAX) if self.peak else
                  (core.LIMITER_MIN_DB, core.LIMITER_MAX_DB))
        self.slider.setRange(int(lo), int(hi))
        self.slider.setSingleStep(1)
        self.slider.setPageStep(5)
        self.slider.setMinimumWidth(240)
        self.slider.setTickPosition(QSlider.TicksBelow)
        self.slider.setTickInterval(5)
        self.slider.valueChanged.connect(self._slid)
        self.plus = kit.CustomButton("+")
        self.plus.setToolTip("1 dB louder")
        self.plus.clicked.connect(lambda: self._nudge(1))
        self.value = QLabel("")
        self.value.setMinimumWidth(78)
        self.value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.value.setStyleSheet("QLabel { font-size: 22px; font-weight: 600; }")
        row.addWidget(self.minus)
        row.addWidget(self.slider, 1)
        row.addWidget(self.plus)
        row.addWidget(self.value)
        self.lay.addLayout(row)

        presets = QHBoxLayout()
        presets.setSpacing(6)
        for db in (core.LIMITER_PEAK_PRESETS if self.peak else core.LIMITER_PRESETS):
            b = kit.CustomButton(f"{db:g}")
            b.setToolTip(f"{db:g} dBFS peak" if self.peak else
                         f"{db:g} dB" + (" -- the WHO safe level for long listening" if db == 80 and not self.peak else ""))
            b.clicked.connect(lambda _=False, d=db: self._set(d))
            presets.addWidget(b)
        presets.addStretch(1)
        self.lay.addLayout(presets)

        self.note = dlg.dim_label("")
        self.lay.addWidget(self.note)

        self._commit = QTimer(self)
        self._commit.setSingleShot(True)
        self._commit.setInterval(120)          # while dragging: a few pushes a second
        self._commit.timeout.connect(self.c.commit)
        self.c.state_changed.connect(self._load)
        self._load()
        self.setMinimumWidth(460)
        self.resize(460, self.layout().heightForWidth(460) if self.layout().hasHeightForWidth()
                    else self.sizeHint().height())

    # -- model
    def _load(self, *_):
        if not core.limiter_supported(self.box, self.c.state):
            self.close()
            return
        if self.slider.isSliderDown() or self._commit.isActive():
            return                                 # don't yank the handle while you drag
        lim = core.limiter_settings(self.c.state, self.box)
        self._loading = True
        self.on.setChecked(lim["enabled"])
        self.slider.setValue(int(round(core.limiter_level(self.c.state, self.box))))
        self._loading = False
        self._show()

    def _show(self):
        v = self.slider.value()
        self.value.setText(f"{v} dBFS" if self.peak else f"{v} dB")
        on = self.on.isChecked()
        self.value.setEnabled(on)
        if self.peak:
            self.note.setText(("Peaks are held at this level" if on else "Off -- drag the level to turn it on")
                              + ": a digital peak level, so shouting or a loud bang can't blow out "
                                "the people you're talking to.")
        else:
            self.note.setText(
                ("Nothing plays above this level" if on else "Off -- drag the level to turn it on")
                + (" (above 80 dB is loud for long listening)." if v > 80 else ".")
                + " Estimated from each output's volume and calibration.")

    def _apply(self, **kw):
        core.set_limiter(self.c.state, self.box, **kw)
        self._show()
        self._commit.start()

    def _toggled(self, on):
        if not self._loading:
            self._apply(enabled=on)

    def _slid(self, v):
        if self._loading:
            self._show()
            return
        if not self.on.isChecked():                # setting a level means you want it on
            self._loading = True
            self.on.setChecked(True)
            self._loading = False
        self._apply(enabled=True, level=float(v))

    def _set(self, db):
        self.slider.setValue(int(db))              # -> _slid
        if not self.on.isChecked():
            self._apply(enabled=True, level=float(db))

    def _nudge(self, d):
        self._set(max(self.slider.minimum(), min(self.slider.maximum(), self.slider.value() + d)))

    def closeEvent(self, e):
        try:
            self.c.state_changed.disconnect(self._load)
        except (RuntimeError, TypeError):
            pass
        if self._commit.isActive():
            self._commit.stop()
            self.c.commit()
        _open.pop((id(self.c), self.box), None)
        super().closeEvent(e)


_open: dict = {}


def open_limit(parent, controller, box, anchor=None) -> LimitPanel:
    """Show (or raise) the panel for a box; `anchor` (a widget) puts it just below that."""
    d = _open.get((id(controller), box))
    if d is None:
        d = _open[(id(controller), box)] = LimitPanel(controller, box, parent)
        if anchor is not None:
            p = anchor.mapToGlobal(QPoint(0, anchor.height() + 4))
            d.move(p.x() - d.width() // 2 + anchor.width() // 2, p.y())
    d.show()
    d.raise_()
    d.activateWindow()
    return d


def nudge(controller, box, delta) -> bool:
    """Scroll on the Limit button: 1 dB per notch while it's on.  True if it changed."""
    st = controller.state
    if not core.limiter_settings(st, box)["enabled"]:
        return False
    peak = core.limiter_mode(st, box) == "peak"
    lo, hi = (core.LIMITER_PEAK_MIN, core.LIMITER_PEAK_MAX) if peak else (core.LIMITER_MIN_DB, core.LIMITER_MAX_DB)
    cur = core.limiter_level(st, box)
    new = max(lo, min(hi, cur + delta))
    if new == cur:
        return False
    core.set_limiter(st, box, level=new)
    controller.commit()
    return True
