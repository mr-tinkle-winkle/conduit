#!/usr/bin/env python3
"""
conduit_core.py -- the model shared by conduit_daemon.py and the GUI.

Everything that has to agree between "what the GUI shows" and "what the daemon
does" lives here: the state.json schema (v2) and its migration from the old
list format, PipeWire graph parsing, auto-detect, and the one function that
turns the config into concrete PipeWire port links (``compute_plan``).  The
GUI calls the exact same ``compute_plan`` to decide whether a configured link
is live (blue / orange / ...) or still pending (gray), so the two can never
drift apart.

STATE v2 (~/.config/conduit/state.json)
---------------------------------------
    {
      "version": 2,
      "speaker": {"enabled": true, "volume": 1.0, "muted": false},
      "mic":     {"enabled": true, "volume": 1.0, "muted": false,
                  "noise_suppression": "none" | "rnnoise" | "deepfilter" | "dpdfnet" | "webrtc"},
      "custom":  {"next_id": 2, "conduits": [
                   {"id": 1, "name": "Game Mix", "enabled": true,
                    "as_speaker": true, "as_microphone": true,
                    "mic_noise_suppression": "none", "volume": 1.0, "muted": false}]},
      "cells": [
        {"id": "c3", "label": "Spotify", "box": "speaker", "speaker": false,
         "volume": 1.0, "blocked": false, "color": null,
         "auto_detect": {...same six keys as before...},
         "events": [{"kind": "active", "outcomes": {"c5": "block"}}]}
      ],
      "links": [
        {"id": "l7", "src": "c3", "src_port": "FL", "dst": "hub:speaker", "dst_port": "FL",
         "volume": 1.0, "blocked": false, "color": null, "anti": false}
      ],
      "next_cell_id": 4, "next_link_id": 8
    }

Cells
  A cell is one device or app stream, matched by label exactly like the old
  list entries (node.description for devices, application.name for streams),
  plus its own auto-detect sweep.  ``box`` is which canvas box it sits in
  ("speaker", "mic" or "custom.<id>").  ``speaker: true`` marks a real output
  device added with *New Speaker* (bypass semantics, see below).
  The same label may have several cells in different boxes.

Hub cells
  Never stored in "cells" -- they exist implicitly:
    hub:speaker            conduit_virtual_speaker
    hub:mic                conduit_virtual_mic
    hub:custom.<id>        conduit_custom_<id>         (the conduit's sink)
    hub:custom.<id>.mic    conduit_custom_<id>_mic     (only while as_microphone)
    ns:mic, ns:custom.<id> the noise-suppression processor (only while a method is set;
                           its input side is the processor's sink, its output side the
                           processor's source).  With NS off, ns:mic resolves to the hub.

Links
  Stored per port.  ``src_port`` / ``dst_port`` are PipeWire channel names
  (FL, FR, MONO, ...).  The special port "*" means "every port" -- used by
  anti-links (a blocked "*" -> "*" link prunes every link between the two
  cells) and accepted for unblocked links too (pairs channels like the old
  stereo matching).  A link whose channel doesn't exist on the live node falls
  back to the node's only port (mono devices) or the same position (FL=0,
  FR=1, ...), so a cell drawn as stereo still works against a mono mic.

Blocks
  ``blocked`` on a cell: every PipeWire link of every node the cell matches is
  removed each cycle -- including ones WirePlumber makes -- so it's silent.
  ``blocked`` on a link: that port pair is never linked (an anti-link).
  ``anti: true`` marks an anti-link Conduit created automatically for a bypass.

Equaliser
  Every hub dict (speaker, mic, each conduit) may carry "eq": {"enabled", "preamp", "bands": [...]}
  -- see conduit_eq.py.  While enabled, the hub's output side is the equaliser's output node, so
  every link out of the hub (and noise suppression, and a conduit's mic tap) gets the EQ'd signal.

Volumes
  A cell's and a link's volume are inline gain stages, multiplied together per
  link: effective = src_cell.volume * link.volume * dst_cell.volume.  A link
  whose effective volume isn't 1.0 is routed through its own gain node
  (conduit_gain_<hash of link id>).  Hub cells' volume is the master volume
  (wpctl on the virtual device itself) and isn't part of that product.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import conduit_eq

CONFIG_DIR = Path.home() / ".config" / "conduit"
STATE_FILE = CONFIG_DIR / "state.json"
LAYOUT_FILE = CONFIG_DIR / "layout.json"          # GUI only -- the daemon never reads it
LINK_CACHE_FILE = CONFIG_DIR / ".link_cache.json"
V1_BACKUP_FILE = CONFIG_DIR / "state.v1.backup.json"

SCHEMA_VERSION = 2

VIRTUAL_SPEAKER = "conduit_virtual_speaker"
VIRTUAL_MIC = "conduit_virtual_mic"
CUSTOM_NODE_PREFIX = "conduit_custom_"
GAIN_NODE_PREFIX = "conduit_gain_"
NS_NODE_PREFIX = "conduit_ns_"
EQ_NODE_PREFIX = conduit_eq.NODE_PREFIX          # conduit_eq_
SPECTRUM_NODE_PREFIX = "conduit_spectrum"        # the GUI's analyser capture streams
LISTEN_NODE_PREFIX = "conduit_listen_"           # the GUI's "Listen to this device" loopbacks
METER_NODE_PREFIX = "conduit_meter_"             # the GUI's level meters
HEARING_NODE_PREFIX = "conduit_hearing_"         # conduit-hearing's headphone level taps
LIMITER_NODE_PREFIX = "conduit_limit_"           # the loudness limiter's filter-chain
SOUNDBOARD_NODE_PREFIX = "conduit_soundboard_"   # one mixing sink per device with a soundboard
SOUNDBOARD_PLAY_PREFIX = "conduit_sbplay_"       # the pw-play streams that play sounds into it
# nodes the graph never shows as devices (and whose links aren't "unmanaged links")
GUI_PREFIXES = (SPECTRUM_NODE_PREFIX, LISTEN_NODE_PREFIX, METER_NODE_PREFIX, HEARING_NODE_PREFIX,
                SOUNDBOARD_NODE_PREFIX, SOUNDBOARD_PLAY_PREFIX)
OUR_PREFIXES = (CUSTOM_NODE_PREFIX, GAIN_NODE_PREFIX, NS_NODE_PREFIX, EQ_NODE_PREFIX,
                LIMITER_NODE_PREFIX) + GUI_PREFIXES
OUR_FIXED_NAMES = {VIRTUAL_SPEAKER, VIRTUAL_MIC}

HUB_SPEAKER = "hub:speaker"
HUB_MIC = "hub:mic"
NS_MIC = "ns:mic"

NOISE_SUPPRESSION_METHODS = ("rnnoise", "deepfilter", "dpdfnet", "webrtc")
NOISE_SUPPRESSION_NAMES = {"rnnoise": "RNNoise", "deepfilter": "DeepFilterNet", "dpdfnet": "DPDFNet",
                           "webrtc": "WebRTC"}
EVENT_KINDS = ("active", "created", "inactive", "deleted")
EVENT_KIND_LABELS = {
    "active": "Device becomes Active",
    "created": "Device is Created",
    "inactive": "Device becomes Inactive",
    "deleted": "Device is Deleted",
}

DEFAULT_AUTO_DETECT = {
    "prefix": False, "keyword": False, "keyword_text": "", "same_app": False,
    "anti": False, "anti_keyword_text": "",
}

STEREO = ["FL", "FR"]
_CHANNEL_INDEX = {"FL": 0, "FR": 1, "FC": 2, "LFE": 3, "RL": 4, "RR": 5, "SL": 6, "SR": 7,
                  "MONO": 0, "AUX0": 0, "AUX1": 1, "AUX2": 2, "AUX3": 3}


# How quickly the daemon notices new audio things.
#   instant  react to PipeWire's own change events (a new stream is linked within a few tens of ms)
#   poll_ms  how often it ALSO re-checks on a timer -- the only mechanism when instant is off
DEFAULT_DAEMON = {"instant": True, "poll_ms": 2000, "restart_helpers": 0,   # bump to restart EQ / NS
                  "volume_memory": True,     # remember device volumes, put them back after reboots
                  "volume_locks": []}        # node names whose volume is held (undo any change)
POLL_CHOICES_MS = (100, 250, 500, 1000, 2000, 5000)
POLL_MIN_MS, POLL_MAX_MS = 50, 60000


def _norm_daemon(raw) -> dict:
    out = dict(DEFAULT_DAEMON)
    if isinstance(raw, dict):
        out["instant"] = bool(raw.get("instant", True))
        try:
            out["poll_ms"] = int(max(POLL_MIN_MS, min(POLL_MAX_MS, float(raw.get("poll_ms", 2000)))))
        except (TypeError, ValueError):
            pass
        try:
            out["restart_helpers"] = int(raw.get("restart_helpers", 0))
        except (TypeError, ValueError):
            pass
        out["volume_memory"] = bool(raw.get("volume_memory", True))
        locks = raw.get("volume_locks")
        out["volume_locks"] = sorted({x for x in locks if isinstance(x, str) and x}) if isinstance(locks, list) else []
    return out


def default_soundboard() -> dict:
    return {"sounds": [], "next_id": 1, "volume": 1.0}


def norm_soundboard(raw) -> dict:
    """The sound library: [{"id": "s1", "name", "file", "volume"}] -- `file` is relative to
    SOUNDS_DIR (imported copies) or absolute (a file left where it was)."""
    sb = default_soundboard()
    if not isinstance(raw, dict):
        return sb
    sb["volume"] = max(0.0, min(4.0, _valid_float(raw.get("volume"))))
    max_id = 0
    for x in raw.get("sounds", []) if isinstance(raw.get("sounds"), list) else []:
        if not isinstance(x, dict) or not isinstance(x.get("file"), str) or not x["file"]:
            continue
        sid = x.get("id") if isinstance(x.get("id"), str) else None
        m = re.fullmatch(r"s(\d+)", sid or "")
        if m:
            max_id = max(max_id, int(m.group(1)))
        sb["sounds"].append({**x, "id": sid, "name": str(x.get("name") or Path(x["file"]).stem),
                             "volume": max(0.0, min(4.0, _valid_float(x.get("volume"))))})
    nid = raw.get("next_id")
    nid = nid if isinstance(nid, int) and nid > max_id else max_id + 1
    for x in sb["sounds"]:
        if not x["id"] or not re.fullmatch(r"s\d+", x["id"]):
            x["id"], nid = f"s{nid}", nid + 1
    sb["next_id"] = nid
    return sb


def default_state() -> dict:
    return {
        "version": SCHEMA_VERSION,
        "speaker": {"enabled": True, "volume": 1.0, "muted": False, "eq": conduit_eq.default_eq(),
                    "soundboard": False, "soundboard_volume": 1.0, "limiter": norm_limiter(None)},
        "mic": {"enabled": True, "volume": 1.0, "muted": False, "noise_suppression": "none",
                "eq": conduit_eq.default_eq(), "soundboard": False, "soundboard_volume": 1.0,
                "limiter": norm_limiter(None)},
        "custom": {"next_id": 1, "conduits": []},
        "soundboard": default_soundboard(),
        "daemon": dict(DEFAULT_DAEMON),
        "cells": [],
        "links": [],
        "next_cell_id": 1,
        "next_link_id": 1,
    }


# ---------------------------------------------------------------------------
# ids / names
# ---------------------------------------------------------------------------

def hub_custom(cid) -> str:
    return f"hub:custom.{cid}"


def hub_custom_mic(cid) -> str:
    return f"hub:custom.{cid}.mic"


def ns_cell_id(consumer_key: str) -> str:
    return f"ns:{consumer_key}"


def custom_node_name(cid) -> str:
    return f"{CUSTOM_NODE_PREFIX}{cid}"


def custom_mic_node_name(cid) -> str:
    return f"{CUSTOM_NODE_PREFIX}{cid}_mic"


def noise_processor_names(consumer_key: str, method: str) -> tuple[str, str]:
    safe_key = re.sub(r"[^a-zA-Z0-9_]", "_", consumer_key)
    base = f"{NS_NODE_PREFIX}{safe_key}_{method}"
    return f"{base}_in", f"{base}_out"


def gain_node_name(link_id: str) -> str:
    return f"{GAIN_NODE_PREFIX}{hashlib.md5(('link:' + link_id).encode()).hexdigest()[:12]}"


def is_hub(cell_id: str) -> bool:
    return cell_id.startswith("hub:") or cell_id.startswith("ns:")


def box_of_hub(cell_id: str) -> str:
    """hub:speaker -> speaker, hub:custom.3.mic -> custom.3, ns:custom.3 -> custom.3"""
    rest = cell_id.split(":", 1)[1]
    if rest.startswith("custom."):
        return "custom." + rest.split(".")[1]
    return rest


def box_label(state: dict, box: str) -> str:
    if box == "speaker":
        return "Speaker"
    if box == "mic":
        return "Microphone"
    c = conduit_by_box(state, box)
    return (c or {}).get("name") or box


def conduit_by_box(state: dict, box: str):
    if not box.startswith("custom."):
        return None
    try:
        cid = int(box.split(".")[1])
    except (IndexError, ValueError):
        return None
    return conduit_by_id(state, cid)


def conduit_by_id(state: dict, cid):
    for c in state.get("custom", {}).get("conduits", []):
        if c["id"] == cid:
            return c
    return None


def all_boxes(state: dict) -> list[str]:
    return ["speaker", "mic"] + [f"custom.{c['id']}" for c in state["custom"]["conduits"]]


DEEPFILTER_STRENGTHS = [(6.0, "Light"), (12.0, "Medium"), (24.0, "Strong"), (48.0, "Very strong"),
                        (100.0, "Maximum")]
DEEPFILTER_STRENGTH_MIN, DEEPFILTER_STRENGTH_MAX = 1.0, 100.0


def ns_strength(state: dict, box: str) -> float:
    """DeepFilterNet's / DPDFNet's strength for a box: its attenuation limit in dB -- how far it may pull
    noise down (100 = as far as it can; lower keeps some room tone and sounds more natural)."""
    try:
        v = float(hub_config(state, box).get("ns_strength", DEEPFILTER_STRENGTH_MAX))
    except (TypeError, ValueError):
        v = DEEPFILTER_STRENGTH_MAX
    return max(DEEPFILTER_STRENGTH_MIN, min(DEEPFILTER_STRENGTH_MAX, v))


# Methods with a strength (an attenuation limit in dB, changed live) and a choice of model.
STRENGTH_METHODS = ("deepfilter", "dpdfnet")
NS_MODELS = {
    "deepfilter": [("low-latency", "Low latency", "DeepFilterNet3 LL: less delay, very slightly less clean"),
                   ("full", "Full", "DeepFilterNet3: a bit cleaner, ~40 ms more delay")],
    "dpdfnet": [("dpdfnet2", "DPDFNet-2", "lighter on the CPU"),
                ("dpdfnet8", "DPDFNet-8", "the best one, about 3x the CPU of DPDFNet-2")],
}
NS_MODEL_DEFAULTS = {"deepfilter": "low-latency", "dpdfnet": "dpdfnet2"}
CAPABILITIES_FILE_NAME = ".capabilities.json"


def ns_model_key(method: str) -> str:
    return f"{method}_model"


def ns_model_choice(state: dict, box: str, method: str):
    """The model picked in the app for this box, or None = the default (NixOS config)."""
    v = hub_config(state, box).get(ns_model_key(method))
    return v if v in {k for k, _n, _d in NS_MODELS.get(method, [])} else None


def ns_default_model(method: str, caps: dict | None = None) -> str:
    caps = read_capabilities() if caps is None else caps
    v = caps.get(ns_model_key(method))
    return v if v in {k for k, _n, _d in NS_MODELS.get(method, [])} else NS_MODEL_DEFAULTS.get(method, "")


def ns_model(state: dict, box: str, method: str, caps: dict | None = None) -> str:
    return ns_model_choice(state, box, method) or ns_default_model(method, caps)


def set_ns_model(state: dict, box: str, method: str, model) -> None:
    hub = hub_config(state, box)
    if model is None:
        hub.pop(ns_model_key(method), None)
    elif hub is not None:
        hub[ns_model_key(method)] = model


def ns_model_name(method: str, model: str) -> str:
    return next((n for k, n, _d in NS_MODELS.get(method, []) if k == model), model)


def read_capabilities() -> dict:
    """What the daemon can run (written by it at start): which noise suppressors / models are
    installed and the NixOS config's default models.  {} when unknown (no daemon yet)."""
    try:
        data = json.loads((CONFIG_DIR / CAPABILITIES_FILE_NAME).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def ns_available(method: str, model: str | None = None, caps: dict | None = None) -> bool:
    """False only when the daemon said it can't (unknown = assume it can)."""
    caps = read_capabilities() if caps is None else caps
    if not caps:
        return True
    if method == "deepfilter" and model == "full":
        return bool(caps.get("deepfilter_full", False))
    return bool(caps.get(method, True))


def ns_method(state: dict, consumer_key: str) -> str:
    if consumer_key == "mic":
        return state["mic"].get("noise_suppression", "none")
    c = conduit_by_box(state, consumer_key)
    if c and c.get("as_microphone"):
        return c.get("mic_noise_suppression", "none")
    return "none"


def hub_cells_for_box(state: dict, box: str) -> list[str]:
    """The fixed hub cells a box shows, in display order."""
    if box == "speaker":
        return [HUB_SPEAKER]
    if box == "mic":
        out = [HUB_MIC]
        if ns_method(state, "mic") in NOISE_SUPPRESSION_METHODS:
            out.append(NS_MIC)
        return out
    c = conduit_by_box(state, box)
    if c is None:
        return []
    cid = c["id"]
    out = [hub_custom(cid)]
    if c.get("as_microphone"):
        out.append(hub_custom_mic(cid))
        if ns_method(state, box) in NOISE_SUPPRESSION_METHODS:
            out.append(ns_cell_id(box))
    return out


def hub_display_name(state: dict, cell_id: str) -> str:
    if cell_id == HUB_SPEAKER:
        return "Virtual Speaker"
    if cell_id == HUB_MIC:
        return "Virtual Mic"
    box = box_of_hub(cell_id)
    if cell_id.startswith("ns:"):
        method = ns_method(state, box)
        return f"Noise Suppression ({NOISE_SUPPRESSION_NAMES.get(method, method)})"
    name = box_label(state, box)
    if cell_id.endswith(".mic"):
        return f"{name} (Mic)"
    return name


def hub_enabled(state: dict, cell_id: str) -> bool:
    box = box_of_hub(cell_id)
    if box == "speaker":
        return state["speaker"].get("enabled", True)
    if box == "mic":
        return state["mic"].get("enabled", True)
    c = conduit_by_box(state, box)
    return bool(c and c.get("enabled", True))


def box_enabled(state: dict, box: str) -> bool:
    if box in ("speaker", "mic"):
        return state[box].get("enabled", True)
    c = conduit_by_box(state, box)
    return bool(c and c.get("enabled", True))


def box_is_microphone(state: dict, box: str) -> bool:
    if box == "mic":
        return True
    c = conduit_by_box(state, box)
    return bool(c and c.get("as_microphone"))


# ---------------------------------------------------------------------------
# state load / save / migration
# ---------------------------------------------------------------------------

def _valid_float(value, default=1.0):
    try:
        f = float(value)
        return f if f == f else default            # NaN guard
    except (TypeError, ValueError):
        return default


def _norm_auto_detect(ad) -> dict:
    out = dict(DEFAULT_AUTO_DETECT)
    if isinstance(ad, dict):
        out.update({k: ad[k] for k in DEFAULT_AUTO_DETECT if k in ad})
    return out


def _migrate_v1_items(loaded) -> list[dict]:
    """Every pre-v2 list shape -> [{label, enabled, volume, mono, auto_detect}]."""
    def entry(label, ad=None, enabled=True, volume=1.0, mono=False):
        return {"label": label, "enabled": enabled if isinstance(enabled, bool) else True,
                "volume": _valid_float(volume), "mono": bool(mono) if isinstance(mono, bool) else False,
                "auto_detect": _norm_auto_detect(ad)}
    if isinstance(loaded, list):
        res = []
        for e in loaded:
            if isinstance(e, str):
                res.append(entry(e))
            elif isinstance(e, dict) and isinstance(e.get("label"), str):
                res.append(entry(e["label"], e.get("auto_detect"), e.get("enabled", True),
                                 e.get("volume", 1.0), e.get("mono", False)))
        return res
    if isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
        return [entry(e, loaded.get("auto_detect")) for e in loaded["items"] if isinstance(e, str)]
    return []


def is_v1(data) -> bool:
    return isinstance(data, dict) and data.get("version", 1) < SCHEMA_VERSION and (
        "mic" in data or "speaker" in data or "custom" in data)


def migrate_v1(data: dict) -> dict:
    """Old list config -> v2 cells + explicit per-port links.  Deterministic (same input, same
    ids) since the daemon may run it every cycle until something writes the file back.

      - every list entry becomes a cell in its box (one cell per label per box) and stereo
        per-port links to / from the hub: FL->FL, FR->FR (mono: every port to every port)
      - entry volume -> the volume of its links; auto_detect -> the cell
      - enabled=false -> its links are blocked
      - bypass entries -> direct links to the destination speaker cell, plus a default
        anti-link (blocked "*" -> "*") to the Virtual Speaker
      - bypass_target -> a speaker cell (speaker: true)
      - mic outputs with noise suppression on come from the processor (ns:mic), as before
    """
    st = default_state()
    mic = data.get("mic") if isinstance(data.get("mic"), dict) else {}
    spk = data.get("speaker") if isinstance(data.get("speaker"), dict) else {}
    st["mic"].update(volume=_valid_float(mic.get("volume")), muted=bool(mic.get("muted", False)))
    ns = mic.get("noise_suppression")
    st["mic"]["noise_suppression"] = ns if ns in NOISE_SUPPRESSION_METHODS else "none"
    st["speaker"].update(volume=_valid_float(spk.get("volume")), muted=bool(spk.get("muted", False)))

    cells_by_key: dict[tuple, dict] = {}

    def cell(box, label, ad=None, speaker=False):
        key = (box, label)
        c = cells_by_key.get(key)
        if c is None:
            c = new_cell(st, label, box)
            cells_by_key[key] = c
        if ad and any(ad.get(k) for k in ("prefix", "keyword", "same_app", "anti")) \
                and c["auto_detect"] == DEFAULT_AUTO_DETECT:
            c["auto_detect"] = _norm_auto_detect(ad)
        if speaker:
            c["speaker"] = True
        return c

    def links(src, dst, entry, mono=None):
        mono = entry.get("mono", False) if mono is None else mono
        pairs = [(a, b) for a in STEREO for b in STEREO] if mono else [(ch, ch) for ch in STEREO]
        for a, b in pairs:
            new_link(st, src, a, dst, b, volume=entry.get("volume", 1.0),
                     blocked=not entry.get("enabled", True))

    def hub_lists(box, hub_in, hub_out, inputs, outputs):
        for e in inputs:
            links(cell(box, e["label"], e["auto_detect"])["id"], hub_in, e)
        for e in outputs:
            links(hub_out, cell(box, e["label"], e["auto_detect"])["id"], e)

    bypass = _migrate_v1_items(spk.get("bypass"))
    bypass_labels = {e["label"] for e in bypass if e.get("enabled", True)}
    speaker_inputs = [e for e in _migrate_v1_items(spk.get("inputs")) if e["label"] not in bypass_labels]
    hub_lists("speaker", HUB_SPEAKER, HUB_SPEAKER, speaker_inputs, _migrate_v1_items(spk.get("outputs")))

    target_label = spk.get("bypass_target")
    target = cell("speaker", target_label, speaker=True) if target_label else None
    for e in bypass:
        app = cell("speaker", e["label"], e["auto_detect"])
        if target is not None:
            links(app["id"], target["id"], e)
        if e.get("enabled", True):
            new_link(st, app["id"], "*", HUB_SPEAKER, "*", blocked=True, anti=True)

    mic_out_hub = NS_MIC if st["mic"]["noise_suppression"] != "none" else HUB_MIC
    hub_lists("mic", HUB_MIC, mic_out_hub, _migrate_v1_items(mic.get("inputs")),
              _migrate_v1_items(mic.get("outputs")))

    custom = data.get("custom") if isinstance(data.get("custom"), dict) else {}
    max_id = 0
    for c in custom.get("conduits", []) if isinstance(custom.get("conduits"), list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("id"), int):
            continue
        cid = c["id"]
        max_id = max(max_id, cid)
        method = c.get("mic_noise_suppression")
        st["custom"]["conduits"].append({
            "id": cid, "name": c.get("name") or f"Custom Conduit {cid}", "enabled": True,
            "as_speaker": bool(c.get("as_speaker", True)), "as_microphone": bool(c.get("as_microphone", False)),
            "mic_noise_suppression": method if method in NOISE_SUPPRESSION_METHODS else "none",
            "volume": _valid_float(c.get("volume")), "muted": bool(c.get("muted", False)),
            "eq": conduit_eq.default_eq(), "soundboard": False, "soundboard_volume": 1.0,
            "limiter": norm_limiter(None),
        })
        box = f"custom.{cid}"
        hub_lists(box, hub_custom(cid), hub_custom(cid), _migrate_v1_items(c.get("inputs")),
                  _migrate_v1_items(c.get("outputs")))
    nid = custom.get("next_id")
    st["custom"]["next_id"] = nid if isinstance(nid, int) and nid > max_id else max_id + 1
    return st


def normalize(data) -> dict:
    """Any on-disk content -> a complete, valid v2 state (unknown keys on cells / links are kept)."""
    if not isinstance(data, dict):
        data = {}
    if is_v1(data):
        return migrate_v1(data)
    st = default_state()
    st["daemon"] = _norm_daemon(data.get("daemon"))
    for hub in ("speaker", "mic"):
        src = data.get(hub) if isinstance(data.get(hub), dict) else {}
        st[hub].update({k: v for k, v in src.items()})
        st[hub]["enabled"] = bool(st[hub].get("enabled", True))
        st[hub]["volume"] = _valid_float(st[hub].get("volume"))
        st[hub]["muted"] = bool(st[hub].get("muted", False))
        st[hub]["eq"] = conduit_eq.norm_eq(src.get("eq"))
        st[hub]["soundboard"] = bool(src.get("soundboard", False))
        st[hub]["soundboard_volume"] = soundboard_volume_value(src.get("soundboard_volume"))
    st["speaker"]["limiter"] = norm_limiter(st["speaker"].get("limiter"))
    st["mic"]["limiter"] = norm_limiter(st["mic"].get("limiter"))
    if st["mic"].get("noise_suppression") not in NOISE_SUPPRESSION_METHODS:
        st["mic"]["noise_suppression"] = "none"

    custom = data.get("custom") if isinstance(data.get("custom"), dict) else {}
    max_id = 0
    for c in custom.get("conduits", []) if isinstance(custom.get("conduits"), list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("id"), int):
            continue
        max_id = max(max_id, c["id"])
        method = c.get("mic_noise_suppression")
        st["custom"]["conduits"].append({**c,
            "name": c.get("name") or f"Custom Conduit {c['id']}",
            "enabled": bool(c.get("enabled", True)),
            "as_speaker": bool(c.get("as_speaker", True)),
            "as_microphone": bool(c.get("as_microphone", False)),
            "mic_noise_suppression": method if method in NOISE_SUPPRESSION_METHODS else "none",
            "volume": _valid_float(c.get("volume")), "muted": bool(c.get("muted", False)),
            "eq": conduit_eq.norm_eq(c.get("eq")),
            "soundboard": bool(c.get("soundboard", False)),
            "soundboard_volume": soundboard_volume_value(c.get("soundboard_volume")),
            "limiter": norm_limiter(c.get("limiter")),
            **({"ns_strength": c["ns_strength"]} if isinstance(c.get("ns_strength"), (int, float)) else {}),
            **{ns_model_key(m): c[ns_model_key(m)] for m in NS_MODELS if isinstance(c.get(ns_model_key(m)), str)}})
    nid = custom.get("next_id")
    st["custom"]["next_id"] = nid if isinstance(nid, int) and nid > max_id else max_id + 1
    st["soundboard"] = norm_soundboard(data.get("soundboard"))

    valid_boxes = set(all_boxes(st))
    max_cell = 0
    for c in data.get("cells", []) if isinstance(data.get("cells"), list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("id"), str) or not isinstance(c.get("label"), str):
            continue
        m = re.fullmatch(r"c(\d+)", c["id"])
        if m:
            max_cell = max(max_cell, int(m.group(1)))
        events = []
        for ev in c.get("events", []) if isinstance(c.get("events"), list) else []:
            if isinstance(ev, dict) and ev.get("kind") in EVENT_KINDS:
                outs = ev.get("outcomes") if isinstance(ev.get("outcomes"), dict) else {}
                events.append({"kind": ev["kind"],
                               "outcomes": {k: v for k, v in outs.items() if v in ("block", "unblock")}})
        st["cells"].append({**c,
            "box": c.get("box") if c.get("box") in valid_boxes else "speaker",
            "speaker": bool(c.get("speaker", False)),
            "volume": _valid_float(c.get("volume")),
            "blocked": bool(c.get("blocked", False)),
            "color": c.get("color") if isinstance(c.get("color"), str) else None,
            "auto_detect": _norm_auto_detect(c.get("auto_detect")),
            "events": events,
            **({"limiter": norm_limiter(c["limiter"])} if isinstance(c.get("limiter"), dict) else {})})
    cell_ids = {c["id"] for c in st["cells"]}

    max_link = 0
    for l in data.get("links", []) if isinstance(data.get("links"), list) else []:
        if not isinstance(l, dict) or not isinstance(l.get("id"), str):
            continue
        if not all(isinstance(l.get(k), str) for k in ("src", "src_port", "dst", "dst_port")):
            continue
        if (l["src"] not in cell_ids and not is_hub(l["src"])) or (l["dst"] not in cell_ids and not is_hub(l["dst"])):
            continue
        m = re.fullmatch(r"l(\d+)", l["id"])
        if m:
            max_link = max(max_link, int(m.group(1)))
        st["links"].append({**l, "volume": _valid_float(l.get("volume")),
                            "blocked": bool(l.get("blocked", False)), "anti": bool(l.get("anti", False)),
                            "color": l.get("color") if isinstance(l.get("color"), str) else None})
    nc, nl = data.get("next_cell_id"), data.get("next_link_id")
    st["next_cell_id"] = nc if isinstance(nc, int) and nc > max_cell else max_cell + 1
    st["next_link_id"] = nl if isinstance(nl, int) and nl > max_link else max_link + 1
    return st


def read_raw_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def load_state() -> dict:
    return normalize(read_raw_state() or {})


def atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_state(state: dict) -> None:
    out = copy.deepcopy(state)
    out["version"] = SCHEMA_VERSION
    atomic_write_json(STATE_FILE, out)


def ensure_config_exists() -> None:
    """Create a default state, or migrate a v1 file in place (keeping a backup of the original)."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    raw = read_raw_state()
    if raw is None and not STATE_FILE.exists():
        save_state(default_state())
    elif is_v1(raw):
        if not V1_BACKUP_FILE.exists():
            atomic_write_json(V1_BACKUP_FILE, raw)
        save_state(migrate_v1(raw))


def restart_daemon() -> None:
    """Hard restart (tears down noise-suppression / EQ helpers too).  Edits don't need it."""
    subprocess.run(["systemctl", "--user", "restart", "conduit-daemon.service"], capture_output=True)


def notify_daemon() -> None:
    """Called after state.json is written.  The daemon watches the file and applies edits
    within ~100 ms by itself, so all that's left is making sure it is running at all
    (`start` is a no-op when it already is)."""
    try:
        subprocess.run(["systemctl", "--user", "start", "conduit-daemon.service"], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def hub_config(state: dict, box: str) -> dict:
    """The settings dict of a box's hub: state["speaker"], state["mic"] or the conduit entry."""
    if box in ("speaker", "mic"):
        return state[box]
    return conduit_by_box(state, box) or {}


SOUNDBOARD_VOLUME_MAX = 10.0


def soundboard_volume_value(v) -> float:
    return max(0.0, min(SOUNDBOARD_VOLUME_MAX, _valid_float(v)))


def soundboard_volume(state: dict, box: str) -> float:
    """How loud the soundboard plays into this device (multiplier; each device has its own,
    e.g. 5.0 into the mic and 0.5 into the speaker you monitor on)."""
    return soundboard_volume_value(hub_config(state, box).get("soundboard_volume", 1.0))


def soundboard_on(state: dict, box: str) -> bool:
    return bool(hub_config(state, box).get("soundboard"))


def soundboard_node_name(box: str) -> str:
    return SOUNDBOARD_NODE_PREFIX + "".join(ch if ch.isalnum() else "_" for ch in box)


def soundboard_boxes(state: dict) -> list:
    return [b for b in all_boxes(state) if soundboard_on(state, b)]


def device_outputs(state: dict, box: str, snap: "Snapshot") -> list:
    """The last node(s) of a device's chain -- what its listeners are linked to (after EQ and
    noise suppression).  A custom conduit used as a microphone has two: its monitor and its
    microphone tap."""
    out = []

    def add(n):
        if n is not None and n not in out:
            out.append(n)
    if box == "mic":
        add(hub_node(state, ns_cell_id("mic"), "out", snap) if ns_method(state, "mic") in NOISE_SUPPRESSION_METHODS
            else hub_out_node(state, "mic", snap))
    else:
        add(hub_out_node(state, box, snap))
        c = conduit_by_box(state, box)
        if c and c.get("as_microphone"):
            add(hub_node(state, ns_cell_id(box), "out", snap) if ns_method(state, box) in NOISE_SUPPRESSION_METHODS
                else snap.by_name.get(custom_mic_node_name(c["id"])))
    return out


def eq_config(state: dict, box: str) -> dict:
    return hub_config(state, box).get("eq") or conduit_eq.default_eq()


def eq_enabled(state: dict, box: str) -> bool:
    return bool(eq_config(state, box).get("enabled"))


# ---------------------------------------------------------------------------
# model editing helpers (used by both editors)
# ---------------------------------------------------------------------------

def new_cell(state: dict, label: str, box: str, **extra) -> dict:
    cid = f"c{state['next_cell_id']}"
    state["next_cell_id"] += 1
    cell = {"id": cid, "label": label, "box": box, "speaker": False, "volume": 1.0, "blocked": False,
            "color": None, "auto_detect": dict(DEFAULT_AUTO_DETECT), "events": []}
    cell.update(extra)
    state["cells"].append(cell)
    return cell


def new_link(state: dict, src: str, src_port: str, dst: str, dst_port: str, **extra) -> dict:
    for l in state["links"]:          # never duplicate a port pair: update the existing one instead
        if (l["src"], l["src_port"], l["dst"], l["dst_port"]) == (src, src_port, dst, dst_port):
            for k, v in extra.items():
                l[k] = v
            return l
    lid = f"l{state['next_link_id']}"
    state["next_link_id"] += 1
    link = {"id": lid, "src": src, "src_port": src_port, "dst": dst, "dst_port": dst_port,
            "volume": 1.0, "blocked": False, "color": None, "anti": False}
    link.update(extra)
    state["links"].append(link)
    return link


def cell_by_id(state: dict, cell_id: str):
    for c in state["cells"]:
        if c["id"] == cell_id:
            return c
    return None


def link_by_id(state: dict, link_id: str):
    for l in state["links"]:
        if l["id"] == link_id:
            return l
    return None


def remove_links(state: dict, link_ids) -> None:
    ids = set(link_ids)
    removed = [l for l in state["links"] if l["id"] in ids]
    state["links"] = [l for l in state["links"] if l["id"] not in ids]
    # A bypass's automatic anti-link goes away with the last direct link to a speaker it was for.
    for l in removed:
        if l.get("blocked"):
            continue
        dst = cell_by_id(state, l["dst"])
        if dst is None or not dst.get("speaker"):
            continue
        still = any(x["src"] == l["src"] and not x.get("blocked") and
                    (cell_by_id(state, x["dst"]) or {}).get("speaker") for x in state["links"])
        if not still:
            state["links"] = [x for x in state["links"]
                              if not (x.get("anti") and x["src"] == l["src"] and x["dst"] == HUB_SPEAKER)]


def remove_cell(state: dict, cell_id: str) -> None:
    state["cells"] = [c for c in state["cells"] if c["id"] != cell_id]
    state["links"] = [l for l in state["links"] if cell_id not in (l["src"], l["dst"])]
    for c in state["cells"]:
        for ev in c.get("events", []):
            ev.get("outcomes", {}).pop(cell_id, None)


def remove_conduit(state: dict, cid) -> None:
    box = f"custom.{cid}"
    for c in [c for c in state["cells"] if c["box"] == box]:
        remove_cell(state, c["id"])
    hubs = {hub_custom(cid), hub_custom_mic(cid), ns_cell_id(box)}
    state["links"] = [l for l in state["links"] if l["src"] not in hubs and l["dst"] not in hubs]
    state["custom"]["conduits"] = [c for c in state["custom"]["conduits"] if c["id"] != cid]


def add_conduit(state: dict, name: str | None = None) -> dict:
    cid = state["custom"]["next_id"]
    state["custom"]["next_id"] += 1
    c = {"id": cid, "name": name or f"Custom Conduit {cid}", "enabled": True, "as_speaker": True,
         "as_microphone": False, "mic_noise_suppression": "none", "volume": 1.0, "muted": False,
         "eq": conduit_eq.default_eq(), "soundboard": False, "soundboard_volume": 1.0,
         "limiter": norm_limiter(None)}
    state["custom"]["conduits"].append(c)
    return c


def set_noise_suppression(state: dict, consumer_key: str, method: str) -> None:
    """Switch a box's processor.  For the main mic, links that read from the Virtual Mic move to
    the processor (and back), so whatever reached the mic keeps getting the same (denoised)
    signal -- same as the old list behaviour."""
    if consumer_key == "mic":
        old = state["mic"].get("noise_suppression", "none")
        state["mic"]["noise_suppression"] = method
        on_before, on_after = old in NOISE_SUPPRESSION_METHODS, method in NOISE_SUPPRESSION_METHODS
        if on_before != on_after:
            frm, to = (HUB_MIC, NS_MIC) if on_after else (NS_MIC, HUB_MIC)
            for l in state["links"]:
                if l["src"] == frm:
                    l["src"] = to
            if not on_after:
                state["links"] = [l for l in state["links"] if NS_MIC not in (l["src"], l["dst"])]
            _dedupe_links(state)
        return
    c = conduit_by_box(state, consumer_key)
    if c is not None:
        c["mic_noise_suppression"] = method
        if method not in NOISE_SUPPRESSION_METHODS:
            ns = ns_cell_id(consumer_key)
            state["links"] = [l for l in state["links"] if ns not in (l["src"], l["dst"])]


def _dedupe_links(state: dict) -> None:
    seen, out = set(), []
    for l in state["links"]:
        k = (l["src"], l["src_port"], l["dst"], l["dst_port"])
        if k not in seen:
            seen.add(k)
            out.append(l)
    state["links"] = out


def cell_label(state: dict, cell_id: str) -> str:
    if is_hub(cell_id):
        return hub_display_name(state, cell_id)
    c = cell_by_id(state, cell_id)
    return c["label"] if c else cell_id


# ---------------------------------------------------------------------------
# PipeWire graph
# ---------------------------------------------------------------------------

def pw_dump_text(log=print) -> "str | None":
    """The raw `pw-dump` JSON text (None when it failed)."""
    try:
        return subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=10, check=True).stdout
    except FileNotFoundError:
        log("conduit: pw-dump not found on PATH")
    except subprocess.CalledProcessError as e:
        log(f"conduit: pw-dump failed (exit {e.returncode}): {e.stderr.strip()}")
    except subprocess.SubprocessError as e:
        log(f"conduit: pw-dump error: {e}")
    return None


def pw_dump(log=print):
    try:
        out = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=10, check=True).stdout
        return json.loads(out)
    except FileNotFoundError:
        log("conduit: pw-dump not found on PATH")
    except subprocess.CalledProcessError as e:
        log(f"conduit: pw-dump failed (exit {e.returncode}): {e.stderr.strip()}")
    except (subprocess.SubprocessError, json.JSONDecodeError) as e:
        log(f"conduit: pw-dump error: {e}")
    return []


