"""
conduit_nstune.py -- "Tune Noise Suppression…": set DeepFilterNet's / DPDFNet's strength while hearing it.

  Strength    a slider (1-100 dB: how far it may pull noise down) and preset buttons; every
              change goes to the daemon, which pushes it into the running filter live
              (DeepFilterNet: pw-cli set-param, DPDFNet: its helper's stdin) -- no restart, so
              you hear it change as you drag
  Listen      plays this device's denoised output on your speakers (Listen to this Device)
  Original    A/B: hear the same device *before* noise suppression instead
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSlider

import qt_ui_kit as kit

import conduit_core as core
import conduit_dialogs as dlg
import conduit_listen as listen


def raw_cell(state, box):
    """The hub just before the box's noise suppressor (what it hears)."""
    cells = core.hub_cells_for_box(state, box)
    ns = core.ns_cell_id(box)
    if ns in cells:
        i = cells.index(ns)
        return cells[i - 1] if i > 0 else cells[0]
    return cells[-1] if cells else None


class NsTuneDialog(kit.ThemedDialog):
    def __init__(self, controller, box, parent=None):
        super().__init__(f"Noise Suppression — {core.box_label(controller.state, box)}", parent)
        self.c, self.box = controller, box
        self.setModal(False)
        self.listener = listen.manager(controller)
        self._loading = False
        self._we_listen = set()         # what this window turned Listen on for (turned off on close)

        self.method = dlg.dim_label("")
        self.lay.addWidget(self.method)

        row = QHBoxLayout()
        row.addWidget(dlg.bold_label("Strength"))
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(int(core.DEEPFILTER_STRENGTH_MIN), int(core.DEEPFILTER_STRENGTH_MAX))
        self.slider.setMinimumWidth(280)
        self.slider.valueChanged.connect(self._slid)
        row.addWidget(self.slider, 1)
        self.value = QLabel("")
        self.value.setMinimumWidth(150)
        row.addWidget(self.value)
        self.lay.addLayout(row)

        presets = QHBoxLayout()
        presets.setSpacing(6)
        for v, name in core.DEEPFILTER_STRENGTHS:
            b = kit.CustomButton(name)
            b.setToolTip(f"Up to {v:g} dB less noise")
            b.clicked.connect(lambda _=False, x=v: self.slider.setValue(int(x)))
            presets.addWidget(b)
        presets.addStretch(1)
        self.lay.addLayout(presets)

        lis = QHBoxLayout()
        self.listen_cb = kit.CustomCheckBox("Listen")
        self.listen_cb.setToolTip("Hear this device (denoised) on your speakers while you tune it")
        self.listen_cb.toggled.connect(self._listen_changed)
        self.orig_cb = kit.CustomCheckBox("Original (no noise suppression)")
        self.orig_cb.setToolTip("A/B: hear the same device before noise suppression")
        self.orig_cb.toggled.connect(self._listen_changed)
        lis.addWidget(self.listen_cb)
        lis.addSpacing(12)
        lis.addWidget(self.orig_cb)
        lis.addStretch(1)
        self.lay.addLayout(lis)
        self.lay.addWidget(dlg.dim_label("Lower strengths keep some room tone and sound more natural; "
                                         "Maximum removes as much as it can. Changes apply live."))

        self._commit = QTimer(self)
        self._commit.setSingleShot(True)
        self._commit.setInterval(90)        # dragging: a few pushes a second, not one per pixel
        self._commit.timeout.connect(self.c.commit)
        self.c.state_changed.connect(self._load)
        self.resize(580, 240)
        self._load()

    # -- model
    def _load(self, *_):
        st = self.c.state
        if core.hub_config(st, self.box) == {} and self.box != "mic":
            self.close()
            return
        method = core.ns_method(st, self.box)
        self._loading = True
        self.slider.setValue(int(round(core.ns_strength(st, self.box))))
        self._loading = False
        self._show_value()
        deep = method in core.STRENGTH_METHODS
        self.slider.setEnabled(deep)
        if deep:
            model = core.ns_model(st, self.box, method)
            self.method.setText(f"{core.NOISE_SUPPRESSION_NAMES[method]} — "
                                f"{core.ns_model_name(method, model)} model")
        else:
            self.method.setText(f"Strength is a DeepFilterNet / DPDFNet setting -- this device uses "
                                f"{core.NOISE_SUPPRESSION_NAMES.get(method, 'no noise suppression')}.")
        self._sync_listen()

    def _show_value(self):
        self.value.setText(dlg.strength_label(float(self.slider.value())))

    def _slid(self, v):
        self._show_value()
        if self._loading:
            return
        hub = core.hub_config(self.c.state, self.box)
        if hub is not None:
            hub["ns_strength"] = float(v)
            self._commit.start()

    # -- listening (A/B)
    def _cells(self):
        return core.ns_cell_id(self.box), raw_cell(self.c.state, self.box)

    def _sync_listen(self):
        ns, raw = self._cells()
        self._loading = True
        on_ns, on_raw = self.listener.is_on(ns), raw is not None and self.listener.is_on(raw)
        self.listen_cb.setChecked(on_ns or on_raw)
        self.orig_cb.setChecked(on_raw and not on_ns)
        self._loading = False

    def _listen_changed(self, *_):
        if self._loading:
            return
        ns, raw = self._cells()
        on, orig = self.listen_cb.isChecked(), self.orig_cb.isChecked()
        want_ns, want_raw = on and not orig, on and orig and raw is not None
        self.listener.toggle(ns, want_ns)
        if raw is not None:
            self.listener.toggle(raw, want_raw)
        self._we_listen = {k for k, w in ((ns, want_ns), (raw, want_raw)) if w and k}

    def closeEvent(self, e):
        for k in self._we_listen:          # don't leave a monitor running behind a closed window
            self.listener.toggle(k, False)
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


def open_tuner(parent, controller, box) -> NsTuneDialog:
    d = _open.get((id(controller), box))
    if d is None:
        d = _open[(id(controller), box)] = NsTuneDialog(controller, box, parent)
    d.show()
    d.raise_()
    d.activateWindow()
    return d
