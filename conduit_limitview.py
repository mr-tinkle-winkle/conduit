"""
conduit_limitview.py -- the Loudness Limit panel: set the level by dragging, not by menus.

  On/off      "Limit loud sounds"
  Level       a slider (60-110 dB) with the number big beside it, - / + for 1 dB steps, and
              presets; every change applies while you drag (the daemon pushes it into the
              running limiter live, no restart), so you can set it by ear
  Opened from the Limit button in a box's header (scroll on that button nudges it 1 dB) and
  from right-click > Loudness Limit > Adjust….
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSlider

import qt_ui_kit as kit

import conduit_core as core
import conduit_dialogs as dlg


class LimitPanel(kit.ThemedDialog):
    def __init__(self, controller, box, parent=None):
        super().__init__(f"Loudness Limit — {core.box_label(controller.state, box)}", parent)
        self.c, self.box = controller, box
        self.setModal(False)
        self._loading = False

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
        self.slider.setRange(int(core.LIMITER_MIN_DB), int(core.LIMITER_MAX_DB))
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
        for db in core.LIMITER_PRESETS:
            b = kit.CustomButton(f"{db:g}")
            b.setToolTip(f"{db:g} dB" + (" -- the WHO safe level for long listening" if db == 80 else ""))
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
        if not core.hub_config(self.c.state, self.box):
            self.close()
            return
        lim = core.limiter_settings(self.c.state, self.box)
        self._loading = True
        self.on.setChecked(lim["enabled"])
        self.slider.setValue(int(round(lim["db"])))
        self._loading = False
        self._show()

    def _show(self):
        v = self.slider.value()
        self.value.setText(f"{v} dB")
        on = self.on.isChecked()
        self.value.setEnabled(on)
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
        self._apply(enabled=True, db=float(v))

    def _set(self, db):
        self.slider.setValue(int(db))              # -> _slid
        if not self.on.isChecked():
            self._apply(enabled=True, db=float(db))

    def _nudge(self, d):
        self._set(max(core.LIMITER_MIN_DB, min(core.LIMITER_MAX_DB, self.slider.value() + d)))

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
    lim = core.limiter_settings(controller.state, box)
    if not lim["enabled"]:
        return False
    new = max(core.LIMITER_MIN_DB, min(core.LIMITER_MAX_DB, lim["db"] + delta))
    if new == lim["db"]:
        return False
    core.set_limiter(controller.state, box, db=new)
    controller.commit()
    return True