class Node:
    __slots__ = ("id", "name", "description", "app_name", "media_class", "client_id", "state",
                 "output_ports", "input_ports", "volume", "mute", "controls", "link_group")

    def __init__(self, id_, props, state="", params=None):
        self.volume = None            # wpctl-style (cubic) volume, when the dump carries it
        self.mute = None
        self.controls = None          # filter-chain controls {"eq_b1:Freq": 1000.0, ...}
        if params:
            self._read_props(params)
        self.id = id_
        self.name = props.get("node.name", "") or ""
        self.description = props.get("node.description", self.name) or self.name
        self.app_name = props.get("application.name")
        self.media_class = props.get("media.class", "") or ""
        self.client_id = props.get("client.id")
        # loopbacks / filter-chains / echo-cancel: the nodes of one module share a link group,
        # and audio entering one leaves through the other (invisible as a link)
        self.link_group = props.get("node.link-group") or None
        self.state = state or ""
        self.output_ports = []          # [(port_id, channel)]
        self.input_ports = []

    def _read_props(self, params):
        try:
            for pr in params.get("Props") or []:
                if not isinstance(pr, dict):
                    continue
                if isinstance(pr.get("mute"), bool):
                    self.mute = pr["mute"]
                cv = pr.get("channelVolumes")
                if isinstance(cv, list) and cv:
                    self.volume = max(float(v) for v in cv) ** (1.0 / 3.0)
                ctl = pr.get("params")
                if isinstance(ctl, list) and len(ctl) >= 2:
                    self.controls = {ctl[i]: ctl[i + 1] for i in range(0, len(ctl) - 1, 2)
                                     if isinstance(ctl[i], str) and isinstance(ctl[i + 1], (int, float))}
        except (TypeError, ValueError, AttributeError):
            pass

    @property
    def is_ours(self) -> bool:
        return self.name in OUR_FIXED_NAMES or self.name.startswith(OUR_PREFIXES)

    @property
    def display_label(self) -> str:
        return self.app_name or self.description

    @property
    def running(self) -> bool:
        return self.state == "running"

    def ports(self, side: str):
        return self.output_ports if side == "out" else self.input_ports


