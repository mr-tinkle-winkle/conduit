"""
conduit_header.py -- a box's header row, shared by the graph and list editors:
name (editable for Custom Conduits), As Speaker / As Microphone, the
noise-suppression button (only while the box acts as a microphone), master
Vol / Mute, and -- in the graph editor -- fullscreen.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, Qt, QPoint, QRect, QSize, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLayout, QSizePolicy, QVBoxLayout, QWidget

import qt_ui_kit as kit

import conduit_core as core
import conduit_dialogs as dlg
import conduit_skins as skins


class FlowLayout(QLayout):
    """Lays its widgets out in a row and wraps them onto more rows when there isn't room, so a
    header asks for the width of its widest control, not of all of them side by side (that sum
    used to set the whole window's minimum width).  `align_right`: each row hugs the right edge,
    like the old stretch-then-controls row did."""

    def __init__(self, parent=None, spacing=8, align_right=False):
        super().__init__(parent)
        self.setContentsMargins(0, 0, 0, 0)
        self._items = []
        self._spacing = spacing
        self.align_right = align_right

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, apply=True)

    def sizeHint(self):
        """Everything on one line."""
        visible = [i for i in self._items if not i.isEmpty()]
        if not visible:
            return QSize(0, 0)
        w = sum(i.sizeHint().width() for i in visible) + self._spacing * (len(visible) - 1)
        return QSize(w, max(i.sizeHint().height() for i in visible))

    def minimumSize(self):
        """The widest single control."""
        size = QSize()
        for i in self._items:
            if not i.isEmpty():
                size = size.expandedTo(i.minimumSize())
        return size

    def _do_layout(self, rect, apply):
        lines, line, line_w = [], [], 0
        for item in self._items:
            if item.isEmpty():
                continue
            w = item.sizeHint().width()
            if line and line_w + self._spacing + w > rect.width():
                lines.append((line, line_w))
                line, line_w = [], 0
            line_w += (self._spacing if line else 0) + w
            line.append(item)
        if line:
            lines.append((line, line_w))
        y = rect.y()
        for items, lw in lines:
            h = max(i.sizeHint().height() for i in items)
            x = rect.x() + (max(0, rect.width() - lw) if self.align_right else 0)
            for i in items:
                sh = i.sizeHint()
                if apply:
                    i.setGeometry(QRect(QPoint(x, y + (h - sh.height()) // 2), sh))
                x += sh.width() + self._spacing
            y += h + self._spacing
        return y - rect.y() - (self._spacing if lines else 0)


class FlowBox(QWidget):
    """Holds a FlowLayout.  Not every layout above asks for height-for-width (the list editor's
    panels don't), so on each resize it claims the height its wrapped rows need outright."""

    def resizeEvent(self, e):
        super().resizeEvent(e)
        lay = self.layout()
        if lay is not None:
            h = lay.heightForWidth(self.width())
            if h != self.minimumHeight():
                self.setMinimumHeight(h)


def flow_box(align_right=False, spacing=8):
    """A widget holding a FlowLayout, sized height-for-width so wrapping grows it downward."""
    box = FlowBox()
    flow = FlowLayout(box, spacing=spacing, align_right=align_right)
    sp = QSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
    sp.setHeightForWidth(True)
    box.setSizePolicy(sp)
    return box, flow


class BoxHeader(QWidget):
    fullscreen_clicked = Signal()

    def __init__(self, controller, box: str, fullscreen: bool = False, parent=None):
        super().__init__(parent)
        self.c, self.box = controller, box
        self.is_custom = box.startswith("custom.")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 4, 6, 4)
        outer.setSpacing(4)
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        outer.addLayout(row1)
        # Custom Conduits carry more controls: name on its own row, the rest below.  The controls
        # wrap onto more lines when the window is narrow (FlowLayout) instead of setting its
        # minimum width.
        controls, h = flow_box(align_right=not self.is_custom)

        sk = skins.current()
        index = core.all_boxes(controller.state).index(box) if box in core.all_boxes(controller.state) else 0
        self._index = index
        if self.is_custom:
            prefix = sk.box_title("\x00", index).split("\x00")[0].strip()
            if prefix:
                pl = QLabel(prefix)
                if sk.title_font is not None:
                    pl.setFont(sk.title_font)
                else:
                    pl.setStyleSheet("QLabel { font-weight: bold; font-size: 14px; }")
                row1.addWidget(pl)
            self.name = kit.CustomLineEdit("")
            self.name.setToolTip("Click to rename")
            self.name.setMinimumWidth(110)
            self.name.setMaximumWidth(360)
            self.name.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            self.name.editingFinished.connect(self._rename)
            row1.addWidget(self.name, 1)
            row1.addStretch(0)
            self.as_speaker = kit.CustomCheckBox("As Speaker")
            self.as_speaker.setToolTip("Selectable as a playback device. Largely automatic for any patch "
                                       "point -- there's no reliable way to hide it from speaker pickers.")
            self.as_mic = kit.CustomCheckBox("As Microphone")
            self.as_mic.setToolTip("A second linked device makes this conduit's mix selectable as a "
                                   "recording device (\"Stereo Mix\")")
            self.as_speaker.toggled.connect(lambda on: self._set_conduit("as_speaker", on))
            self.as_mic.toggled.connect(lambda on: self._set_conduit("as_microphone", on))
            h.addWidget(self.as_speaker)
            h.addWidget(self.as_mic)
        else:
            self.name = QLabel(sk.box_title(core.box_label(controller.state, box), index))
            if sk.title_font is not None:
                self.name.setFont(sk.title_font)
            else:
                self.name.setStyleSheet("QLabel { font-weight: bold; font-size: 14px; }")
            row1.addWidget(self.name, 0, Qt.AlignTop)
            row1.addWidget(controls, 1)

        self.state_label = dlg.dim_label("", wrap=False)
        (row1 if self.is_custom else h).addWidget(self.state_label)

        self.ns = kit.CustomButton(dlg.noise_suppression_button_text("none"))
        self.ns.clicked.connect(self._ns_menu)
        self.ns.setVisible(box != "speaker")
        h.addWidget(self.ns)

        self.eq = kit.CustomButton("EQ")
        self.eq.setToolTip("Equaliser for this device: a response graph with draggable bands and a live spectrum")
        self.eq.clicked.connect(self._open_eq)
        h.addWidget(self.eq)

        # the Loudness Limit (output devices: not the mic), in both the graph and the list editor
        self.limit = kit.CustomButton("Limit")
        self.limit.setToolTip("Loudness Limit: hold loud sounds down so nothing goes above a level you pick\n"
                              "(what you hear: estimated dB from each output's volume and calibration;\n"
                              "the mic: a peak level). Click to set it; scroll here to nudge it 1 dB.")
        self.limit.clicked.connect(self._limit_panel)
        self.limit.installEventFilter(self)
        self.limit.setVisible(core.limiter_supported(box))
        h.addWidget(self.limit)

        self.sb = kit.CustomCheckBox("Soundboard")
        self.sb.setToolTip("Mix the soundboard's sounds into this device (Soundboard button / "
                           "conduit --soundboard=… --sound=…)")
        self.sb.toggled.connect(lambda on: self._set_conduit("soundboard", on))
        h.addWidget(self.sb)

        volbox = QWidget()                     # "Vol" + its field wrap together
        vl = QHBoxLayout(volbox)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(6)
        vl.addWidget(QLabel("Vol"))
        self.vol = kit.CustomLineEdit("1.0")
        self.vol.setFixedWidth(56)
        self.vol.setToolTip("Master volume multiplier -- 1.0 leaves it alone, no upper limit "
                            "(also: conduit --micVolume / --speakerVolume)")
        self.vol.editingFinished.connect(self._set_volume)
        vl.addWidget(self.vol)
        h.addWidget(volbox)
        self.mute = kit.CustomCheckBox("Mute")
        self.mute.setToolTip("Also: conduit --togglemute=<speaker|mic|conduit name>")
        self.mute.toggled.connect(self._set_mute)
        h.addWidget(self.mute)

        if self.is_custom:
            outer.addWidget(controls)
        if self.is_custom:
            rm = kit.CustomButton("✕")
            rm.setToolTip("Remove this Custom Conduit")
            rm.clicked.connect(self._remove)
            row1.addWidget(rm, 0, Qt.AlignTop)
        if fullscreen:
            self.fs = kit.CustomButton("⛶")
            self.fs.setToolTip("Fullscreen this box (Esc restores)")
            self.fs.clicked.connect(self.fullscreen_clicked.emit)
            row1.addWidget(self.fs, 0, Qt.AlignTop)
        self.sync()

    # ---- model access
    def _hub(self) -> dict:
        if self.box in ("speaker", "mic"):
            return self.c.state[self.box]
        return core.conduit_by_box(self.c.state, self.box) or {}

    def sync(self):
        hub = self._hub()
        if not hub:
            return
        for w in (self.vol, self.mute, self.ns, self.sb) + ((self.as_speaker, self.as_mic) if self.is_custom else ()):
            w.blockSignals(True)
        self.sb.setChecked(bool(hub.get("soundboard")))
        if self.is_custom:
            if not self.name.hasFocus():
                self.name.setText(hub.get("name", ""))
            self.as_speaker.setChecked(hub.get("as_speaker", True))
            self.as_mic.setChecked(hub.get("as_microphone", False))
        if not self.vol.hasFocus():
            self.vol.setText(f"{hub.get('volume', 1.0):g}")
        self.mute.setChecked(hub.get("muted", False))
        is_mic = core.box_is_microphone(self.c.state, self.box)
        self.ns.setEnabled(is_mic)
        self.ns.setToolTip("Noise suppression for this microphone" if is_mic
                           else "Only while this box acts as a microphone (As Microphone)")
        self.ns.setText(dlg.noise_suppression_button_text(core.ns_method(self.c.state, self.box)))
        self.eq.setText("EQ ●" if core.eq_enabled(self.c.state, self.box) else "EQ")
        lim = core.limiter_settings(self.c.state, self.box)
        self.limit.setText(f"Limit {core.limiter_label(self.c.state, self.box)} ●" if lim["enabled"] else "Limit")
        self.state_label.setText("" if core.box_enabled(self.c.state, self.box) else "disabled")
        for w in (self.vol, self.mute, self.ns, self.sb) + ((self.as_speaker, self.as_mic) if self.is_custom else ()):
            w.blockSignals(False)

    def _limit_panel(self):
        import conduit_limitview
        conduit_limitview.open_limit(self.window(), self.c, self.box, anchor=self.limit)

    def eventFilter(self, obj, e):
        if obj is self.limit and e.type() == QEvent.Wheel:
            import conduit_limitview
            d = e.angleDelta().y()
            if d:
                conduit_limitview.nudge(self.c, self.box, 1 if d > 0 else -1)
            return True
        return super().eventFilter(obj, e)

    def _open_eq(self):
        import conduit_eqview
        conduit_eqview.open_eq(self.window(), self.c, self.box)

    def _rename(self):
        hub = self._hub()
        name = self.name.text().strip() or f"Custom Conduit {hub.get('id')}"
        if hub and hub.get("name") != name:
            hub["name"] = name
            self.c.commit()

    def _set_conduit(self, key, on):
        hub = self._hub()
        if hub and hub.get(key) != on:
            hub[key] = on
            self.c.commit()

    def _set_volume(self):
        try:
            v = float(self.vol.text().replace("x", ""))
        except ValueError:
            self.sync()
            return
        hub = self._hub()
        if hub and hub.get("volume") != v:
            hub["volume"] = v
            self.c.commit()

    def _set_mute(self, on):
        hub = self._hub()
        if hub and hub.get("muted") != on:
            hub["muted"] = on
            self.c.commit()

    def _ns_menu(self):
        def pick(method):
            def apply():
                core.set_noise_suppression(self.c.state, "mic" if self.box == "mic" else self.box, method)
                self.c.commit()
            QTimer.singleShot(0, apply)      # never rebuild while the menu's exec() is running
        def tune():
            import conduit_nstune
            conduit_nstune.open_tuner(self.window(), self.c, self.box)
        menu = dlg.noise_suppression_menu(self, core.ns_method(self.c.state, self.box), pick, on_tune=tune,
                                          **dlg.ns_settings(self.c, self.box))
        menu.exec(self.ns.mapToGlobal(QPoint(0, self.ns.height())))

    def _remove(self):
        hub = self._hub()
        if not hub:
            return
        if kit.ask_confirm(self.window(), "Remove Custom Conduit",
                           f"Remove “{hub.get('name')}” and every cell and link in it?", "Remove", danger=True):
            core.remove_conduit(self.c.state, hub["id"])
            self.c.commit()
