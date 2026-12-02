"""
conduit_soundboard_view.py -- the Soundboard window: a grid of sound pads, which devices they
play into, and the library's import / export.

  Play into   one checkbox per device (Virtual Mic, Virtual Speaker, each Custom Conduit) --
              the same "Soundboard" option as the device's menu / List header; a pad plays into
              every ticked device -- and a volume per device (e.g. 5.00 into the mic, 0.50 into
              the speaker you monitor on)
  Pads        click: play · right-click: play into one device, rename, volume, copy the
              command line (for a hotkey), remove · drop audio files on the window to add them
  Add / Import Pack / Export Pack / Stop all / master volume
"""
from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QGridLayout, QHBoxLayout, QLabel, QScrollArea, QSizePolicy,
                               QWidget)

import qt_ui_kit as kit

import conduit_core as core
import conduit_dialogs as dlg
import conduit_soundboard as sbm

AUDIO_FILTER = "Audio (*.wav *.flac *.ogg *.oga *.opus *.mp3 *.m4a *.aac *.aiff *.aif *.webm *.wv);;All files (*)"
PACK_FILTER = "Soundboard pack (*.zip)"
PAD_W, PAD_H = 156, 58


class SoundboardDialog(kit.ThemedDialog):
    def __init__(self, controller, parent=None):
        super().__init__("Soundboard", parent)
        self.c = controller
        self.setModal(False)
        self.setAcceptDrops(True)
        self.playing: dict = {}          # sound id -> [(Popen, started)]
        self._loading = False

        # -- devices
        dev = QHBoxLayout()
        dev.setSpacing(10)
        dev.addWidget(dlg.bold_label("Play into"))
        self.dev_row = QHBoxLayout()
        self.dev_row.setSpacing(10)
        dev.addLayout(self.dev_row)
        dev.addStretch(1)
        self.lay.addLayout(dev)
        self.dev_boxes: dict = {}
        self.dev_vols: dict = {}

        # -- tools
        tools = QHBoxLayout()
        tools.setSpacing(8)
        add = kit.CustomButton("Add Sounds…")
        add.setToolTip("Add audio files to the library (they're copied into ~/.config/conduit/sounds)")
        add.clicked.connect(self._add_files)
        imp = kit.CustomButton("Import Pack…")
        imp.setToolTip("Import a soundboard pack (.zip exported by Conduit, or any zip of audio files)")
        imp.clicked.connect(self._import)
        exp = kit.CustomButton("Export Pack…")
        exp.setToolTip("Save the whole library as a .zip soundboard pack")
        exp.clicked.connect(self._export)
        self.stop = kit.CustomButton("■ Stop All")
        self.stop.setToolTip("Stop every sound that is playing (also: conduit --stop-sounds)")
        self.stop.clicked.connect(self._stop_all)
        for b in (add, imp, exp, self.stop):
            tools.addWidget(b)
        tools.addStretch(1)
        self.search = kit.CustomLineEdit("")
        self.search.setPlaceholderText("Filter…")
        self.search.setFixedWidth(150)
        self.search.textChanged.connect(lambda *_: self._build_pads())
        tools.addWidget(self.search)
        tools.addWidget(QLabel("Volume"))
        self.volume = kit.CustomDoubleSpinBox()
        self.volume.setRange(0, 400)
        self.volume.setSingleStep(5)
        self.volume.setDecimals(0)
        self.volume.setSuffix(" %")
        self.volume.setFixedWidth(86)
        self.volume.valueChanged.connect(self._set_volume)
        tools.addWidget(self.volume)
        self.lay.addLayout(tools)

        # -- pads
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.NoFrame)
        self.pads_host = QWidget()
        self.pads_host.setObjectName("sbPads")
        self.scroll.viewport().setObjectName("sbView")
        self.scroll.setStyleSheet("QScrollArea, #sbView, #sbPads { background: transparent; }")
        self.grid = QGridLayout(self.pads_host)
        self.grid.setSpacing(8)
        self.grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.scroll.setWidget(self.pads_host)
        self.scroll.setMinimumHeight(260)
        self.lay.addWidget(self.scroll, 1)
        self.pads: dict = {}

        self.status = dlg.dim_label("")
        self.lay.addWidget(self.status)
        self.hint = dlg.dim_label("Command line / hotkeys: conduit --soundboard=mic --sound=\"NAME\"  ·  "
                                  "conduit --stop-sounds  ·  drop audio files here to add them")
        self.lay.addWidget(self.hint)

        self._tick = QTimer(self)
        self._tick.setInterval(250)
        self._tick.timeout.connect(self._poll)
        self.c.state_changed.connect(self._external)
        self.c.live_changed.connect(self._sync_devices)
        self.resize(760, 520)
        self._external()

    # ------------------------------------------------------------ model
    def lib(self) -> dict:
        return sbm.library(self.c.state)

    def _external(self, *_):
        self._loading = True
        self.volume.setValue(round(self.lib().get("volume", 1.0) * 100))
        self._loading = False
        self._build_devices()
        self._build_pads()

    def _commit(self):
        self.c.commit()

    # ------------------------------------------------------------ devices
    def _build_devices(self):
        st = self.c.state
        boxes = core.all_boxes(st)
        if list(self.dev_boxes) != boxes:
            while self.dev_row.count():
                w = self.dev_row.takeAt(0).widget()
                if w is not None:
                    w.deleteLater()
            self.dev_boxes, self.dev_vols = {}, {}
            for box in boxes:
                cb = kit.CustomCheckBox(core.box_label(st, box))
                cb.toggled.connect(lambda on, b=box: self._toggle_device(b, on))
                vol = kit.CustomDoubleSpinBox()
                vol.setRange(0.0, core.SOUNDBOARD_VOLUME_MAX)
                vol.setDecimals(2)
                vol.setSingleStep(0.1)
                vol.setFixedWidth(74)
                vol.valueChanged.connect(lambda v, b=box: self._device_volume(b, v))
                self.dev_row.addWidget(cb)
                self.dev_row.addWidget(vol)
                self.dev_row.addSpacing(6)
                self.dev_boxes[box] = cb
                self.dev_vols[box] = vol
        self._sync_devices()

    def _sync_devices(self, *_):
        st, snap = self.c.state, self.c.snap
        for box, cb in self.dev_boxes.items():
            on = core.soundboard_on(st, box)
            vol = self.dev_vols[box]
            vol.blockSignals(True)
            vol.setValue(core.soundboard_volume(st, box))
            vol.blockSignals(False)
            vol.setEnabled(on)
            vol.setToolTip(f"How loud the soundboard plays into {core.box_label(st, box)} "
                           "(multiplier: 1.00 = as is, up to 10)")
            cb.blockSignals(True)
            cb.setChecked(on)
            cb.setText(core.box_label(st, box))
            cb.blockSignals(False)
            live = snap.by_name.get(core.soundboard_node_name(box)) is not None
            cb.setToolTip(("Sounds play into this device (after its EQ / noise suppression)"
                           if live else "Starting… (needs conduit-daemon)") if on
                          else "Tick to play sounds into this device too")

    def _toggle_device(self, box, on):
        hub = core.hub_config(self.c.state, box)
        if hub and bool(hub.get("soundboard")) != on:
            hub["soundboard"] = on
            self._commit()

    def _device_volume(self, box, v):
        hub = core.hub_config(self.c.state, box)
        if hub is not None and abs(float(hub.get("soundboard_volume", 1.0)) - v) > 1e-9:
            hub["soundboard_volume"] = round(float(v), 3)
            self._commit()

    def targets(self) -> list:
        return core.soundboard_boxes(self.c.state)

    # ------------------------------------------------------------ pads
    def _build_pads(self):
        while self.grid.count():
            w = self.grid.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        self.pads = {}
        q = self.search.text().strip().lower()
        sounds = [s for s in self.lib()["sounds"] if not q or q in s["name"].lower()]
        cols = max(1, (self.scroll.viewport().width() - 8) // (PAD_W + 8))
        for n, s in enumerate(sounds):
            pad = kit.CustomButton(self._pad_text(s))
            pad.setFixedSize(PAD_W, PAD_H)
            pad.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            missing = not sbm.sound_path(s).is_file()
            pad.setToolTip(f"{s['name']}\n{sbm.sound_path(s)}" + ("\n(file missing)" if missing else "")
                           + "\nClick: play · right-click: more")
            pad.clicked.connect(lambda _=False, sid=s["id"]: self.play(sid))
            pad.setContextMenuPolicy(Qt.CustomContextMenu)
            pad.customContextMenuRequested.connect(lambda pos, sid=s["id"], p=pad: self._pad_menu(sid, p.mapToGlobal(pos)))
            if missing:
                pad.setEnabled(False)
            self.grid.addWidget(pad, n // cols, n % cols)
            self.pads[s["id"]] = pad
        if not self.lib()["sounds"]:
            self.status.setText("The library is empty: Add Sounds…, Import Pack…, or drop audio files here.")
        elif not self.targets():
            self.status.setText("Tick a device under “Play into” to hear the pads.")
        else:
            self.status.setText("")

    def _pad_text(self, s) -> str:
        name = s["name"] if len(s["name"]) <= 22 else s["name"][:21] + "…"
        return ("▶ " if self.playing.get(s["id"]) else "") + name

    def resizeEvent(self, e):
        super().resizeEvent(e)
        QTimer.singleShot(0, self._reflow)

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self._reflow)

    def _reflow(self):
        """Rebuild the grid when the number of pads per row changes."""
        cols = max(1, (self.scroll.viewport().width() - 8) // (PAD_W + 8))
        if cols != getattr(self, "_cols", None):
            self._cols = cols
            self._build_pads()

    # ------------------------------------------------------------ playing
    def play(self, sound_id, boxes=None):
        s = next((x for x in self.lib()["sounds"] if x["id"] == sound_id), None)
        if s is None:
            return
        boxes = self.targets() if boxes is None else boxes
        if not boxes:
            self.status.setText("Tick a device under “Play into” first.")
            return
        path = sbm.sound_path(s)
        vol = s.get("volume", 1.0) * self.lib().get("volume", 1.0)
        down = []
        for box in boxes:
            if self.c.snap.by_name.get(core.soundboard_node_name(box)) is None:
                down.append(core.box_label(self.c.state, box))
                continue
            try:
                p = sbm.play(path, box, vol * core.soundboard_volume(self.c.state, box))
            except OSError as e:
                self.status.setText(f"Couldn't play {s['name']}: {e}")
                return
            self.playing.setdefault(sound_id, []).append((p, time.monotonic()))
        self.status.setText(f"The soundboard of {', '.join(down)} isn't running yet (is conduit-daemon running?)"
                            if down else "")
        self._refresh_pad(sound_id)
        if not self._tick.isActive():
            self._tick.start()

    def _poll(self):
        for sid in list(self.playing):
            alive = [(p, t) for p, t in self.playing[sid] if p.poll() is None]
            if len(alive) != len(self.playing[sid]):
                for p, _t in self.playing[sid]:
                    if p.poll() not in (None, 0, -15) and p.stderr is not None:
                        err = (p.stderr.read() or b"").decode(errors="replace").strip().splitlines()
                        if err:
                            self.status.setText(f"pw-play: {err[-1]}")
            if alive:
                self.playing[sid] = alive
            else:
                del self.playing[sid]
            self._refresh_pad(sid)
        if not self.playing:
            self._tick.stop()

    def _refresh_pad(self, sid):
        pad = self.pads.get(sid)
        s = next((x for x in self.lib()["sounds"] if x["id"] == sid), None)
        if pad is not None and s is not None:
            pad.setText(self._pad_text(s))

    def _stop_all(self):
        for procs in self.playing.values():
            for p, _t in procs:
                if p.poll() is None:
                    p.terminate()
        n = sbm.stop_all()
        self.playing.clear()
        for sid in list(self.pads):
            self._refresh_pad(sid)
        self.status.setText("Stopped." if n else "")

    # ------------------------------------------------------------ pad menu
    def _pad_menu(self, sid, gpos):
        s = next((x for x in self.lib()["sounds"] if x["id"] == sid), None)
        if s is None:
            return
        menu = kit.themed_menu("", self)
        menu.addAction("Play", lambda: self.play(sid))
        sub = menu.addMenu("Play into only")
        for box in core.all_boxes(self.c.state):
            a = sub.addAction(core.box_label(self.c.state, box), lambda b=box: self.play(sid, [b]))
            a.setEnabled(core.soundboard_on(self.c.state, box))
        menu.addSeparator()
        menu.addAction("Rename…", lambda: QTimer.singleShot(0, lambda: self._rename(sid)))
        menu.addAction(f"Volume ({dlg.format_volume(s.get('volume', 1.0))})…",
                       lambda: QTimer.singleShot(0, lambda: self._sound_volume(sid)))
        menu.addAction("Copy Command (for a hotkey)", lambda: self._copy_command(sid))
        menu.addSeparator()
        menu.addAction("Remove", lambda: self._remove(sid))
        menu.exec(gpos)

    def _rename(self, sid):
        s = next((x for x in self.lib()["sounds"] if x["id"] == sid), None)
        if s is None:
            return
        name = kit.ask_text(self, "Rename Sound", "Name", s["name"], "Rename")
        if name and name != s["name"]:
            s["name"] = name
            self._commit()

    def _sound_volume(self, sid):
        s = next((x for x in self.lib()["sounds"] if x["id"] == sid), None)
        if s is None:
            return
        v = dlg.ask_volume(self, f"Volume — {s['name']}", s.get("volume", 1.0))
        if v is not None:
            s["volume"] = min(4.0, v)
            self._commit()

    def command_for(self, sid) -> str:
        s = next((x for x in self.lib()["sounds"] if x["id"] == sid), None)
        boxes = self.targets() or ["mic"]
        devs = ",".join(b if b in ("mic", "speaker") else core.box_label(self.c.state, b) for b in boxes)
        name = (s or {}).get("name", "").replace('"', '\\"')
        return f'conduit --soundboard="{devs}" --sound="{name}"'

    def _copy_command(self, sid):
        QApplication.clipboard().setText(self.command_for(sid))
        self.status.setText(f"Copied: {self.command_for(sid)}")

    def _remove(self, sid):
        if sbm.remove_sound(self.c.state, sid):
            self.playing.pop(sid, None)
            self._commit()

    # ------------------------------------------------------------ library
    def _set_volume(self, v):
        if self._loading:
            return
        self.lib()["volume"] = round(v / 100.0, 3)
        self._commit()

    def _add_paths(self, paths):
        added, bad = 0, []
        for p in paths:
            try:
                added += len(sbm.import_path(self.c.state, p))
            except (OSError, ValueError) as e:
                bad.append(f"{Path(p).name}: {e}")
            except Exception as e:  # noqa: BLE001 -- a broken zip mustn't take the window down
                bad.append(f"{Path(p).name}: {e}")
        if added:
            self._commit()
        self.status.setText(f"Added {added} sound(s)." + (f"  Skipped: {'; '.join(bad)}" if bad else ""))

    def _add_files(self):
        paths, _f = kit.get_open_file_names(self, "Add Sounds", str(Path.home()), AUDIO_FILTER)
        if paths:
            self._add_paths(paths)

    def _import(self):
        path, _f = kit.get_open_file_name(self, "Import Soundboard Pack", str(Path.home()), PACK_FILTER)
        if path:
            self._add_paths([path])

    def _export(self):
        if not self.lib()["sounds"]:
            self.status.setText("Nothing to export yet.")
            return
        path, _f = kit.get_save_file_name(self, "Export Soundboard Pack", str(Path.home() / "soundboard.zip"),
                                          PACK_FILTER)
        if path:
            try:
                n = sbm.export_pack(self.c.state, path)
            except OSError as e:
                self.status.setText(f"Export failed: {e}")
                return
            self.status.setText(f"Exported {n} sound(s) to {path if path.endswith('.zip') else path + '.zip'}")

    # drag & drop
    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if paths:
            self._add_paths(paths)
            e.acceptProposedAction()

    def closeEvent(self, e):
        try:
            self.c.state_changed.disconnect(self._external)
            self.c.live_changed.disconnect(self._sync_devices)
        except (RuntimeError, TypeError):
            pass
        _open.pop(id(self.c), None)
        super().closeEvent(e)


_open: dict = {}


def open_soundboard(parent, controller) -> SoundboardDialog:
    d = _open.get(id(controller))
    if d is None:
        d = _open[id(controller)] = SoundboardDialog(controller, parent)
    d.show()
    d.raise_()
    d.activateWindow()
    return d