def build_graph(dump) -> dict:
    nodes = {}
    for obj in dump:
        if obj.get("type") == "PipeWire:Interface:Node":
            info = obj.get("info") or {}
            props = info.get("props") or {}
            name = props.get("node.name") or ""
            ours = name in OUR_FIXED_NAMES or name.startswith(OUR_PREFIXES)
            # volume / mute / controls: our nodes, and devices (volume memory)
            device = str(props.get("media.class", "")).startswith(("Audio/Sink", "Audio/Source"))
            nodes[obj["id"]] = Node(obj["id"], props, info.get("state") or "",
                                    info.get("params") if ours or device else None)
    for obj in dump:
        if obj.get("type") == "PipeWire:Interface:Port":
            info = obj.get("info") or {}
            props = info.get("props") or {}
            node = nodes.get(props.get("node.id"))
            if node is None:
                continue
            channel = props.get("audio.channel", "MONO")
            direction = info.get("direction") or props.get("port.direction") or ""
            if direction.startswith("out"):
                node.output_ports.append((obj["id"], channel))
            elif direction.startswith("in"):
                node.input_ports.append((obj["id"], channel))
    for node in nodes.values():
        node.output_ports.sort(key=lambda p: _CHANNEL_INDEX.get(p[1], 99))
        node.input_ports.sort(key=lambda p: _CHANNEL_INDEX.get(p[1], 99))
    return nodes


def current_links(dump) -> set:
    links = set()
    for obj in dump:
        if obj.get("type") == "PipeWire:Interface:Link":
            props = (obj.get("info") or {}).get("props") or {}
            o, i = props.get("link.output.port"), props.get("link.input.port")
            if o is not None and i is not None:
                links.add((o, i))
    return links


def default_devices(dump) -> dict:
    """{"sink": node name, "source": node name} from the default metadata, when present."""
    out = {}
    for obj in dump:
        if obj.get("type") != "PipeWire:Interface:Metadata":
            continue
        for entry in obj.get("metadata") or []:
            if not isinstance(entry, dict):
                continue
            key, value = entry.get("key"), entry.get("value")
            name = value.get("name") if isinstance(value, dict) else None
            if key == "default.audio.sink" and name:
                out["sink"] = name
            elif key == "default.audio.source" and name:
                out["source"] = name
    return out


def stream_targets(dump) -> dict:
    """{stream id: its "target.object"} -- where WirePlumber is told to play it (a node name,
    or an id as a string)."""
    out = {}
    for obj in dump:
        if obj.get("type") != "PipeWire:Interface:Metadata":
            continue
        for entry in obj.get("metadata") or []:
            if not isinstance(entry, dict) or entry.get("key") != "target.object":
                continue
            v, sid = entry.get("value"), entry.get("subject")
            if isinstance(v, dict):
                v = v.get("name") or v.get("value")
            if isinstance(v, str) and v.startswith("{"):
                try:
                    j = json.loads(v)
                    v = j.get("name") or j.get("value") if isinstance(j, dict) else v
                except ValueError:
                    pass
            if isinstance(sid, int) and v is not None:
                out[sid] = str(v)
    return out


class Snapshot:
    """One pw-dump, parsed.  ``Snapshot.empty()`` when PipeWire isn't reachable."""

    def __init__(self, dump):
        self.ok = bool(dump)
        self.nodes = build_graph(dump) if dump else {}
        self.links = current_links(dump) if dump else set()
        self.defaults = default_devices(dump) if dump else {}
        self.targets = stream_targets(dump) if dump else {}
        self.by_name = {n.name: n for n in self.nodes.values()}
        self.by_label = {}
        self.port_owner = {}
        self.port_channel = {}
        self.memo = {}                # per-snapshot cache for cell_nodes()
        for n in self.nodes.values():
            self.by_label.setdefault(n.display_label, []).append(n)
            for pid, ch in n.output_ports + n.input_ports:
                self.port_owner[pid] = n.id
                self.port_channel[pid] = ch

    def signature(self):
        """Changes exactly when something the GUI draws changes (nodes, ports, states, links)."""
        return (tuple(sorted((n.id, n.name, n.display_label, n.state == "running", len(n.input_ports),
                              len(n.output_ports)) for n in self.nodes.values())),
                frozenset(self.links))

    @classmethod
    def capture(cls, log=print) -> "Snapshot":
        return cls(pw_dump(log))

    @classmethod
    def empty(cls) -> "Snapshot":
        return cls([])


def is_producer(node: Node) -> bool:
    return not node.is_ours and len(node.output_ports) > 0


def is_consumer(node: Node) -> bool:
    return not node.is_ours and len(node.input_ports) > 0


def remembers_volume(state: dict, node: Node) -> bool:
    """Device volumes the daemon remembers and restores (what KDE Plasma's volume applet
    shows): real sinks / sources, plus Conduit's own devices while their Conduit volume is
    1.0 ("leave it alone") -- Plasma's slider for the default output is the Virtual Speaker's.
    Not app streams (WirePlumber restores those per app) or Conduit's internal nodes."""
    if not node.media_class.startswith(("Audio/Sink", "Audio/Source")):
        return False
    if not node.is_ours:
        return True
    hubs = {VIRTUAL_SPEAKER: state["speaker"], VIRTUAL_MIC: state["mic"]}
    hubs.update({custom_node_name(c["id"]): c for c in state["custom"]["conduits"]})
    hub = hubs.get(node.name)
    return hub is not None and float(hub.get("volume", 1.0)) == 1.0


def is_hardware_sink(node: Node) -> bool:
    return not node.is_ours and node.media_class == "Audio/Sink"


# ---------------------------------------------------------------------------
# auto-detect
# ---------------------------------------------------------------------------

_TRAILING_COUNTER_RE = re.compile(r'[\s\-_#(]*\d+\)?\s*$')


def strip_counter_suffix(label: str) -> str:
    return _TRAILING_COUNTER_RE.sub('', label).strip()


def expand_auto_detect(label: str, auto_detect: dict, nodes: dict, predicate) -> set:
    """The labels ONE cell covers: its own, plus live siblings its strategies sweep in."""
    result = {label}
    ad = auto_detect or DEFAULT_AUTO_DETECT
    if not (ad.get("prefix") or ad.get("keyword") or ad.get("same_app")):
        return result
    candidates = [n for n in nodes.values() if predicate(n)]
    if ad.get("prefix"):
        seed = strip_counter_suffix(label)
        result |= {n.display_label for n in candidates if strip_counter_suffix(n.display_label) == seed}
    kw = (ad.get("keyword_text") or "").strip().lower()
    if ad.get("keyword") and kw:
        result |= {n.display_label for n in candidates if kw in n.display_label.lower()}
    if ad.get("same_app"):
        seeds = {n.client_id for n in candidates if n.display_label == label and n.client_id is not None}
        if seeds:
            result |= {n.display_label for n in candidates if n.client_id in seeds}
    anti = [t.strip().lower() for t in (ad.get("anti_keyword_text") or "").split(",") if t.strip()]
    if ad.get("anti") and anti:
        result = {x for x in result if x == label or not any(t in x.lower() for t in anti)}
    return result


def _prefer_for_side(cands: list, side: str) -> list:
    """A device's sink and source often share one description ("... Analog Stereo"): for the
    output side prefer real sources over a sink's monitor, for the input side prefer sinks."""
    if len(cands) < 2:
        return cands
    if side == "out":
        pref = [n for n in cands if not n.media_class.endswith("Sink")]
    else:
        pref = [n for n in cands if not n.media_class.startswith("Audio/Source")]
    return pref or cands


def cell_nodes(state: dict, cell_id: str, side: str, snap: Snapshot) -> list:
    """Live nodes a cell stands for on one side ("out" = its output ports, "in" = its inputs)."""
    if is_hub(cell_id):
        n = hub_node(state, cell_id, side, snap)
        return [n] if n is not None else []
    cell = cell_by_id(state, cell_id)
    if cell is None:
        return []
    ad = cell.get("auto_detect") or DEFAULT_AUTO_DETECT
    key = (cell["label"], side, ad.get("prefix"), ad.get("keyword"), ad.get("keyword_text"),
           ad.get("same_app"), ad.get("anti"), ad.get("anti_keyword_text"))
    cached = snap.memo.get(key)
    if cached is not None:
        return cached
    pred = is_producer if side == "out" else is_consumer
    labels = expand_auto_detect(cell["label"], ad, snap.nodes, pred)
    out = []
    for label in sorted(labels):
        cands = [n for n in snap.by_label.get(label, ()) if pred(n)]
        out.extend(_prefer_for_side(cands, side))
    snap.memo[key] = out
    return out


def cell_all_nodes(state: dict, cell_id: str, snap: Snapshot) -> list:
    """Every live node a cell matches, either side (for blocks, events, closed / inactive)."""
    seen, out = set(), []
    for side in ("out", "in"):
        for n in cell_nodes(state, cell_id, side, snap):
            if n.id not in seen:
                seen.add(n.id)
                out.append(n)
    if not out and not is_hub(cell_id):
        cell = cell_by_id(state, cell_id)
        if cell:   # a node with no ports at all (yet) still "exists"
            out = [n for n in snap.nodes.values() if not n.is_ours and n.display_label == cell["label"]]
    return out


# --- loudness limiter --------------------------------------------------------------------------
# A lookahead peak limiter on anything: a box (after its equaliser) or one app / device (spliced
# between it and its links -- on what it plays, or for an output, on what goes into it).  A
# "target" is a box name or a cell id.
#   - what you *hear* (everything but the mic side): the ceiling is in estimated dB SPL; the
#     daemon turns it into a level in dBFS from the volume and calibration (the Headphone Level
#     widget's, conduit_hearing.py) of each output the audio ends up in, and follows the volume
#   - the mic side (the mic box and its apps / devices): what others hear, so a plain digital
#     peak ceiling in dBFS (keeps shouting from blowing out a call)
LIMITER_MIN_DB, LIMITER_MAX_DB, LIMITER_DEFAULT_DB = 60.0, 110.0, 85.0
LIMITER_PRESETS = (75.0, 80.0, 85.0, 90.0, 95.0, 100.0)
LIMITER_PEAK_MIN, LIMITER_PEAK_MAX, LIMITER_PEAK_DEFAULT = -40.0, 0.0, -6.0
LIMITER_PEAK_PRESETS = (-1.0, -3.0, -6.0, -10.0, -15.0, -20.0)
# "elastic": instead of a hard ceiling, a compressor at the level -- quieter audio untouched,
# above it every extra dB comes out as 1/ratio dB, so louder stays louder but not by much
# (2:1 at 85 dB: 95 -> 90, 105 -> 95, 115 -> 100)
LIMITER_STYLES = ("hard", "elastic")
LIMITER_RATIO_MIN, LIMITER_RATIO_MAX, LIMITER_RATIO_DEFAULT = 1.2, 10.0, 2.0
LIMITER_RATIOS = ((1.5, "Gentle"), (2.0, "Medium"), (3.0, "Firm"), (4.0, "Strong"))


def _num(v, default):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def norm_limiter(v) -> dict:
    v = v if isinstance(v, dict) else {}
    return {"enabled": bool(v.get("enabled", False)),
            "db": max(LIMITER_MIN_DB, min(LIMITER_MAX_DB, _num(v.get("db"), LIMITER_DEFAULT_DB))),
            "peak": max(LIMITER_PEAK_MIN, min(LIMITER_PEAK_MAX, _num(v.get("peak"), LIMITER_PEAK_DEFAULT))),
            "style": v.get("style") if v.get("style") in LIMITER_STYLES else "hard",
            "ratio": round(max(LIMITER_RATIO_MIN, min(LIMITER_RATIO_MAX,
                                                       _num(v.get("ratio"), LIMITER_RATIO_DEFAULT))), 2),
            "exclude": _norm_exclude(v.get("exclude"))}


def _norm_exclude(v) -> list:
    """What a limit leaves alone: cell / hub ids (something in Conduit) or "app:<name>"."""
    out = []
    for k in v if isinstance(v, list) else []:
        if isinstance(k, str) and k and k not in out:
            out.append(k)
    return out[:64]


def app_exclude_key(node) -> str:
    return "app:" + strip_counter_suffix(node.display_label)


def exclude_key_label(state: dict, key: str) -> str:
    return key[4:] if key.startswith("app:") else cell_label(state, key)


def limiter_excluded(state: dict, target: str, key: str) -> bool:
    return key in limiter_settings(state, target)["exclude"]


def set_limiter_excluded(state: dict, target: str, key: str, excluded: bool) -> None:
    holder = _limiter_holder(state, target)
    if holder is None or not limiter_supported(target):
        return
    lim = norm_limiter(holder.get("limiter"))
    same = {key}
    c = None if key.startswith("app:") or is_hub(key) else cell_by_id(state, key)
    if c is not None:                  # the app by name, and its cells in other boxes, go with it
        same.add("app:" + strip_counter_suffix(c["label"]))
        same |= {x["id"] for x in state["cells"] if x["label"] == c["label"]}
    ex = [k for k in lim["exclude"] if k not in same] + ([key] if excluded else [])
    lim["exclude"] = _norm_exclude(ex)
    holder["limiter"] = lim


def limiter_excluded_nodes(state: dict, target: str, snap: "Snapshot") -> set:
    """Node ids of what a target's limit leaves alone."""
    keys = limiter_settings(state, target)["exclude"] if limiter_on(state, target) else []
    ids = set()
    for k in keys:
        if k.startswith("app:"):
            name = k[4:]
            ids |= {n.id for n in snap.nodes.values()
                    if not n.is_ours and strip_counter_suffix(n.display_label) == name}
        elif is_hub(k) or cell_by_id(state, k) is not None:
            ids |= {n.id for n in cell_nodes(state, k, "out", snap)}
    for k in excluded_ids(state, target) if keys else ():  # an app's cell: every stream of that app
        c = cell_by_id(state, k)
        if c is not None:
            name = strip_counter_suffix(c["label"])
            ids |= {n.id for n in snap.nodes.values() if not n.is_ours and n.output_ports
                    and strip_counter_suffix(n.display_label) == name}
    return ids


def limiter_feeds(state: dict, target: str, plan: "Plan") -> list:
    """[(key, label, excluded)] -- what goes into a target's limit (or would, but is excluded):
    the things you can leave out of it.  Excluded ones that aren't playing are listed too."""
    ex = limiter_settings(state, target)["exclude"]
    ex_ids = excluded_ids(state, target)
    cell_names = {}                    # an app listed by its cell isn't listed again by name
    for key, _label in plan.limit_feeds.get(target, []):
        c = None if key.startswith("app:") or is_hub(key) else cell_by_id(state, key)
        if c is not None:
            cell_names.setdefault(strip_counter_suffix(c["label"]), key)
    out, seen = [], set()
    for key, label in plan.limit_feeds.get(target, []):
        if key.startswith("app:") and key[4:] in cell_names:
            continue
        if key not in seen:
            seen.add(key)
            out.append((key, label, key in ex or key in ex_ids))
    for key in ex:
        if key not in seen and not (key.startswith("app:") and key[4:] in cell_names):
            out.append((key, exclude_key_label(state, key), True))
    return out


def _limiter_holder(state: dict, target: str):
    """The dict a target's "limiter" lives in: its hub's, or the cell's."""
    if target in all_boxes(state):
        return hub_config(state, target) or None
    return cell_by_id(state, target)


def limiter_supported(target: str, state: dict | None = None) -> bool:
    """Every box and every app / device; not the hub stand-ins or noise suppression cells
    (their box's limiter covers them)."""
    if is_hub(target) or target.startswith("ns:"):
        return False
    return state is None or _limiter_holder(state, target) is not None


def limiter_mode(state: dict, target: str) -> str:
    """'peak' (dBFS) on the mic side, 'spl' (estimated dB SPL) for everything you hear."""
    if target == "mic":
        return "peak"
    cell = cell_by_id(state, target) if target not in all_boxes(state) else None
    return "peak" if cell is not None and cell.get("box") == "mic" else "spl"


def limiter_settings(state: dict, target: str) -> dict:
    holder = _limiter_holder(state, target)
    return norm_limiter((holder or {}).get("limiter"))


def limiter_on(state: dict, target: str) -> bool:
    return limiter_supported(target) and _limiter_holder(state, target) is not None \
        and limiter_settings(state, target)["enabled"]


def limiter_level(state: dict, target: str) -> float:
    """The level set: dB SPL ('spl') or dBFS ('peak')."""
    lim = limiter_settings(state, target)
    return lim["peak"] if limiter_mode(state, target) == "peak" else lim["db"]


def limiter_label(state: dict, target: str) -> str:
    v = limiter_level(state, target)
    lab = f"{v:g} dBFS" if limiter_mode(state, target) == "peak" else f"{v:g} dB"
    lim = limiter_settings(state, target)
    return lab + (f" ~{lim['ratio']:g}:1" if lim["style"] == "elastic" else "")


def elastic_out(level: float, ratio: float, x: float) -> float:
    """What a sound at `x` comes out at with an elastic limit at `level`, `ratio`:1."""
    return x if x <= level else level + (x - level) / ratio


def elastic_examples(level: float, ratio: float, unit: str = "dB") -> str:
    """'95 -> 90 · 105 -> 95 · 115 -> 100' for the panel / menus."""
    return " · ".join(f"{level + d:g} → {round(elastic_out(level, ratio, level + d), 1):g}"
                      for d in (10, 20, 30)) + f" {unit}"


def set_limiter(state: dict, target: str, enabled=None, db=None, peak=None, level=None, style=None,
                ratio=None) -> None:
    """`level` sets whichever the target uses (dB SPL or dBFS peak)."""
    holder = _limiter_holder(state, target)
    if holder is None or not limiter_supported(target):
        return
    if level is not None:
        if limiter_mode(state, target) == "peak":
            peak = level
        else:
            db = level
    lim = norm_limiter(holder.get("limiter"))
    if enabled is not None:
        lim["enabled"] = bool(enabled)
    if db is not None:
        lim["db"] = norm_limiter({"db": float(db)})["db"]
    if peak is not None:
        lim["peak"] = norm_limiter({"peak": float(peak)})["peak"]
    if style is not None:
        lim["style"] = norm_limiter({"style": style})["style"]
    if ratio is not None:
        lim["ratio"] = norm_limiter({"ratio": float(ratio)})["ratio"]
    holder["limiter"] = lim


def limiter_targets(state: dict) -> list:
    """Every target with its limiter on: boxes first, then apps / devices."""
    return ([b for b in all_boxes(state) if limiter_on(state, b)]
            + [c["id"] for c in state["cells"] if limiter_on(state, c["id"])])


def limiter_names(target: str):
    safe = "".join(ch if ch.isalnum() else "_" for ch in target)
    return f"{LIMITER_NODE_PREFIX}{safe}_in", f"{LIMITER_NODE_PREFIX}{safe}_out"


def limiter_nodes(state: dict, target: str, snap: Snapshot):
    """(in node, out node) of a target's running limiter, or (None, None)."""
    if not limiter_on(state, target):
        return None, None
    a, b = limiter_names(target)
    return snap.by_name.get(a), snap.by_name.get(b)


def cell_limiter_side(state: dict, cell_id: str, snap: "Snapshot | None" = None) -> str:
    """Where an app / device's limiter sits: an output device (a sink: your speakers,
    headphones) limits what goes *into* it ("in") -- even when something also records from it
    (Afterglow, a listen link), which used to put the limiter on that recording copy instead;
    an app or input limits what it plays ("out")."""
    cell = cell_by_id(state, cell_id)
    if cell is not None and cell.get("speaker"):
        return "in"
    if snap is not None:
        nodes = cell_nodes(state, cell_id, "in", snap)
        if any(n.media_class.startswith("Audio/Sink") for n in nodes):
            return "in"
    feeds = any(l["src"] == cell_id for l in state["links"])
    fed = any(l["dst"] == cell_id for l in state["links"])
    return "in" if fed and not feeds else ("out" if feeds else "in")


def hub_base_node(state: dict, box: str, snap: Snapshot):
    """The virtual device itself: conduit_virtual_speaker / _mic / conduit_custom_<id>."""
    if box == "speaker":
        return snap.by_name.get(VIRTUAL_SPEAKER)
    if box == "mic":
        return snap.by_name.get(VIRTUAL_MIC)
    c = conduit_by_box(state, box)
    return snap.by_name.get(custom_node_name(c["id"])) if c else None


def eq_nodes(state: dict, box: str, snap: Snapshot):
    """(in node, out node) of a box's running equaliser, or (None, None)."""
    if not eq_enabled(state, box):
        return None, None
    ein, eout = (snap.by_name.get(n) for n in conduit_eq.node_names(box))
    if ein is None or eout is None:
        return None, None            # helper not up (yet): the hub is used un-equalised
    return ein, eout


def hub_out_node(state: dict, box: str, snap: Snapshot):
    """Where a hub's audio comes out: its loudness limiter's output, else its equaliser's,
    when they're running."""
    lin, lout = limiter_nodes(state, box, snap)
    if lin is not None and lout is not None:
        return lout
    _ein, eout = eq_nodes(state, box, snap)
    return eout if eout is not None else hub_base_node(state, box, snap)


def hub_node(state: dict, cell_id: str, side: str, snap: Snapshot):
    box = box_of_hub(cell_id)
    if cell_id.startswith("ns:"):
        method = ns_method(state, box)
        if method in NOISE_SUPPRESSION_METHODS:
            in_name, out_name = noise_processor_names(box, method)
            n = snap.by_name.get(out_name if side == "out" else in_name)
            if n is not None:
                return n
        # processor off / not up yet: behave like the hub it hangs off
        return hub_node(state, HUB_MIC if box == "mic" else hub_custom_mic(box.split(".")[1]), side, snap)
    if cell_id.endswith(".mic"):
        c = conduit_by_box(state, box)
        return snap.by_name.get(custom_mic_node_name(c["id"])) if c and c.get("as_microphone") else None
    return hub_out_node(state, box, snap) if side == "out" else hub_base_node(state, box, snap)


# ---------------------------------------------------------------------------
# port resolution
# ---------------------------------------------------------------------------

def channel_index(channel: str, fallback_list=None) -> int:
    if channel in _CHANNEL_INDEX:
        return _CHANNEL_INDEX[channel]
    if fallback_list and channel in fallback_list:
        return fallback_list.index(channel)
    m = re.search(r"(\d+)$", channel)
    return int(m.group(1)) if m else 0


def pick_ports(ports: list, channel: str) -> list:
    """Port ids on one side of a node for a stored channel name ("*" = all)."""
    if not ports:
        return []
    if channel == "*":
        return [p for p, _ in ports]
    for pid, ch in ports:
        if ch == channel:
            return [pid]
    if len(ports) == 1:
        return [ports[0][0]]
    idx = channel_index(channel)
    return [ports[idx][0]] if idx < len(ports) else []


def pair_ports(src_ports: list, dst_ports: list) -> list:
    """Channel-matched pairs, positional fallback (the old stereo behaviour)."""
    s = {c: p for p, c in src_ports}
    d = {c: p for p, c in dst_ports}
    common = [c for c in s if c in d]
    if common:
        return [(s[c], d[c]) for c in common]
    if len(src_ports) == 1:
        return [(src_ports[0][0], p) for p, _ in dst_ports]
    if len(dst_ports) == 1:
        return [(p, dst_ports[0][0]) for p, _ in src_ports]
    return list(zip((p for p, _ in src_ports), (p for p, _ in dst_ports)))


def port_pairs(src_node: Node, src_port: str, dst_node: Node, dst_port: str) -> list:
    sp, dp = src_node.output_ports, dst_node.input_ports
    if src_port == "*" and dst_port == "*":
        return pair_ports(sp, dp)
    return [(a, b) for a in pick_ports(sp, src_port) for b in pick_ports(dp, dst_port)]


# ---------------------------------------------------------------------------
# the plan: config + live graph -> concrete links
# ---------------------------------------------------------------------------

def effective_volume(state: dict, link: dict) -> float:
    v = _valid_float(link.get("volume"))
    for end in (link["src"], link["dst"]):
        if not is_hub(end):
            c = cell_by_id(state, end)
            if c:
                v *= _valid_float(c.get("volume"))
    return round(v, 6)


def link_active(state: dict, link: dict) -> bool:
    """Configured, unblocked, both ends exist in config and neither end is blocked / disabled."""
    if link.get("blocked"):
        return False
    for h in link.get("via", ()):                # a reroute around conduits: they still gate it
        if not hub_enabled(state, h) or hub_muted(state, h):
            return False
    for end in (link["src"], link["dst"]):
        if is_hub(end):
            if not hub_enabled(state, end):
                return False
            if end.endswith(".mic"):
                c = conduit_by_box(state, box_of_hub(end))
                if not (c and c.get("as_microphone")):
                    return False
        else:
            c = cell_by_id(state, end)
            if c is None or c.get("blocked"):
                return False
    return True


def hub_settings(state: dict, hub: str):
    box = box_of_hub(hub)
    return state.get(box) if box in ("speaker", "mic") else conduit_by_box(state, box)


def hub_muted(state: dict, hub: str) -> bool:
    return bool((hub_settings(state, hub) or {}).get("muted"))


def _flows_through(hub: str) -> bool:
    return hub.startswith("hub:") and not hub.endswith(".mic")


def routing_links(state: dict) -> list:
    """state["links"] as actually routed.  Something left out of an output's limit that reaches
    it through conduits (an app in the Headphones conduit, linked on to limited speakers) can't
    be pulled out of their mix, so it skips them: its link into the first conduit is replaced by
    direct links to wherever those conduits lead, volumes multiplied, still gated by the
    conduits' on / mute ("via")."""
    links = state["links"]
    excl = {}
    for c in state["cells"]:
        lim = c.get("limiter")
        if isinstance(lim, dict) and lim.get("enabled"):
            keys = excluded_ids(state, c["id"])
            if keys:
                excl[c["id"]] = keys
    if not excl:
        return links
    outs = {}
    for l in links:
        if not l.get("blocked"):
            outs.setdefault(l["src"], []).append(l)

    def ends(hub, vol, via, seen):
        """[(final link, volume so far, hubs passed)] -- where a conduit's audio ends up."""
        out = []
        for l in outs.get(hub, []):
            v = vol * _valid_float(l.get("volume"))
            if _flows_through(l["dst"]):
                if l["dst"] not in seen:
                    hv = _valid_float((hub_settings(state, l["dst"]) or {}).get("volume"))
                    out += ends(l["dst"], v * hv, via + [l["dst"]], seen | {l["dst"]})
            else:
                out.append((l, v, via))
        return out

    drop, extra = set(), []
    for dev, keys in excl.items():
        for src in keys:
            for l1 in outs.get(src, []):
                hub = l1["dst"]
                if l1["id"] in drop or not _flows_through(hub):
                    continue
                hv = _valid_float((hub_settings(state, hub) or {}).get("volume"))
                found = ends(hub, _valid_float(l1.get("volume")) * hv, [hub], {hub, src})
                if not any(e["dst"] == dev for e, _v, _via in found):
                    continue
                drop.add(l1["id"])
                for e, v, via in found:
                    if e["dst"] == src:
                        continue
                    lid = f"{l1['id']}>{e['id']}"
                    extra.append({"id": lid, "src": src, "src_port": l1["src_port"],
                                  "dst": e["dst"], "dst_port": e["dst_port"], "volume": round(v, 6),
                                  "blocked": False, "anti": False, "color": None,
                                  "via": via, "reroute_of": l1["id"],
                                  # each conduit's equaliser it skips: its own copy, in order
                                  "eq_copies": [(eq_copy_key(box_of_hub(h), lid), box_of_hub(h))
                                                for h in via if eq_enabled(state, box_of_hub(h))]})
    return [l for l in links if l["id"] not in drop] + extra


def eq_copy_key(box: str, link_id: str) -> str:
    return f"{box}__x{hashlib.md5(link_id.encode()).hexdigest()[:8]}"


def eq_copies(state: dict) -> dict:
    """{copy key: box} -- equaliser copies for what's taken out of a conduit's mix (excluded from
    a limit): it skips the conduit, not its EQ."""
    out = {}
    for l in routing_links(state):
        if link_active(state, l):
            for key, box in l.get("eq_copies", ()):
                out[key] = box
    return out


def gain_specs(state: dict) -> dict:
    """{gain node name: (volume, stereo?)} for every active link that needs its own gain stage.
    Computed from config alone, so the daemon can create them before routing through them."""
    specs = {}
    for l in routing_links(state):
        if not link_active(state, l):
            continue
        v = effective_volume(state, l)
        if v != 1.0:
            specs[gain_node_name(l["id"])] = (v, l["src_port"] == "*" and l["dst_port"] == "*")
    return specs


class Plan:
    def __init__(self):
        self.desired = set()          # {(out_port, in_port)} Conduit wants
        self.managed_pairs = set()    # {(node_id, node_id)} whose other links may be pruned
        self.forbidden = set()        # {(out_port, in_port)} blocked links -- always removed
        self.blocked_nodes = set()    # node ids of blocked cells -- every link removed
        self.link_paths = {}          # link id -> [(out_port, in_port)] it expects (GUI liveness)
        self.internal = set()         # {(out_port, in_port)} hub plumbing (ns splice, mic taps)
        self.mic_default = None       # node the system default source should be
        self.gain_nodes = set()       # node ids of our gain nodes
        self.loops = set()            # link ids not made: they would close a feedback loop
        self.redirects = {}           # app stream id -> (retarget to, was playing to, the limiter in name
                                      #   it's for, put it back when that limiter goes)
        self.active_limiters = set()  # names of the limiter inputs this plan uses
        self.limit_feeds = {}         # limit target -> [(exclude key, label)] of what feeds it
        self.unredirects = set()      # app stream ids to send back (excluded from a limit)
        self.routing = None           # the links as routed (see routing_links)


def _capture_into_limiter(plan, snap, device, lin, lout, target=None, excluded=frozenset()):
    """A limit on an output device covers everything going into it -- with every sound taking
    exactly ONE way there.  (Two ways with different delays -- the limiter looks 5 ms ahead --
    comb-filter: a hollow, "airy" sound, like an uneven EQ.)  Runs after the configured links.

      - Conduit's own nodes: their links are planned elsewhere; a leftover one (the Virtual
        Speaker's old direct link from before a limiter) is removed, not captured.  The GUI's
        listen / meter / soundboard nodes are left alone.
      - an app that already plays into one of Conduit's nodes that gets here anyway (e.g.
        Spotify -> Virtual Speaker) and that WirePlumber *also* sends straight here: that direct
        link is a second copy -- removed, and WirePlumber pointed where the app already goes, so
        it stops re-making it
      - any other app straight into the device: moved onto the limiter's input (same channel),
        and WirePlumber pointed at the limiter
      - anything `excluded` (the limit's exclude list) keeps -- or gets back -- its own way
        straight into the device"""
    pt = snap.port_owner
    chan = {pid: ch for pid, ch in device.input_ports}
    into = {ch: pid for pid, ch in lin.input_ports}
    plan.active_limiters.add(lin.name)
    feeds = plan.limit_feeds.setdefault(target, []) if target is not None else []
    if excluded:
        dev_port = {ch: pid for pid, ch in device.input_ports}
        dev_first = next(iter(dev_port.values()), None)
        lin_chan = {pid: ch for pid, ch in lin.input_ports}
        for o, i in snap.links:
            src = pt.get(o)
            if src not in excluded:
                continue
            if i in chan:                            # already straight in: keep it
                plan.desired.add((o, i))
            elif i in lin_chan and dev_first is not None:   # was moved onto the limiter: back out
                ch = lin_chan[i]
                plan.desired.add((o, dev_port.get(ch) or dev_port.get("MONO") or dev_first))
                plan.managed_pairs.add((src, lin.id))
                plan.unredirects.add(src)
            else:
                continue
            n = snap.nodes.get(src)
            if n is not None and not n.is_ours:
                feeds.append((app_exclude_key(n), strip_counter_suffix(n.display_label)))
    lin_ports = {pid for pid, _ch in lin.input_ports}
    for o, i in snap.links:                      # apps already playing into the limiter
        src = pt.get(o)
        n = snap.nodes.get(src)
        if i in lin_ports and n is not None and not n.is_ours and src not in excluded:
            feeds.append((app_exclude_key(n), strip_counter_suffix(n.display_label)))
    if not into:
        return
    first = next(iter(into.values()))
    # where each node plays besides here: Conduit's plan and the live graph
    nxt = {}
    for o, i in list(plan.desired) + list(snap.links):
        nxt.setdefault(pt.get(o), set()).add(pt.get(i))
    for n_ in snap.nodes.values():               # a filter's inside: its input -> its output
        if n_.is_ours and n_.name.endswith("_in"):
            out_ = snap.by_name.get(n_.name[:-3] + "_out")
            if out_ is not None:
                nxt.setdefault(n_.id, set()).add(out_.id)

    def reaches_device(start):
        """Does audio entering `start` (one of Conduit's nodes) get to this device anyway?"""
        seen, todo = set(), [start]
        while todo and len(seen) < 64:
            x = todo.pop()
            if x in seen:
                continue
            seen.add(x)
            for y in nxt.get(x, ()):
                if y == device.id:
                    return True
                y_ = snap.nodes.get(y)
                if y_ is not None and y_.is_ours:
                    todo.append(y)
        return False
    routed = {}                      # node -> the Conduit node it already plays into that reaches here
    for src_ in {pt.get(o) for o, i in snap.links if i in chan}:
        for d_ in sorted(x for x in nxt.get(src_, ()) if x not in (device.id, lin.id)):
            n_ = snap.nodes.get(d_)
            if n_ is not None and n_.is_ours and not n_.name.startswith(GUI_PREFIXES) and reaches_device(d_):
                routed[src_] = d_
                break

    def conduit_target(src):
        d_ = routed.get(src)
        for _ in range(4):           # through per-link gain nodes to where it really goes
            n_ = snap.nodes.get(d_)
            if n_ is None or not n_.name.startswith(GAIN_NODE_PREFIX):
                break
            d_ = next(iter(sorted(nxt.get(d_, ()))), d_)
        n_ = snap.nodes.get(d_)
        return n_.name if n_ is not None else None
    for o, i in snap.links:
        if i not in chan:
            continue
        src = pt.get(o)
        n = snap.nodes.get(src)
        if n is None or src in (lout.id, lin.id) or src in plan.blocked_nodes or src in excluded:
            continue
        if n.is_ours:
            if not n.name.startswith(GUI_PREFIXES):
                plan.managed_pairs.add((src, device.id))      # a leftover: removed
            continue
        plan.managed_pairs.add((src, device.id))
        stream = n.media_class.startswith("Stream/Output")
        if src not in routed:
            feeds.append((app_exclude_key(n), strip_counter_suffix(n.display_label)))
        if src in routed:
            target = conduit_target(src)
            if stream and target:
                plan.redirects[src] = (target, device.name, lin.name, False)
            continue
        plan.desired.add((o, into.get(chan[i]) or into.get("FL" if chan[i] in ("MONO", "FC") else chan[i]) or first))
        if stream:
            plan.redirects[src] = (lin.name, device.name, lin.name, True)


def compute_plan(state: dict, snap: Snapshot) -> Plan:
    plan = Plan()
    if not snap.ok:
        return plan
    gains = gain_specs(state)
    plan.gain_nodes = {n.id for n in snap.nodes.values() if n.name.startswith(GAIN_NODE_PREFIX)}

    for c in state["cells"]:
        if c.get("blocked"):
            plan.blocked_nodes |= {n.id for n in cell_all_nodes(state, c["id"], snap)}

    def add_internal(src, dst):
        if src is None or dst is None:
            return
        for pair in pair_ports(src.output_ports, dst.input_ports):
            plan.desired.add(pair)
            plan.internal.add(pair)
        plan.managed_pairs.add((src.id, dst.id))

    # -- hub plumbing: base -> [equaliser] -> [noise suppression] -> (mic tap)
    hub_limits = []                  # the Virtual Speaker's limiter (Reduce Loud Audio), if on
    captures = []                    # (device, limiter in, limiter out): after the configured links
    for box in all_boxes(state):
        base = hub_base_node(state, box, snap)
        if base is None:
            continue
        out = base
        ein, eout = eq_nodes(state, box, snap)
        if ein is not None:
            add_internal(base, ein)
            out = eout
        lin, lout = limiter_nodes(state, box, snap)
        if lin is not None and lout is not None:
            add_internal(out, lin)
            out = lout
            if box == "speaker":
                hub_limits.append((lin, lout))
        if box == "mic":
            plan.mic_default = out
        ns_out = None
        m = ns_method(state, box)
        if m in NOISE_SUPPRESSION_METHODS:
            pin, pout = (snap.by_name.get(n) for n in noise_processor_names(box, m))
            if box == "mic":
                add_internal(out, pin)
                if pout is not None:
                    plan.mic_default = pout
            elif pin is not None and pout is not None:
                add_internal(out, pin)
                ns_out = pout
        c = conduit_by_box(state, box)
        if c and c.get("as_microphone"):
            add_internal(ns_out or out, snap.by_name.get(custom_mic_node_name(c["id"])))

    # -- Reduce Loud Audio (the Virtual Speaker's limit) covers everything you hear: apps that
    # WirePlumber sent straight to one of its outputs go through it too (unless that output has
    # its own limit, which then covers it)
    for lin, lout in hub_limits:
        for l in state["links"]:
            if l["src"] != HUB_SPEAKER or limiter_on(state, l["dst"]):
                continue
            for n in cell_nodes(state, l["dst"], "in", snap):
                if n.media_class.startswith("Audio/Sink") and not n.is_ours and n.id not in plan.blocked_nodes:
                    captures.append((n, lin, lout, "speaker"))

    excl_memo = {}

    def excluded_for(target):
        if target not in excl_memo:
            excl_memo[target] = frozenset(limiter_excluded_nodes(state, target, snap))
        return excl_memo[target]

    # -- per app / device limiters: spliced between the cell and its links
    cell_limits = {}                 # cell id -> (side, limiter in, limiter out, the cell's nodes)
    for c in state["cells"]:
        lin, lout = limiter_nodes(state, c["id"], snap)
        if lin is None or lout is None:
            continue
        side = cell_limiter_side(state, c["id"], snap)
        nodes = [n for n in cell_nodes(state, c["id"], side, snap) if n.id not in plan.blocked_nodes]
        cell_limits[c["id"]] = (side, lin, lout, nodes)
        for n in nodes:
            if side == "out":
                add_internal(n, lin)            # what it plays -> the limiter -> its links
            else:
                add_internal(lout, n)           # its links -> the limiter -> the output
                captures.append((n, lin, lout, c["id"]))

    # -- configured links (with what limits exclude rerouted around conduits)
    plan.routing = routing_links(state)
    for target in cell_limits:
        if cell_limits[target][0] == "in":
            plan.limit_feeds.setdefault(target, []).extend(upstream_of(state, target))
    for l in plan.routing:
        srcs = [n for n in cell_nodes(state, l["src"], "out", snap) if n.id not in plan.blocked_nodes]
        dsts = [n for n in cell_nodes(state, l["dst"], "in", snap) if n.id not in plan.blocked_nodes]
        bypass = []                  # direct links a limiter replaced (WirePlumber may re-make them)
        if l.get("eq_copies") and srcs and link_active(state, l):
            chain = [tuple(snap.by_name.get(n) for n in conduit_eq.node_names(k)) for k, _b in l["eq_copies"]]
            if any(a is None or b is None for a, b in chain):
                plan.link_paths[l["id"]] = []      # its equalisers aren't up yet: next cycle
                continue
            for s in srcs:                         # app -> EQ copy -> EQ copy ... -> on its way
                add_internal(s, chain[0][0])
                for d in dsts:
                    plan.managed_pairs.add((s.id, d.id))
            for (_a, b), (c, _d) in zip(chain, chain[1:]):
                add_internal(b, c)
            srcs = [chain[-1][1]]
        lim = cell_limits.get(l["src"])
        if lim is not None and lim[0] == "out":
            bypass += [(s, d) for s in srcs for d in dsts]
            srcs = [lim[2]]
        lim = cell_limits.get(l["dst"])
        if lim is not None and lim[0] == "in":
            plan.limit_feeds.setdefault(l["dst"], []).append((l["src"], cell_label(state, l["src"])))
            ex = excluded_for(l["dst"])
            if l["src"] in excluded_ids(state, l["dst"]) or (srcs and all(s.id in ex for s in srcs)):
                for s in srcs:                  # left out of the limit: straight in, as before
                    plan.managed_pairs.add((s.id, lim[1].id))
            else:
                bypass += [(s, d) for s in srcs for d in dsts]
                dsts = [lim[1]]
        for s, d in bypass:
            if s.id != d.id:
                plan.managed_pairs.add((s.id, d.id))
        if l.get("blocked"):
            for s in srcs:
                for d in dsts:
                    if s.id != d.id:
                        plan.forbidden.update(port_pairs(s, l["src_port"], d, l["dst_port"]))
            continue
        if not link_active(state, l):
            continue
        path = []
        gname = gain_node_name(l["id"])
        if gname in gains:
            g = snap.by_name.get(gname)
            if g is None:
                plan.link_paths[l["id"]] = []      # gain node not up yet: next cycle
                continue
            stereo = gains[gname][1]
            for s in srcs:
                pairs = (pair_ports(s.output_ports, g.input_ports) if stereo else
                         [(a, b) for a in pick_ports(s.output_ports, l["src_port"]) for b in pick_ports(g.input_ports, "*")])
                path += pairs
                if pairs:
                    plan.managed_pairs.add((s.id, g.id))
            for d in dsts:
                pairs = (pair_ports(g.output_ports, d.input_ports) if stereo else
                         [(a, b) for a in pick_ports(g.output_ports, "*") for b in pick_ports(d.input_ports, l["dst_port"])])
                path += pairs
                if pairs:
                    plan.managed_pairs.add((g.id, d.id))
            # The direct src -> dst pair is managed too: WirePlumber links a stream straight to
            # its default sink on its own, and left alone that link plays the ungained signal
            # next to the gained one (audio doubled up).
            for s in srcs:
                for d in dsts:
                    if s.id != d.id:
                        plan.managed_pairs.add((s.id, d.id))
        else:
            for s in srcs:
                for d in dsts:
                    if s.id == d.id:
                        continue
                    pairs = port_pairs(s, l["src_port"], d, l["dst_port"])
                    path += pairs
                    if pairs:
                        plan.managed_pairs.add((s.id, d.id))
        plan.link_paths[l["id"]] = path
        plan.desired.update(path)

    for device, lin, lout, target in captures:
        _capture_into_limiter(plan, snap, device, lin, lout, target, excluded_for(target))

    plan.desired -= plan.forbidden
    if plan.blocked_nodes:
        plan.desired = {(o, i) for o, i in plan.desired
                        if snap.port_owner.get(o) not in plan.blocked_nodes
                        and snap.port_owner.get(i) not in plan.blocked_nodes}
    _refuse_loops(state, snap, plan)
    _settle_reroutes(state, snap, plan)
    for l in plan.routing:                         # the GUI shows a rerouted link as live
        if l.get("reroute_of"):
            plan.link_paths.setdefault(l["reroute_of"], [])
            plan.link_paths[l["reroute_of"]] = plan.link_paths[l["reroute_of"]] + plan.link_paths.get(l["id"], [])
    _soundboard_links(state, snap, plan)
    return plan


def excluded_ids(state: dict, dev: str) -> set:
    """The cell / conduit ids a limit leaves out.  An app has a cell in each box it's in (the
    Speaker box and the Headphones conduit, say): excluding one leaves them all out."""
    keys = [k for k in limiter_settings(state, dev)["exclude"] if not k.startswith("app:")]
    out = set(keys)
    labels = {c["label"] for c in state["cells"] if c["id"] in out}
    out |= {c["id"] for c in state["cells"] if c["label"] in labels}
    return out


def _settle_reroutes(state: dict, snap: Snapshot, plan: Plan):
    """An app you've linked in Conduit plays by those links only.  Any other link it has into a
    sink -- WirePlumber's own, to the default output (the Virtual Speaker) or the conduit it used
    to be in -- plays it a second time a few ms later: hollow / airy comb filtering, and with a
    limiter on one path and not the other, crackle.  Those are removed, and WirePlumber is
    pointed at one of its real first hops so it doesn't link them back (put back when the app no
    longer has links of its own).  Recorders (Stream/Input) aren't touched."""
    pt = snap.port_owner
    sources = {}                                   # node id -> its cell (first one)
    for l in plan.routing:
        if is_hub(l["src"]) or not link_active(state, l):
            continue
        for n in cell_nodes(state, l["src"], "out", snap):
            if not n.is_ours and n.media_class.startswith("Stream/Output") and n.id not in plan.blocked_nodes:
                sources.setdefault(n.id, l["src"])
    if not sources:
        return
    hops = {}
    for o, i in plan.desired:
        if pt.get(o) in sources:
            hops.setdefault(pt.get(o), set()).add(pt.get(i))
    for sid, cell in sources.items():
        plan.active_limiters.add(f"route:{cell}")  # a retarget holds while the app has links
        mine = hops.get(sid)
        if not mine:
            continue                               # nothing up yet (gain node coming): next cycle
        extra = None
        for o, i in snap.links:
            if pt.get(o) != sid or (o, i) in plan.desired or (o, i) in plan.forbidden:
                continue
            n = snap.nodes.get(pt.get(i))
            if n is None or n.id in mine or not n.media_class.startswith("Audio/Sink"):
                continue
            plan.managed_pairs.add((sid, n.id))
            extra = extra or n
        first = snap.nodes.get(min(mine))
        if extra is not None and first is not None and sid not in plan.redirects:
            plan.redirects[sid] = (first.name, extra.name, f"route:{cell}", True)


def doubled_routes(snap: Snapshot, plan: Plan) -> list:
    """[(app label, output label, ways)] -- apps that would reach a hardware output by more than
    one way once this plan is applied.  Two copies a few ms apart (a limiter's lookahead, a
    filter) cancel each other at some frequencies: thin bass, a hollow / "lossy" sound."""
    pt = snap.port_owner
    edges = set()
    for o, i in snap.links:
        u, v = pt.get(o), pt.get(i)
        if (o, i) in plan.forbidden or ((u, v) in plan.managed_pairs and (o, i) not in plan.desired):
            continue
        edges.add((u, v))
    edges |= {(pt.get(o), pt.get(i)) for o, i in plan.desired}
    nxt = {}
    for u, v in edges:
        if u is not None and v is not None and u != v:
            nxt.setdefault(u, set()).add(v)
    for n in snap.nodes.values():                 # a filter's in -> out (limiters, EQ, gain...)
        if n.is_ours and n.name.endswith("_in"):
            out = snap.by_name.get(n.name[:-3] + "_out")
            if out is not None:
                nxt.setdefault(n.id, set()).add(out.id)
    hw = {n.id for n in snap.nodes.values() if is_hardware_sink(n)}
    found = []
    for s in snap.nodes.values():
        if s.is_ours or not s.media_class.startswith("Stream/Output") or s.id not in nxt:
            continue
        counts, memo = {}, {}

        def walk(x, depth):
            if depth > 24:
                return {}
            if x in memo:
                return memo[x]
            memo[x] = {}
            res = {x: 1} if x in hw else {}
            for y in nxt.get(x, ()):
                for k, c in walk(y, depth + 1).items():
                    res[k] = res.get(k, 0) + c
            memo[x] = res
            return res
        for y in nxt[s.id]:
            for k, c in walk(y, 1).items():
                counts[k] = counts.get(k, 0) + c
        for k, c in counts.items():
            if c > 1:
                found.append((s.display_label, snap.nodes[k].display_label, c))
    return found


def upstream_of(state: dict, dev: str) -> list:
    """[(id, label)] -- what plays into an output through its links: directly, or into conduits
    that lead to it (each conduit, and what's in it -- "kopuz (in Headphones)"): what its limit
    could leave out.  An app in several boxes is listed once."""
    out, seen, labels, todo = [], {dev}, set(), [dev]
    while todo:
        x = todo.pop(0)
        for l in state["links"]:
            src = l["src"]
            if l["dst"] != x or l.get("blocked") or src in seen:
                continue
            seen.add(src)
            if _flows_through(src):
                todo.append(src)
            label = cell_label(state, src)
            if not is_hub(src):
                c = cell_by_id(state, src)
                if c is None or c["label"] in labels:
                    continue
                labels.add(c["label"])
            out.append((src, label if x == dev else f"{label} (in {cell_label(state, x)})"))
    return out


def _soundboard_links(state: dict, snap: Snapshot, plan: Plan):
    """A device's soundboard is mixed in *after* its processing (sounds aren't eaten by noise
    suppression or coloured by the EQ): every listener of the device's last node also gets
    the same channel from the device's soundboard sink -- whether Conduit made that link or
    WirePlumber did (apps using the default mic)."""
    pt = snap.port_owner
    removed = set(plan.forbidden)
    for o, i in snap.links:
        if (pt.get(o), pt.get(i)) in plan.managed_pairs and (o, i) not in plan.desired:
            removed.add((o, i))
    live = plan.desired | {l for l in snap.links if l not in removed}
    for box in soundboard_boxes(state):
        sb = snap.by_name.get(soundboard_node_name(box))
        if sb is None or not sb.output_ports:
            continue
        sb_ports = {ch: pid for pid, ch in sb.output_ports}
        outs = device_outputs(state, box, snap)
        lin, lout = limiter_nodes(state, box, snap)
        if lin is not None and lout is not None:
            # a limited device: sounds go *into* the limiter, so they can't get past its ceiling
            for pair in pair_ports(sb.output_ports, lin.input_ports):
                plan.desired.add(pair)
            plan.managed_pairs.add((sb.id, lin.id))
            outs = [n for n in outs if n.id != lout.id]
        for out in outs:
            for o, i in live:
                if pt.get(o) != out.id:
                    continue
                dst = snap.nodes.get(pt.get(i))
                if dst is None or dst.id == sb.id:
                    continue
                if dst.is_ours and not dst.name.startswith((GAIN_NODE_PREFIX, LISTEN_NODE_PREFIX)):
                    continue        # further along Conduit's own chain: its end gets the sound
                ch = next((c for p, c in out.output_ports if p == o), "FL")
                src = sb_ports.get(ch) or sb_ports.get("FL") or next(iter(sb_ports.values()))
                plan.desired.add((src, i))
                plan.managed_pairs.add((sb.id, dst.id))


def _helper_edges(state: dict, snap: Snapshot) -> list:
    """Node pairs connected *inside* a helper process (audio enters one node, leaves the
    other): equalisers, noise suppressors, Listen loopbacks, and any other app's loopback /
    filter-chain module (nodes sharing a node.link-group)."""
    pairs = []
    for box in all_boxes(state):
        pairs.append(conduit_eq.node_names(box))
        for m in NOISE_SUPPRESSION_METHODS:
            pairs.append(noise_processor_names(box, m))
    for n in snap.nodes.values():
        if n.name.startswith(LISTEN_NODE_PREFIX) and n.name.endswith("_in"):
            pairs.append((n.name, n.name[:-3] + "_out"))
    out = []
    for a, b in pairs:
        na, nb = snap.by_name.get(a), snap.by_name.get(b)
        if na is not None and nb is not None:
            out.append((na.id, nb.id))
    groups: dict = {}
    for n in snap.nodes.values():
        if n.link_group and n.media_class.startswith(("Audio", "Stream")) and "Audio" in n.media_class:
            groups.setdefault(n.link_group, []).append(n)
    for members in groups.values():
        if len(members) < 2:
            continue
        for a in members:
            if not a.input_ports:
                continue
            for b in members:
                if b is not a and b.output_ports:
                    out.append((a.id, b.id))      # e.g. input.loopback-X -> output.loopback-X
    return out


def _refuse_loops(state: dict, snap: Snapshot, plan: Plan):
    """Never close a feedback loop.  Audio that goes round a loop at unity gain never dies
    away: it piles up into a constant buzz at (sample rate / quantum) Hz -- a steady ~47-60 Hz
    hum with harmonics.  Every node passes what comes in out again (sinks via their monitor,
    filters, gain nodes) and helpers join their two nodes, so a link from A to B closes a
    loop when B already reaches A.  Configured links are added in order; one that would close
    a loop is left out (plan.loops) and its ports are not linked."""
    pt = snap.port_owner
    removed = set(plan.forbidden)
    for o, i in snap.links:
        if (pt.get(o), pt.get(i)) in plan.managed_pairs and (o, i) not in plan.desired:
            removed.add((o, i))                       # the daemon is about to unlink these
    user_pairs = {pair for path in plan.link_paths.values() for pair in path}
    adj: dict = {}

    def add(u, v):
        if u is not None and v is not None and u != v:
            adj.setdefault(u, set()).add(v)

    for o, i in snap.links:
        if (o, i) not in removed and (o, i) not in user_pairs:
            add(pt.get(o), pt.get(i))
    for o, i in plan.desired:
        if (o, i) not in user_pairs:
            add(pt.get(o), pt.get(i))                 # hub plumbing
    for u, v in _helper_edges(state, snap):
        add(u, v)

    def reaches(a, b):
        seen, todo = {a}, [a]
        while todo:
            x = todo.pop()
            if x == b:
                return True
            for y in adj.get(x, ()):
                if y not in seen:
                    seen.add(y)
                    todo.append(y)
        return False

    order = [l["id"] for l in getattr(plan, "routing", None) or state["links"]]
    for lid in order:
        path = [p for p in plan.link_paths.get(lid) or [] if p in plan.desired]
        if not path:
            continue
        edges = {(pt.get(o), pt.get(i)) for o, i in path}
        if any(u is not None and v is not None and reaches(v, u) for u, v in edges):
            plan.loops.add(lid)
            plan.desired -= set(plan.link_paths[lid])
            plan.link_paths[lid] = []
            continue
        for u, v in edges:
            add(u, v)


def link_live(plan: Plan, snap: Snapshot, link_id: str) -> bool:
    path = plan.link_paths.get(link_id) or []
    return bool(path) and all(p in snap.links for p in path)


def unmanaged_links(state: dict, snap: Snapshot, plan: Plan) -> list:
    """Live PipeWire links Conduit didn't make, touching a node some cell / hub stands for:
    [(out_port, in_port)].  Gain nodes and hub plumbing are Conduit's own, never listed."""
    ours = set(plan.desired) | set(plan.internal)
    watched = set()
    for c in state["cells"]:
        watched |= {n.id for n in cell_all_nodes(state, c["id"], snap)}
    for box in all_boxes(state):
        for h in hub_cells_for_box(state, box):
            for side in ("out", "in"):
                n = hub_node(state, h, side, snap)
                if n is not None:
                    watched.add(n.id)
    out = []
    for o, i in snap.links:
        if (o, i) in ours:
            continue
        no, ni = snap.port_owner.get(o), snap.port_owner.get(i)
        if no is None or ni is None or no in plan.gain_nodes or ni in plan.gain_nodes:
            continue
        if snap.nodes[no].name.startswith(GUI_PREFIXES) or snap.nodes[ni].name.startswith(GUI_PREFIXES):
            continue                 # the GUI's own analyser tap / listen loopback
        if no in watched or ni in watched:
            out.append((o, i))
    return out


# ---------------------------------------------------------------------------
# "Listen to this device" (GUI-side monitoring loopback)
# ---------------------------------------------------------------------------

def listen_supported(state: dict, cell_id: str) -> bool:
    """Everything with an output can be listened to, except the Virtual Speaker itself:
    you already hear it, and looping it back into the speakers it feeds would only double it."""
    if cell_id == HUB_SPEAKER:
        return False
    return is_hub(cell_id) or cell_by_id(state, cell_id) is not None


def listen_source(state: dict, cell_id: str, snap: Snapshot):
    """The node whose audio Listen plays: a hub's output (after its equaliser), a cell's first
    live producer node."""
    nodes = cell_nodes(state, cell_id, "out", snap)
    return nodes[0] if nodes else None


def listen_sink(state: dict, snap: Snapshot):
    """Where Listen plays: the real output the Virtual Speaker is playing on, else a cell marked
    Real Speaker, else the default sink when it is hardware, else any hardware sink."""
    out = hub_out_node(state, "speaker", snap)
    if out is not None:
        for o, i in sorted(snap.links):
            if snap.port_owner.get(o) == out.id:
                n = snap.nodes.get(snap.port_owner.get(i))
                if n is not None and is_hardware_sink(n):
                    return n
    for cell in state.get("cells", []):
        if cell.get("speaker"):
            for n in cell_nodes(state, cell["id"], "in", snap):
                if is_hardware_sink(n):
                    return n
    d = snap.by_name.get(snap.defaults.get("sink") or "")
    if d is not None and is_hardware_sink(d):
        return d
    sinks = sorted((n for n in snap.nodes.values() if is_hardware_sink(n)), key=lambda n: n.id)
    return sinks[0] if sinks else None


def listen_command(cell_id: str, label: str, src, sink) -> list:
    """pw-loopback from `src` (a sink is captured from its monitor) to `sink`."""
    safe = "".join(ch if ch.isalnum() else "_" for ch in cell_id)
    name = f"{LISTEN_NODE_PREFIX}{safe}"
    label = label.replace('"', "'")
    cap = (f'node.name = "{name}_in" node.description = "Conduit Listen in - {label}" '
           f'target.object = "{src.name}" node.dont-reconnect = true '
           f'stream.capture.sink = {"true" if src.media_class.endswith("Sink") else "false"}')
    play = (f'node.name = "{name}_out" node.description = "Conduit Listen - {label}" '
            f'media.name = "Listen: {label}" target.object = "{sink.name}" node.dont-reconnect = true')
    return ["pw-loopback", "-n", name, "--latency", "40", "--capture-props", cap, "--playback-props", play]
