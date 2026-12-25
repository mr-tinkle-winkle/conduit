#!/usr/bin/env python3
"""
conduit_daemon.py -- PipeWire router for Conduit.

Two static virtual devices come from the NixOS module (module.nix):

  conduit_virtual_speaker   Audio/Sink            apps play into it; its monitor feeds speakers
  conduit_virtual_mic       Audio/Source/Virtual  real mics are linked into it; apps record from it

Everything else is plumbing driven by ~/.config/conduit/state.json (schema v2 --
see conduit_core.py).  The daemon is EVENT DRIVEN:

  - a `pw-dump --monitor` child wakes it the moment anything in the PipeWire
    graph changes (a stream appears, WirePlumber makes a link, ...), and it
    reconciles ~20 ms later.  This matters: WirePlumber re-links streams to the
    default sink whenever it rescans, and until Conduit removes such a link the
    stream is heard twice (once direct, once through Conduit's own path).  With
    the old 2-second poll that doubling lasted up to 2 s; now it is a few
    tens of milliseconds.
  - it watches state.json's mtime, so GUI edits apply within ~100 ms WITHOUT a
    service restart (restarts used to tear down the noise-suppression helpers on
    every edit).
  - it also re-checks on a timer: the "polling rate" (state.json "daemon": {"poll_ms"}, set
    from the GUI).  With "instant" off the timer is the only trigger.

Each cycle takes one `pw-dump` and:

  1. creates / renames / destroys Custom Conduit nodes  (pw-cli create-node adapter)
  2. creates / re-pins / destroys per-link gain nodes   (one per link whose
     src-cell x link x dst-cell volume isn't 1.0)
  3. starts / stops helper processes: noise suppression and equalisers
     (one `pipewire -c <generated config>` each; they die with the service)
  4. computes the plan (conduit_core.compute_plan) and reconciles links:
       - every configured, unblocked link's port pairs are linked
       - any other link between two nodes Conduit manages a link between is
         pruned (so per-port links mean exactly those ports)
       - blocked links (anti-links) are removed wherever they appear, even when
         WirePlumber made them
       - every link of a blocked cell's nodes is removed
       - what was managed last cycle is cached on disk (.link_cache.json, by
         node NAME) so a link removed from the config is undone once
  5. pushes equaliser control changes live (pw-cli set-param)
  6. pins the default sink / source and the hubs' master volume / mute (wpctl),
     only when they differ from what PipeWire reports
  7. runs cell events (Active / Created / Inactive / Deleted -> block / unblock
     other cells), writing the resulting blocks back into state.json
"""
from __future__ import annotations

import atexit
import collections
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import conduit_core as core  # noqa: E402
import conduit_eq  # noqa: E402
import conduit_hearing  # noqa: E402

SLOW_INTERVAL = 2.0             # how often values PipeWire doesn't report back are re-pinned ...
SLOW_INTERVAL_IDLE = 20.0       # ... once the graph has been quiet for QUIET_AFTER seconds
QUIET_AFTER = 10.0
SAFETY_POLL_S = 20.0            # with live graph events, a timed full check is only a safety net
EVENT_DEBOUNCE = 0.02           # let a burst of graph events settle before reconciling
MIN_CYCLE_GAP = 0.1             # never reconcile more often than this ...
BUSY_CYCLE_GAP = 0.5            # ... and back off to this when the graph keeps changing
BUSY_CYCLES_PER_5S = 15
ACTIVE_HOLD_SECONDS = 2.5       # "becomes Active / Inactive" must hold this long
VOLUME_BOOST_LIMIT = 10.0
MASTER_VOLUME_BOOST_LIMIT = 1000.0
VOLUME_TOLERANCE = 0.006

_RNNOISE_LADSPA_PATH = os.environ.get("CONDUIT_RNNOISE_LADSPA_PATH")
_DEEPFILTER_LADSPA_PATH = os.environ.get("CONDUIT_DEEPFILTER_LADSPA_PATH")
# the full DeepFilterNet3 model: a second build of the plugin (the model is compiled in)
_DEEPFILTER_FULL_LADSPA_PATH = os.environ.get("CONDUIT_DEEPFILTER_FULL_LADSPA_PATH")
_DEEPFILTER_DEFAULT_MODEL = os.environ.get("CONDUIT_DEEPFILTER_MODEL", "low-latency")
# DPDFNet runs in its own Python (numpy + onnxruntime), see conduit_dpdfnet.py
_DPDFNET_PYTHON = os.environ.get("CONDUIT_DPDFNET_PYTHON")
_DPDFNET_DEFAULT_MODEL = os.environ.get("CONDUIT_DPDFNET_MODEL", "dpdfnet2")
_DPDFNET_SCRIPT = Path(__file__).resolve().parent / "conduit_dpdfnet.py"
# the loudness limiter: swh-plugins' Fast Lookahead Limiter (nixpkgs' ladspaPlugins)
_LIMITER_LADSPA_PATH = os.environ.get("CONDUIT_LIMITER_LADSPA_PATH")
# the elastic style: swh-plugins' SC4 stereo compressor (same package)
_COMPRESSOR_LADSPA_PATH = os.environ.get("CONDUIT_COMPRESSOR_LADSPA_PATH")
_HELPER_CONFIG_DIR = Path(tempfile.gettempdir()) / "conduit-helpers"
MASTER_CACHE_FILE_NAME = ".master_cache.json"
VOLUME_MEMORY_FILE_NAME = ".volume_memory.json"


def log(msg: str) -> None:
    print(f"conduit-daemon: {msg}", flush=True)


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


# ---------------------------------------------------------------------------
# dynamic nodes
# ---------------------------------------------------------------------------

def sanitize_description(description: str) -> str:
    return description.replace('"', "'")


def create_dynamic_node(node_name, description, media_class, positions=("FL", "FR")):
    description = sanitize_description(description)
    pos = ",".join(positions)
    args = ("{ factory.name=support.null-audio-sink "
            f'node.name="{node_name}" node.description="{description}" '
            f"media.class={media_class} object.linger=true "
            f"audio.position=[{pos}] monitor.channel-volumes=true }}")
    r = run(["pw-cli", "create-node", "adapter", args])
    if r.returncode != 0:
        log(f"failed to create {node_name!r}: {r.stderr.strip()}")
    else:
        log(f"created dynamic node {node_name!r} ({media_class})")


def destroy_dynamic_node(node_id, node_name):
    r = run(["pw-cli", "destroy", str(node_id)])
    if r.returncode != 0:
        log(f"failed to destroy {node_name!r} (id={node_id}): {r.stderr.strip()}")
    else:
        log(f"destroyed dynamic node {node_name!r} (id={node_id})")


def sync_custom_conduits(state, snap):
    expected = set()
    for c in state["custom"]["conduits"]:
        base_name = core.custom_node_name(c["id"])
        expected.add(base_name)
        desc = c.get("name") or base_name
        node = snap.by_name.get(base_name)
        if node is None:
            create_dynamic_node(base_name, desc, "Audio/Sink")
        elif node.description != sanitize_description(desc):
            destroy_dynamic_node(node.id, base_name)
            create_dynamic_node(base_name, desc, "Audio/Sink")
        if c.get("as_microphone"):
            mic_name = core.custom_mic_node_name(c["id"])
            expected.add(mic_name)
            mdesc = f"{desc} (Mic)"
            mnode = snap.by_name.get(mic_name)
            if mnode is None:
                create_dynamic_node(mic_name, mdesc, "Audio/Source/Virtual")
            elif mnode.description != sanitize_description(mdesc):
                destroy_dynamic_node(mnode.id, mic_name)
                create_dynamic_node(mic_name, mdesc, "Audio/Source/Virtual")
    for node in list(snap.nodes.values()):
        if node.name.startswith(core.CUSTOM_NODE_PREFIX) and node.name not in expected:
            destroy_dynamic_node(node.id, node.name)


def sync_soundboards(state, snap, applied=None, slow=False):
    """One mixing sink per device whose soundboard is on (sounds are played into it, and the
    planner links it to the device's listeners).  The device's soundboard volume is that
    sink's volume (it has monitor.channel-volumes, so it scales what the listeners get) --
    which also changes sounds that are already playing."""
    expected = {}
    for box in core.soundboard_boxes(state):
        expected[core.soundboard_node_name(box)] = f"Conduit Soundboard - {core.box_label(state, box)}"
    for name, desc in expected.items():
        node = snap.by_name.get(name)
        if node is None:
            create_dynamic_node(name, desc, "Audio/Sink")
        elif node.description != sanitize_description(desc):
            destroy_dynamic_node(node.id, name)
            create_dynamic_node(name, desc, "Audio/Sink")
        elif applied is not None:
            box = next(b for b in core.soundboard_boxes(state) if core.soundboard_node_name(b) == name)
            applied.set_volume(node, core.soundboard_volume(state, box), core.SOUNDBOARD_VOLUME_MAX, force=slow)
            applied.set_mute(node, False, force=slow)
    for node in list(snap.nodes.values()):
        if node.name.startswith(core.SOUNDBOARD_NODE_PREFIX) and node.name not in expected:
            destroy_dynamic_node(node.id, node.name)


class Applied:
    """What this process last pushed with wpctl, so a value PipeWire doesn't report back isn't
    re-sent every cycle (each re-send is itself a graph event, i.e. another cycle)."""

    def __init__(self):
        self.volume = {}     # node id -> volume
        self.mute = {}       # node id -> bool
        self.seen_at = {}    # node id -> when it appeared (sync_mutes' start-up hold)

    def forget_missing(self, snap):
        for d in (self.volume, self.mute, self.seen_at):
            for nid in [k for k in d if k not in snap.nodes]:
                del d[nid]

    def set_volume(self, node, volume, limit, force=False):
        if node.volume is not None:
            if abs(node.volume - volume) <= VOLUME_TOLERANCE:
                return
        elif not force and self.volume.get(node.id) == volume:
            return
        run(["wpctl", "set-volume", str(node.id), f"{volume}", "-l", str(limit)])
        self.volume[node.id] = volume

    def set_mute(self, node, muted, force=False):
        if node.mute is not None:
            if node.mute == muted:
                self.mute[node.id] = muted          # (what it is now: see sync_mutes)
                return
        elif not force and self.mute.get(node.id) == muted:
            return
        run(["wpctl", "set-mute", str(node.id), "1" if muted else "0"])
        self.mute[node.id] = muted


def sync_gain_nodes(specs, snap, applied, slow):
    for name, (volume, stereo) in specs.items():
        node = snap.by_name.get(name)
        if node is None:
            create_dynamic_node(name, "Conduit Gain", "Audio/Sink", ("FL", "FR") if stereo else ("MONO",))
        else:
            applied.set_volume(node, volume, VOLUME_BOOST_LIMIT, force=slow)
            applied.set_mute(node, False, force=slow)       # internal: a mute here is silent audio
    for node in list(snap.nodes.values()):
        if node.name.startswith(core.GAIN_NODE_PREFIX) and node.name not in specs:
            destroy_dynamic_node(node.id, node.name)


# ---------------------------------------------------------------------------
# helper processes (noise suppression, equalisers)
# ---------------------------------------------------------------------------

_PREREQ_MODULES = """\
    { name = libpipewire-module-rt args = { } flags = [ ifexists nofail ] }
    { name = libpipewire-module-protocol-native }
    { name = libpipewire-module-client-node }
    { name = libpipewire-module-adapter }
"""


def _rnnoise_config(in_name, out_name, description):
    description = sanitize_description(description)
    return f"""
context.modules = [
{_PREREQ_MODULES}    {{ name = libpipewire-module-filter-chain
        args = {{
            node.description = "Conduit Noise Suppression (RNNoise) - {description}"
            filter.graph = {{
                nodes = [
                    {{
                        type = ladspa
                        name = rnnoise
                        plugin = "{_RNNOISE_LADSPA_PATH}"
                        label = noise_suppressor_stereo
                        control = {{ "VAD Threshold (%)" = 50.0 }}
                    }}
                ]
            }}
            capture.props = {{
                node.name = "{in_name}"
                media.class = Audio/Sink
                audio.position = [ FL FR ]
            }}
            playback.props = {{
                node.name = "{out_name}"
                media.class = Audio/Source
                audio.position = [ FL FR ]
            }}
        }}
    }}
]
"""


DEEPFILTER_STRENGTH_CONTROL = "deepfilter:Attenuation Limit (dB)"


def capabilities() -> dict:
    """What this daemon can run, for the GUI's menus (written to ~/.config/conduit at start)."""
    return {"rnnoise": bool(_RNNOISE_LADSPA_PATH), "deepfilter": bool(_DEEPFILTER_LADSPA_PATH),
            "deepfilter_full": bool(_DEEPFILTER_FULL_LADSPA_PATH),
            "deepfilter_model": core.ns_default_model("deepfilter", {"deepfilter_model": _DEEPFILTER_DEFAULT_MODEL}),
            "dpdfnet": bool(_DPDFNET_PYTHON),
            "dpdfnet_model": core.ns_default_model("dpdfnet", {"dpdfnet_model": _DPDFNET_DEFAULT_MODEL}),
            "webrtc": True, "limiter": bool(_LIMITER_LADSPA_PATH), "elastic": bool(_COMPRESSOR_LADSPA_PATH)}


def write_capabilities() -> None:
    try:
        core.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        core.atomic_write_json(core.CONFIG_DIR / core.CAPABILITIES_FILE_NAME, capabilities())
    except OSError as e:
        log(f"couldn't write {core.CAPABILITIES_FILE_NAME}: {e}")


def _deepfilter_config(in_name, out_name, description, strength=100.0, plugin=None, model_name=""):
    """DeepFilterNet (nixpkgs' deepfilternet LADSPA plugin): a neural noise suppressor, cleaner
    than RNNoise on keyboards / fans / voices in the room, at more CPU.  nixpkgs' build has the
    low-latency DeepFilterNet3 model compiled in; the full model is a second build
    (services.conduit.noiseSuppression.deepFilterNet.buildFullModel), so picking it swaps the
    plugin.  Its model only runs at 48 kHz (the plugin asserts on anything else), so the filter
    graph is pinned to 48 kHz and PipeWire resamples around it if the graph runs at another rate."""
    description = sanitize_description(description)
    plugin = plugin or _DEEPFILTER_LADSPA_PATH
    return f"""
context.modules = [
{_PREREQ_MODULES}    {{ name = libpipewire-module-filter-chain
        args = {{
            node.description = "Conduit Noise Suppression (DeepFilterNet{model_name}) - {description}"
            audio.rate = 48000
            filter.graph = {{
                nodes = [
                    {{
                        type = ladspa
                        name = deepfilter
                        plugin = "{plugin}"
                        label = deep_filter_stereo
                        control = {{ "Attenuation Limit (dB)" = {float(strength):.1f} }}
                    }}
                ]
            }}
            capture.props = {{
                node.name = "{in_name}"
                media.class = Audio/Sink
                audio.position = [ FL FR ]
            }}
            playback.props = {{
                node.name = "{out_name}"
                media.class = Audio/Source
                audio.position = [ FL FR ]
            }}
        }}
    }}
]
"""


def _dpdfnet_command(in_name, out_name, description, model, strength=100.0):
    """DPDFNet has no PipeWire / LADSPA plugin: conduit_dpdfnet.py makes the same in/out node
    pair from pw-record + pw-play and runs the ONNX model between them (see its docstring)."""
    return [_DPDFNET_PYTHON or sys.executable, str(_DPDFNET_SCRIPT), "--in", in_name, "--out", out_name,
            "--description", f"Conduit Noise Suppression (DPDFNet) - {sanitize_description(description)}",
            "--model", model, "--strength", f"{float(strength):.2f}"]


LIMITER_PLUGIN_LIMIT_MIN = -20.0     # the plugin's "Limit (dB)" goes from -20 to 0
LIMITER_GAIN_MAX_DB = 20.0           # a builtin mixer's gain tops out at 10x; the plugin's input gain at +20 dB
LIMITER_CEILING_MIN = -60.0


def limiter_controls(ceiling_dbfs: float) -> dict:
    """The filter-chain controls that put the output's peaks at `ceiling_dbfs` while leaving
    everything quieter untouched:  pre mixer (Gp) -> limiter (input gain Gi, limit Lm) -> post
    mixer (Go), with Gp + Gi + Go = 0 and the ceiling = Lm + Go.  Down to -20 dBFS that's just the
    plugin's own Limit; below it the signal is lifted into the limiter and dropped after."""
    c = max(LIMITER_CEILING_MIN, min(0.0, float(ceiling_dbfs)))
    if c >= LIMITER_PLUGIN_LIMIT_MIN:
        lm, go = c, 0.0
    else:
        lm, go = LIMITER_PLUGIN_LIMIT_MIN, c - LIMITER_PLUGIN_LIMIT_MIN
    lift = -go
    gp = min(LIMITER_GAIN_MAX_DB, lift)
    gi = lift - gp
    g = lambda db: 10.0 ** (db / 20.0)      # noqa: E731
    return {"pre_l:Gain 1": g(gp), "pre_r:Gain 1": g(gp), "lim:Input gain (dB)": gi, "lim:Limit (dB)": lm,
            "post_l:Gain 1": g(go), "post_r:Gain 1": g(go)}


SC4_THRESHOLD_MIN = -30.0          # SC4's "Threshold level (dB)" goes from -30 to 0
SINE_RMS_DB = 10.0 * math.log10(0.5)  # -3.01: a sine's RMS below its peak (the levels' reference)


def elastic_controls(ceiling_dbfs: float, ratio: float) -> dict:
    """SC4 at the level (RMS, like the Headphone Level widget measures: a sine peaking at the
    ceiling sits right at the threshold), `ratio`:1 above it, quieter audio untouched.  Below
    SC4's -30 dB threshold the signal is lifted into it and dropped after (pre1 + pre2 -> comp ->
    post, the pre gains summing to minus the post one)."""
    t = max(LIMITER_CEILING_MIN, min(0.0, float(ceiling_dbfs))) + SINE_RMS_DB
    thr, lift = (t, 0.0) if t >= SC4_THRESHOLD_MIN else (SC4_THRESHOLD_MIN, SC4_THRESHOLD_MIN - t)
    p1 = min(LIMITER_GAIN_MAX_DB, lift)
    p2 = lift - p1
    g = lambda db: 10.0 ** (db / 20.0)      # noqa: E731
    r = max(1.0, min(20.0, float(ratio)))
    return {"pre1_l:Gain 1": g(p1), "pre1_r:Gain 1": g(p1), "pre2_l:Gain 1": g(p2), "pre2_r:Gain 1": g(p2),
            "comp:Threshold level (dB)": thr, "comp:Ratio (1:n)": r,
            "post_l:Gain 1": g(-lift), "post_r:Gain 1": g(-lift)}


def controls_for(style, ceiling_dbfs, ratio):
    return elastic_controls(ceiling_dbfs, ratio) if style == "elastic" else limiter_controls(ceiling_dbfs)


def _elastic_config(in_name, out_name, description, ceiling_dbfs=0.0, ratio=2.0):
    description = sanitize_description(description)
    ctl = elastic_controls(ceiling_dbfs, ratio)
    mixer = lambda n: (f'{{ type = builtin name = {n} label = mixer '         # noqa: E731
                       f'control = {{ "Gain 1" = {ctl[n + ":Gain 1"]:.6f} }} }}')
    return f"""
context.modules = [
{_PREREQ_MODULES}    {{ name = libpipewire-module-filter-chain
        args = {{
            node.description = "Conduit Loudness Limit (elastic) - {description}"
            filter.graph = {{
                nodes = [
                    {mixer("pre1_l")}
                    {mixer("pre1_r")}
                    {mixer("pre2_l")}
                    {mixer("pre2_r")}
                    {{
                        type = ladspa
                        name = comp
                        plugin = "{_COMPRESSOR_LADSPA_PATH}"
                        label = sc4
                        control = {{ "RMS/peak" = 0.0 "Attack time (ms)" = 20.0 "Release time (ms)" = 300.0 "Threshold level (dB)" = {ctl["comp:Threshold level (dB)"]:.3f} "Ratio (1:n)" = {ctl["comp:Ratio (1:n)"]:.3f} "Knee radius (dB)" = 3.0 "Makeup gain (dB)" = 0.0 }}
                    }}
                    {mixer("post_l")}
                    {mixer("post_r")}
                ]
                links = [
                    {{ output = "pre1_l:Out" input = "pre2_l:In 1" }}
                    {{ output = "pre1_r:Out" input = "pre2_r:In 1" }}
                    {{ output = "pre2_l:Out" input = "comp:Left input" }}
                    {{ output = "pre2_r:Out" input = "comp:Right input" }}
                    {{ output = "comp:Left output" input = "post_l:In 1" }}
                    {{ output = "comp:Right output" input = "post_r:In 1" }}
                ]
                inputs = [ "pre1_l:In 1" "pre1_r:In 1" ]
                outputs = [ "post_l:Out" "post_r:Out" ]
            }}
            capture.props = {{
                node.name = "{in_name}"
                media.class = Audio/Sink
                audio.position = [ FL FR ]
            }}
            playback.props = {{
                node.name = "{out_name}"
                media.class = Audio/Source
                audio.position = [ FL FR ]
            }}
        }}
    }}
]
"""


def _limiter_config(in_name, out_name, description, ceiling_dbfs=0.0):
    description = sanitize_description(description)
    ctl = limiter_controls(ceiling_dbfs)
    mixer = lambda n: (f'{{ type = builtin name = {n} label = mixer '         # noqa: E731
                       f'control = {{ "Gain 1" = {ctl[n + ":Gain 1"]:.6f} }} }}')
    return f"""
context.modules = [
{_PREREQ_MODULES}    {{ name = libpipewire-module-filter-chain
        args = {{
            node.description = "Conduit Loudness Limit - {description}"
            filter.graph = {{
                nodes = [
                    {mixer("pre_l")}
                    {mixer("pre_r")}
                    {{
                        type = ladspa
                        name = lim
                        plugin = "{_LIMITER_LADSPA_PATH}"
                        label = fastLookaheadLimiter
                        control = {{ "Input gain (dB)" = {ctl["lim:Input gain (dB)"]:.3f} "Limit (dB)" = {ctl["lim:Limit (dB)"]:.3f} "Release time (s)" = 0.25 }}
                    }}
                    {mixer("post_l")}
                    {mixer("post_r")}
                ]
                links = [
                    {{ output = "pre_l:Out" input = "lim:Input 1" }}
                    {{ output = "pre_r:Out" input = "lim:Input 2" }}
                    {{ output = "lim:Output 1" input = "post_l:In 1" }}
                    {{ output = "lim:Output 2" input = "post_r:In 1" }}
                ]
                inputs = [ "pre_l:In 1" "pre_r:In 1" ]
                outputs = [ "post_l:Out" "post_r:Out" ]
            }}
            capture.props = {{
                node.name = "{in_name}"
                media.class = Audio/Sink
                audio.position = [ FL FR ]
            }}
            playback.props = {{
                node.name = "{out_name}"
                media.class = Audio/Source
                audio.position = [ FL FR ]
            }}
        }}
    }}
]
"""


_hearing_cache = {"mtime": object(), "settings": None}


def hearing_settings():
    """conduit_hearing's settings (per-output calibration), re-read only when the file changes."""
    try:
        m = conduit_hearing.settings_path().stat().st_mtime
    except OSError:
        m = None
    if m != _hearing_cache["mtime"]:
        _hearing_cache.update(mtime=m, settings=conduit_hearing.load_settings())
    return _hearing_cache["settings"]


HARDWARE_OUTPUT_PREFIXES = ("alsa_output", "bluez_output", "bluez5", "api.alsa", "v4l2_output")


def _is_hardware_output(n):
    """A real output (what reaches ears) -- not one of ours, not another app's virtual sink."""
    return not n.is_ours and n.media_class.startswith("Audio/Sink") and n.name.startswith(HARDWARE_OUTPUT_PREFIXES)


def outputs_reached(snap, starts, max_hops=8):
    """Hardware outputs audio from `starts` ends up in, following live links through Conduit's
    own nodes (virtual devices, equalisers, limiters, gain stages) -- e.g. an app's limiter ->
    the Virtual Speaker -> its limiter -> your headphones."""
    pt = snap.port_owner
    outs_of = {}
    for o, i in snap.links:
        outs_of.setdefault(pt.get(o), set()).add(pt.get(i))
    seen, frontier, found = set(), [n.id for n in starts if n is not None], {}
    for _ in range(max_hops):
        nxt = []
        for nid in frontier:
            if nid in seen:
                continue
            seen.add(nid)
            for d in outs_of.get(nid, ()):
                n = snap.nodes.get(d)
                if n is None:
                    continue
                if _is_hardware_output(n):
                    found[n.id] = n
                elif n.is_ours:
                    nxt.append(d)
        frontier = nxt
    return list(found.values())


def limiter_ceiling(state, target, snap, settings=None):
    """The peak level (dBFS) a target's limiter holds its output to.

    - the mic side: the peak level set, as is
    - everything you hear: for every output the audio ends up in, the level that plays there
      at the ceiling's estimated dB SPL (that output's volume and calibration); the quietest
      wins.  Before it reaches any (just started, nothing linked yet) every real output
      counts, so it never starts unlimited."""
    lim = core.limiter_settings(state, target)
    if core.limiter_mode(state, target) == "peak":
        return max(LIMITER_CEILING_MIN, min(0.0, lim["peak"]))
    settings = settings or hearing_settings()
    lin, lout = core.limiter_nodes(state, target, snap)
    if target in core.all_boxes(state):
        _ein, eout = core.eq_nodes(state, target, snap)
        starts = [lout or eout or core.hub_base_node(state, target, snap)]
    else:
        starts = [lout] if lout is not None else core.cell_nodes(state, target, "out", snap)
        if lin is not None and core.cell_limiter_side(state, target, snap) == "in":
            starts = [lout]
        elif not starts:
            starts = core.cell_nodes(state, target, "in", snap)
    reached = outputs_reached(snap, starts)
    hardware = [n for n in snap.nodes.values() if _is_hardware_output(n)]
    best = None
    for n in reached or hardware:
        if n.mute:
            continue
        vol = (n.volume if n.volume is not None else 1.0) ** 3
        c = conduit_hearing.limiter_ceiling_dbfs(lim["db"], conduit_hearing.calibration(settings, n.name), vol)
        best = c if best is None else min(best, c)
    return 0.0 if best is None else max(LIMITER_CEILING_MIN, best)


def sync_limiters(state, snap, helpers):
    """Follow each output's volume live: the ceiling is pushed into the running limiter
    (pw-cli set-param, no restart) whenever it moves by more than 0.1 dB."""
    for target in core.limiter_targets(state):
        key = f"limit:{target}"
        ceiling = limiter_ceiling(state, target, snap)
        style = limiter_style(state, target)
        want = (ceiling, core.limiter_settings(state, target)["ratio"] if style == "elastic" else 0.0)
        helpers.limit_want[target] = want
        if key not in helpers.procs:
            continue
        have = helpers.pushed.get(key, helpers.baked.get(key))
        if have is not None and abs(have[0] - want[0]) < 0.1 and abs(have[1] - want[1]) < 1e-6:
            continue
        node = snap.by_name.get(core.limiter_names(target)[0])
        if node is None:
            continue
        params = " ".join(f'"{k}" {v:.6f}' for k, v in controls_for(style, *want).items())
        r = run(["pw-cli", "set-param", str(node.id), "Props", f"{{ params = [ {params} ] }}"])
        if r.returncode != 0:
            log(f"limiter {target!r}: setting the ceiling failed: {r.stderr.strip()}")
        else:
            log(f"limiter {target!r}: {core.limiter_label(state, target)} -> {want[0]:.1f} dBFS")
        helpers.pushed[key] = want


def limiter_style(state, target):
    """The style that runs: elastic falls back to the hard limiter without SC4's plugin."""
    style = core.limiter_settings(state, target)["style"]
    if style == "elastic" and not _COMPRESSOR_LADSPA_PATH:
        if "elastic" not in _warned_limiter:
            _warned_limiter.add("elastic")
            log("elastic loudness limits need CONDUIT_COMPRESSOR_LADSPA_PATH (rebuilt?) -- using a hard limit")
        return "hard"
    return style


def _ensure_limiter(state, helpers, wanted, target, desc):
    key = f"limit:{target}"
    if not _LIMITER_LADSPA_PATH:
        if key not in _warned_limiter:
            _warned_limiter.add(key)
            log("can't start the loudness limiter -- CONDUIT_LIMITER_LADSPA_PATH isn't set (rebuilt?)")
        return
    wanted.add(key)

    style = limiter_style(state, target)

    def make_limiter(target=target, desc=desc, key=key, style=style):
        c, ratio = helpers.limit_want.get(target, (0.0, 0.0))
        helpers.baked[key] = (c, ratio)
        helpers.pushed.pop(key, None)
        in_name, out_name = core.limiter_names(target)
        if style == "elastic":
            return _elastic_config(in_name, out_name, desc, c, ratio or core.LIMITER_RATIO_DEFAULT)
        return _limiter_config(in_name, out_name, desc, c)
    helpers.ensure(key, f"limiter:{style}", make_limiter)


def _webrtc_config(in_name, out_name, description):
    description = sanitize_description(description)
    return f"""
context.modules = [
{_PREREQ_MODULES}    {{ name = libpipewire-module-echo-cancel
        args = {{
            library.name = aec/libspa-aec-webrtc
            aec.args = "webrtc.noise_suppression=true webrtc.gain_control=true webrtc.high_pass_filter=true webrtc.voice_detection=false"
            capture.props = {{ node.name = "{in_name}" node.description = "Conduit Noise Suppression (WebRTC) - {description}" node.passive = true }}
            source.props = {{ node.name = "{out_name}" node.description = "Conduit Noise Suppression (WebRTC) - {description}" }}
            sink.props = {{ node.name = "{in_name}_sink_unused" node.passive = true }}
            playback.props = {{ node.name = "{in_name}_playback_unused" node.passive = true }}
        }}
    }}
]
"""


class Helpers:
    """`pipewire -c <config>` children, keyed by a name; ``sig`` says when one must be restarted."""

    RESTART_COOLDOWN = 3.0

    def __init__(self):
        self.procs = {}      # key -> {"popen", "path", "sig"}
        self.last_start = {}
        self.baked = {}      # key -> a live control's value written into its config at start
        self.limit_want = {} # box -> the limiter ceiling (dBFS) it should run at
        self.pushed = {}     # key -> the value last pushed live since
        atexit.register(self.stop_all)

    def spawn(self, config_text, key):
        """Overridable (tests).  Returns a Popen-like object or None.  `config_text` is a
        `pipewire -c` config, or a command list for helpers that are their own program (DPDFNet;
        its stdin stays open for live control)."""
        if isinstance(config_text, list):
            try:
                return subprocess.Popen(config_text, stdin=subprocess.PIPE), None
            except OSError as e:
                log(f"can't start {config_text[0]}: {e}")
                return None, None
        _HELPER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        path = _HELPER_CONFIG_DIR / (key.replace(":", "_").replace(".", "_") + ".conf")
        path.write_text(config_text)
        try:
            return subprocess.Popen(["pipewire", "-c", str(path)]), path
        except FileNotFoundError:
            log("pipewire binary not found on PATH, can't start helper")
            return None, path

    def ensure(self, key, sig, make_config):
        """Start / keep / replace the helper `key`; a different `sig` restarts it."""
        cur = self.procs.get(key)
        if cur is not None:
            if cur["popen"].poll() is not None:
                log(f"helper {key!r} exited (code {cur['popen'].returncode}); restarting")
                self.procs.pop(key, None)
            elif cur["sig"] != sig:
                self.stop(key)
                self.last_start.pop(key, None)
            else:
                return
        if time.monotonic() - self.last_start.get(key, -1e9) < self.RESTART_COOLDOWN:
            return                   # a helper that keeps dying isn't respawned every cycle
        self.pushed.pop(key, None)
        text = make_config()
        if text is None:
            return
        self.last_start[key] = time.monotonic()
        popen, path = self.spawn(text, key)
        if popen is not None:
            self.procs[key] = {"popen": popen, "path": path, "sig": sig}
            log(f"started helper {key!r} (pid {getattr(popen, 'pid', '?')})")

    def stop(self, key):
        self.pushed.pop(key, None)
        entry = self.procs.pop(key, None)
        if entry is None:
            return
        popen = entry["popen"]
        try:
            if getattr(popen, "stdin", None) is not None:
                popen.stdin.close()
        except OSError:
            pass
        popen.terminate()
        try:
            popen.wait(timeout=2)
        except subprocess.TimeoutExpired:
            popen.kill()
            try:
                popen.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        try:
            if entry.get("path"):
                Path(entry["path"]).unlink(missing_ok=True)
        except OSError:
            pass
        log(f"stopped helper {key!r}")

    def stop_all(self):
        for key in list(self.procs):
            self.stop(key)

    def keep_only(self, wanted):
        for key in list(self.procs):
            if key not in wanted:
                self.stop(key)


def sync_ns_controls(state, snap, helpers):
    """DeepFilterNet's / DPDFNet's strength changes live (DeepFilterNet: pw-cli set-param on its
    filter-chain node; DPDFNet: a line on its helper's stdin), so it can be tuned while
    listening -- no restart, no gap.  The value a helper was started with is baked into its
    config; only a different value is pushed, once per change."""
    for box in core.all_boxes(state):
        method = core.ns_method(state, box)
        if method not in core.STRENGTH_METHODS:
            continue
        key = f"ns:{box}:{method}"
        if key not in helpers.procs:
            continue
        want = core.ns_strength(state, box)
        have = helpers.pushed.get(key, helpers.baked.get(key))
        if have is not None and abs(have - want) < 1e-6:
            continue
        if method == "dpdfnet":
            pipe = getattr(helpers.procs[key]["popen"], "stdin", None)
            try:
                pipe.write(f"strength {want:.2f}\n".encode())
                pipe.flush()
            except (OSError, AttributeError, ValueError) as e:
                log(f"DPDFNet {box!r}: setting strength failed: {e}")
            helpers.pushed[key] = want
            continue
        node = snap.by_name.get(core.noise_processor_names(box, "deepfilter")[0])
        if node is None:
            continue
        r = run(["pw-cli", "set-param", str(node.id), "Props",
                 f'{{ params = [ "{DEEPFILTER_STRENGTH_CONTROL}" {want:.2f} ] }}'])
        if r.returncode != 0:
            log(f"DeepFilterNet {box!r}: setting strength failed: {r.stderr.strip()}")
        helpers.pushed[key] = want


_warned_full = set()
_warned_limiter = set()


def deepfilter_plugin(state, box):
    """(plugin path, model) DeepFilterNet runs for a box; the full model falls back to the
    low-latency one when its plugin wasn't built."""
    model = core.ns_model(state, box, "deepfilter", capabilities())
    if model == "full":
        if _DEEPFILTER_FULL_LADSPA_PATH:
            return _DEEPFILTER_FULL_LADSPA_PATH, "full"
        if box not in _warned_full:
            _warned_full.add(box)
            log(f"DeepFilterNet {box!r}: the full model isn't installed (set services.conduit."
                f"noiseSuppression.deepFilterNet.buildFullModel = true) -- using the low-latency one")
    return _DEEPFILTER_LADSPA_PATH, "low-latency"


def sync_helpers(state, helpers):
    wanted = set()
    for box in core.all_boxes(state):
        desc = {"speaker": "Conduit Virtual Speaker", "mic": "Conduit Virtual Mic"}.get(box) or core.box_label(state, box)
        method = core.ns_method(state, box)
        if method in core.NOISE_SUPPRESSION_METHODS:
            key = f"ns:{box}:{method}"
            wanted.add(key)

            model = deepfilter_plugin(state, box)[1] if method == "deepfilter" else (
                core.ns_model(state, box, method, capabilities()) if method == "dpdfnet" else "")

            def make(method=method, box=box, desc=desc, model=model):
                in_name, out_name = core.noise_processor_names(box, method)
                if method == "rnnoise":
                    if not _RNNOISE_LADSPA_PATH:
                        log(f"can't start RNNoise for {box!r} -- CONDUIT_RNNOISE_LADSPA_PATH isn't set "
                            f"(is services.conduit.noiseSuppression.enable on, and rebuilt?)")
                        return None
                    return _rnnoise_config(in_name, out_name, desc)
                if method == "deepfilter":
                    if not _DEEPFILTER_LADSPA_PATH:
                        log(f"can't start DeepFilterNet for {box!r} -- CONDUIT_DEEPFILTER_LADSPA_PATH isn't set "
                            f"(is services.conduit.noiseSuppression.enable on, and rebuilt?)")
                        return None
                    strength = core.ns_strength(state, box)
                    helpers.baked[key] = strength
                    plugin, _m = deepfilter_plugin(state, box)
                    return _deepfilter_config(in_name, out_name, desc, strength, plugin,
                                              "3" if model == "full" else "3 LL")
                if method == "dpdfnet":
                    if not _DPDFNET_PYTHON:
                        log(f"can't start DPDFNet for {box!r} -- CONDUIT_DPDFNET_PYTHON isn't set "
                            f"(is services.conduit.noiseSuppression.dpdfnet.enable on, and rebuilt?)")
                        return None
                    strength = core.ns_strength(state, box)
                    helpers.baked[key] = strength
                    return _dpdfnet_command(in_name, out_name, desc, model, strength)
                return _webrtc_config(in_name, out_name, desc)
            helpers.ensure(key, f"{method}:{model}" if model else method, make)
        if core.limiter_on(state, box):
            _ensure_limiter(state, helpers, wanted, box, desc)
        if core.eq_enabled(state, box):
            eq = core.eq_config(state, box)
            key = f"eq:{box}"
            wanted.add(key)
            helpers.ensure(key, conduit_eq.structure(eq),
                           lambda box=box, desc=desc, eq=eq: conduit_eq.config_text(box, desc, eq, _PREREQ_MODULES))
    for c in state["cells"]:                  # per app / device limiters
        if core.limiter_on(state, c["id"]):
            _ensure_limiter(state, helpers, wanted, c["id"], c["label"])
    for key, box in core.eq_copies(state).items():  # EQs for what skips a conduit (Don't Limit)
        eq = core.eq_config(state, box)
        hkey = f"eqx:{key}"
        wanted.add(hkey)
        desc = f"{core.box_label(state, box)} EQ (not limited)"
        helpers.ensure(hkey, conduit_eq.structure(eq),
                       lambda key=key, desc=desc, eq=eq: conduit_eq.config_text(key, desc, eq, _PREREQ_MODULES))
    helpers.keep_only(wanted)


class EqControl:
    """Pushes frequency / Q / gain changes into running equalisers without restarting them.

    A push takes a moment to show up in pw-dump, and while a handle is being dragged the
    wanted values change every few hundred ms -- that is not a failed push.  Only values that
    stay unchanged AND keep not showing up for a while count as "this PipeWire ignores live
    updates", and only then is the helper restarted with the values baked in (a restart
    recreates its nodes, which drops anything attached to them, e.g. the GUI's analyser)."""
    SETTLE_S = 2.0       # how long a push may take to be reported back before it is re-sent
    MAX_TRIES = 4        # re-sends of the same values before restarting (~8 s of no effect)

    def __init__(self):
        self.sent = {}       # box -> controls last pushed
        self.sent_at = {}    # box -> when they were pushed
        self.tries = {}      # box -> re-sends of unchanged values that didn't stick
        self.blind = set()   # boxes already restarted once for this: push without verifying

    @staticmethod
    def _close(have, want) -> bool:
        try:
            have = float(have)
        except (TypeError, ValueError):
            return False
        return abs(have - want) <= 1e-3 + 2e-5 * abs(want)       # PipeWire reports float32

    def _forget(self, box):
        for d in (self.sent, self.sent_at, self.tries):
            d.pop(box, None)

    def sync(self, state, snap, helpers, now=None):
        now = time.monotonic() if now is None else now
        for key, box in core.eq_copies(state).items():   # copies follow their conduit's EQ live
            ein = snap.by_name.get(conduit_eq.node_names(key)[0])
            want = conduit_eq.controls(core.eq_config(state, box))
            if ein is None:
                self.sent.pop(key, None)
                continue
            if self.sent.get(key) != want:
                run(["pw-cli", "set-param", str(ein.id), "Props", conduit_eq.set_param_arg(want)])
                self.sent[key] = want
        for box in core.all_boxes(state):
            if not core.eq_enabled(state, box):
                self._forget(box)
                continue
            ein, eout = core.eq_nodes(state, box, snap)
            if ein is None:
                continue
            want = conduit_eq.controls(core.eq_config(state, box))
            carrier = next((n for n in (ein, eout) if n.controls and "eq_pre:Gain" in n.controls), None)
            if box in self.blind:
                carrier = None       # this PipeWire doesn't report pushes back: never restart again
            if carrier is not None:
                diff = {k: v for k, v in want.items() if not self._close(carrier.controls.get(k), v)}
                if not diff:
                    self.tries.pop(box, None)
                    self.sent[box] = want
                    continue
                target = carrier
                if self.sent.get(box) == want:
                    if now - self.sent_at.get(box, now) < self.SETTLE_S:
                        continue                          # just pushed: give it time to show up
                    self.tries[box] = self.tries.get(box, 0) + 1
                    if self.tries[box] > self.MAX_TRIES:
                        log(f"equaliser {box!r}: live update didn't apply, restarting helper")
                        helpers.stop(f"eq:{box}")
                        helpers.last_start.pop(f"eq:{box}", None)
                        self._forget(box)
                        self.blind.add(box)
                        continue
                else:
                    self.tries.pop(box, None)             # new values (a drag in progress): fresh push
            else:
                if self.sent.get(box) == want:
                    continue
                diff, target = want, ein
            r = run(["pw-cli", "set-param", str(target.id), "Props", conduit_eq.set_param_arg(diff)])
            if r.returncode != 0:
                log(f"equaliser {box!r}: set-param failed: {r.stderr.strip()}")
            self.sent[box] = want
            self.sent_at[box] = now


# ---------------------------------------------------------------------------
# links
# ---------------------------------------------------------------------------

def pw_link(o, i):
    r = run(["pw-link", str(o), str(i)])
    err = r.stderr.strip().lower()
    if r.returncode != 0 and "already linked" not in err and "file exists" not in err:
        log(f"pw-link {o} {i} failed: {r.stderr.strip()}")
    else:
        log(f"linked {o} -> {i}")


def pw_unlink(o, i):
    run(["pw-link", "-d", str(o), str(i)])
    log(f"unlinked {o} -> {i}")


def _load_link_cache(snap):
    """Node pairs managed last cycle, stored by node NAME (ids are reused across PipeWire
    restarts -- an id-based cache could prune links between unrelated nodes after a reboot)."""
    try:
        data = json.loads(core.LINK_CACHE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError, OSError):
        return set()
    ids = {}
    for n in snap.nodes.values():
        ids.setdefault(n.name, []).append(n.id)
    out = set()
    for p in data if isinstance(data, list) else []:
        if isinstance(p, list) and len(p) == 2 and all(isinstance(x, str) for x in p):
            for a in ids.get(p[0], ()):
                for b in ids.get(p[1], ()):
                    out.add((a, b))
    return out


_last_cache_written = None


def _save_link_cache(pairs, snap):
    global _last_cache_written
    names = sorted({(snap.nodes[a].name, snap.nodes[b].name) for a, b in pairs
                    if a in snap.nodes and b in snap.nodes})
    if names == _last_cache_written:
        return
    try:
        core.LINK_CACHE_FILE.write_text(json.dumps([list(p) for p in names]))
        _last_cache_written = names
    except OSError:
        pass


class StreamMoves:
    """Apps WirePlumber plays straight to a limited output are *retargeted* to the limiter
    (WirePlumber's own "target.object", what moving an app in the volume settings does) --
    removing their link isn't enough, WirePlumber just puts it back.  Each move is remembered
    (~/.config/conduit/.limiter_moves.json) and undone -- back to the output it was playing to --
    when that limiter goes away (turned off, deleted)."""

    FILE_NAME = ".limiter_moves.json"

    def __init__(self):
        self.path = core.CONFIG_DIR / self.FILE_NAME
        try:
            raw = json.loads(self.path.read_text())
            self.moved = {int(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            self.moved = {}

    def _save(self):
        try:
            core.atomic_write_json(self.path, {str(k): v for k, v in self.moved.items()})
        except OSError:
            pass

    def sync(self, plan, snap):
        changed = False
        for sid, (to, frm, via, restore) in plan.redirects.items():
            m = self.moved.get(sid)
            now = getattr(snap, "targets", {}).get(sid)
            dest = snap.by_name.get(to)
            if m is not None and m.get("to") == to and now in (None, to, str(dest.id) if dest else to):
                continue                            # (moved elsewhere since -- by Plasma, say: again)
            node = snap.nodes.get(sid)
            r = run(["pw-metadata", str(sid), "target.object", to])
            if r.returncode == 0:
                log(f"limiter: {node.display_label if node else sid!r} -> {to} (was going straight to {frm})")
                self.moved[sid] = {"to": to, "from": (m or {}).get("from", frm), "via": via,
                                   "restore": restore, "name": node.name if node else ""}
                changed = True
        for sid, m in list(self.moved.items()):
            node = snap.nodes.get(sid)
            if node is None or (m.get("name") and node.name != m["name"]):
                del self.moved[sid]                 # the app's gone (ids aren't reused for it)
                changed = True
            elif m.get("via", m["to"]) not in plan.active_limiters or sid in plan.unredirects:
                if m.get("restore", True):          # back where it was; a duplicate stays fixed
                    run(["pw-metadata", str(sid), "target.object", m["from"]])
                    log(f"limiter off / excluded: {node.display_label!r} back to {m['from']}")
                del self.moved[sid]
                changed = True
        if changed:
            self._save()


def reconcile(plan, snap):
    prunable = plan.managed_pairs | _load_link_cache(snap)
    for o, i in snap.links:
        no, ni = snap.port_owner.get(o), snap.port_owner.get(i)
        if (o, i) in plan.forbidden or no in plan.blocked_nodes or ni in plan.blocked_nodes:
            pw_unlink(o, i)
    # new links before old ones go: a moved link never leaves a gap (or a stream with no link
    # for WirePlumber to "fix")
    for o, i in plan.desired:
        if (o, i) not in snap.links:
            pw_link(o, i)
    for o, i in snap.links:
        no, ni = snap.port_owner.get(o), snap.port_owner.get(i)
        if (o, i) in plan.forbidden or no in plan.blocked_nodes or ni in plan.blocked_nodes:
            continue
        if (no, ni) in prunable and (o, i) not in plan.desired:
            pw_unlink(o, i)
    _save_link_cache(plan.managed_pairs, snap)


def enforce_defaults(snap, mic_default, slow):
    vs = snap.by_name.get(core.VIRTUAL_SPEAKER)
    target = mic_default or snap.by_name.get(core.VIRTUAL_MIC)
    known = bool(snap.defaults)
    if vs and ((known and snap.defaults.get("sink") != vs.name) or (not known and slow)):
        run(["wpctl", "set-default", str(vs.id)])
    if target and ((known and snap.defaults.get("source") != target.name) or (not known and slow)):
        run(["wpctl", "set-default", str(target.id)])


def _master_cache_path():
    return core.CONFIG_DIR / MASTER_CACHE_FILE_NAME


def _load_master_cache():
    try:
        d = json.loads(_master_cache_path().read_text())
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _hub_node_name(box):
    if box == "speaker":
        return core.VIRTUAL_SPEAKER
    if box == "mic":
        return core.VIRTUAL_MIC
    return core.custom_node_name(box.split(".", 1)[1])


def mute_chain(state, box, snap, mic_default=None):
    """(front node, [every node of the box's chain]).  The front is the node the system and
    KDE Plasma's tray see as the device -- for the mic that's the default source, i.e. the
    noise suppressor's / equaliser's output when they're on -- so Conduit's mute lives there,
    where the tray's mute button can see and undo it.  The rest of the chain stays unmuted."""
    base = snap.by_name.get(_hub_node_name(box))
    chain = [base, *core.eq_nodes(state, box, snap)]
    m = core.ns_method(state, box)
    if m in core.NOISE_SUPPRESSION_METHODS:
        chain += [snap.by_name.get(n) for n in core.noise_processor_names(box, m)]
    chain = [n for n in dict.fromkeys(chain) if n is not None]
    front = base
    if box == "mic" and mic_default is not None and mic_default in chain:
        front = mic_default
    return front, chain


def _persist_mute(box, muted):
    """Write one hub's mute into state.json (re-read first so a GUI edit isn't overwritten)."""
    raw = core.read_raw_state()
    if not isinstance(raw, dict) or core.is_v1(raw):
        return
    if box in ("speaker", "mic"):
        hub = raw.get(box)
    else:
        cid = box.split(".", 1)[1]
        hub = next((c for c in (raw.get("custom") or {}).get("conduits", [])
                    if isinstance(c, dict) and str(c.get("id")) == cid), None)
    if not isinstance(hub, dict):
        return
    hub["muted"] = bool(muted)
    try:
        core.atomic_write_json(core.STATE_FILE, raw)
    except OSError as e:
        log(f"couldn't save the mute: {e}")


MUTE_HOLD_S = 8.0     # a node's first seconds: its mute is set, not adopted (WirePlumber restores)


def sync_mutes(state, snap, applied, slow, mic_default=None, now=None):
    """One mute per Conduit device, wherever it was pressed.

    - Muted outside Conduit (KDE Plasma's tray, volume keys, pavucontrol) -- on the front node
      or anywhere in the chain: that becomes Conduit's mute (saved, so the app shows it and its
      Unmute works) instead of being fought or, on a node nobody unmutes, left silent for good.
    - Then it's applied to the front node only; every other node of the chain is unmuted.
    - For MUTE_HOLD_S after a node appears (a reboot, a helper restart) Conduit's mute is
      enforced, not adopted: WirePlumber re-applies a mute it saved a moment after the node
      appears, and that stale mute must not become Conduit's."""
    now = time.monotonic() if now is None else now
    for box in core.all_boxes(state):
        hub = core.hub_config(state, box)
        if not hub:
            continue
        front, chain = mute_chain(state, box, snap, mic_default)
        if front is None:
            continue
        for n in chain:
            applied.seen_at.setdefault(n.id, now)
        flipped = [n for n in chain if n.mute is not None and n.id in applied.mute
                   and bool(n.mute) != applied.mute[n.id] and now - applied.seen_at[n.id] >= MUTE_HOLD_S]
        if flipped:
            n = flipped[0]
            if bool(n.mute) != bool(hub.get("muted")):
                hub["muted"] = bool(n.mute)
                log(f"mute: {n.display_label!r} was {'muted' if n.mute else 'unmuted'} outside Conduit "
                    f"(system tray?) -> {core.box_label(state, box)} {'muted' if n.mute else 'unmuted'}")
                _persist_mute(box, hub["muted"])
        want = bool(hub.get("muted"))
        for n in chain:
            applied.set_mute(n, want if n is front else False, force=slow or n.id not in applied.mute)


def enforce_master_controls(state, snap, applied, slow, mic_default=None, now=None):
    """Master volume: 1.0 means "leave the device's volume alone" -- except right after it was
    something else, when it is put back to 1.0 once (remembered across restarts)."""
    boosted = _load_master_cache()
    changed = False
    hubs = [(core.VIRTUAL_SPEAKER, state["speaker"]), (core.VIRTUAL_MIC, state["mic"])]
    hubs += [(core.custom_node_name(c["id"]), c) for c in state["custom"]["conduits"]]
    for name, hub in hubs:
        node = snap.by_name.get(name)
        if node is None:
            continue
        volume = hub["volume"]
        if volume != 1.0:
            applied.set_volume(node, volume, MASTER_VOLUME_BOOST_LIMIT, force=slow)
            if boosted.get(name) != volume:
                boosted[name] = volume
                changed = True
        elif name in boosted:
            applied.set_volume(node, 1.0, MASTER_VOLUME_BOOST_LIMIT, force=True)
            del boosted[name]
            changed = True
    sync_mutes(state, snap, applied, slow, mic_default, now)
    if changed:
        try:
            core.atomic_write_json(_master_cache_path(), boosted)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# events
# ---------------------------------------------------------------------------

class EventEngine:
    """Watches every cell that has events.  The first observation of a cell is only a
    baseline (events never fire for what already existed when the daemon started)."""

    def __init__(self, hold=ACTIVE_HOLD_SECONDS):
        self.hold = hold
        self.seen = {}      # cell id -> {"exists", "active", "pending", "since"}

    def step(self, state, snap, now=None):
        now = time.monotonic() if now is None else now
        fired = []
        for cell in state["cells"]:
            if not cell.get("events"):
                continue
            nodes = core.cell_all_nodes(state, cell["id"], snap)
            exists = bool(nodes)
            active = any(n.running for n in nodes)
            prev = self.seen.get(cell["id"])
            if prev is None:
                self.seen[cell["id"]] = {"exists": exists, "active": active, "pending": active, "since": now}
                continue
            if exists != prev["exists"]:
                fired.append((cell, "created" if exists else "deleted"))
                prev["exists"] = exists
            if active != prev["pending"]:
                prev["pending"], prev["since"] = active, now
            if prev["pending"] != prev["active"] and now - prev["since"] >= self.hold:
                prev["active"] = prev["pending"]
                fired.append((cell, "active" if prev["active"] else "inactive"))
        live_ids = {c["id"] for c in state["cells"]}
        for cid in list(self.seen):
            if cid not in live_ids:
                del self.seen[cid]
        return fired

    @staticmethod
    def apply(state, fired):
        """Apply outcomes to the in-memory state and persist only the block flags, re-reading the
        file first so a concurrent GUI edit isn't overwritten wholesale."""
        changes = {}
        for cell, kind in fired:
            for ev in cell.get("events", []):
                if ev.get("kind") != kind:
                    continue
                for target, action in ev.get("outcomes", {}).items():
                    changes[target] = action == "block"
                    log(f"event: {cell['label']!r} {core.EVENT_KIND_LABELS[kind].lower()} -> {action} {target}")
        if not changes:
            return False
        changed = False
        for c in state["cells"]:
            if c["id"] in changes and c.get("blocked", False) != changes[c["id"]]:
                c["blocked"] = changes[c["id"]]
                changed = True
        if not changed:
            return False
        raw = core.read_raw_state()
        if not isinstance(raw, dict) or core.is_v1(raw):
            return True
        for c in raw.get("cells", []):
            if isinstance(c, dict) and c.get("id") in changes:
                c["blocked"] = changes[c["id"]]
        try:
            core.atomic_write_json(core.STATE_FILE, raw)
        except OSError as e:
            log(f"couldn't persist event blocks: {e}")
        return True


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

class VolumeMemory:
    """Remembers the volume and mute of every device (as KDE Plasma's volume applet shows them)
    and puts them back when the device appears again -- after a reboot, a profile switch, a
    Bluetooth reconnect, WirePlumber restoring something stale.

    - a device seen for the first time in this run is *restored* (if remembered) and, for
      RESTORE_S seconds, held there: WirePlumber applies its own idea of the volume a moment
      after a node appears, and that must not win
    - after that, a change is the user's (Plasma's slider, volume keys) and is remembered --
      unless the device's volume is locked (daemon.volume_locks), then it is undone
    Stored in ~/.config/conduit/.volume_memory.json by node name."""
    RESTORE_S = 8.0
    TOLERANCE = 0.005
    SAVE_EVERY_S = 1.0

    def __init__(self, path=None):
        self.path = path
        self.mem = {}
        self.first_seen = {}      # node id -> monotonic time it appeared
        self.restoring = set()    # node ids that appeared with a remembered volume (held a while)
        self.hub_vol = {}         # Conduit node name -> its Conduit volume last cycle
        self.quiet_until = {}     # node name -> ignore until (Conduit just set its volume itself)
        self.dirty = False
        self.saved_at = 0.0
        self._loaded = False

    def _file(self):
        return self.path or (core.CONFIG_DIR / VOLUME_MEMORY_FILE_NAME)

    def load(self):
        self._loaded = True
        try:
            raw = json.loads(self._file().read_text())
        except (OSError, ValueError):
            raw = {}
        self.mem = {k: v for k, v in raw.items() if isinstance(v, dict) and isinstance(v.get("volume"), (int, float))}

    def save(self, now):
        if not self.dirty or now - self.saved_at < self.SAVE_EVERY_S:
            return
        try:
            core.atomic_write_json(self._file(), self.mem)
            self.dirty = False
            self.saved_at = now
        except OSError:
            pass

    @staticmethod
    def _tracks_mute(node):
        """Conduit's own devices' mute is Conduit's setting (state.json, sync_mutes), never
        remembered here: a remembered mute would come back on every restart / reboot."""
        return node.mute is not None and not node.is_ours

    def _differs(self, node, want):
        return (abs(node.volume - want["volume"]) > self.TOLERANCE
                or (self._tracks_mute(node) and bool(node.mute) != bool(want.get("mute", False))))

    def _apply(self, node, want):
        run(["wpctl", "set-volume", str(node.id), f"{want['volume']:.4f}"])
        if self._tracks_mute(node) and bool(node.mute) != bool(want.get("mute", False)):
            run(["wpctl", "set-mute", str(node.id), "1" if want.get("mute") else "0"])

    def sync(self, state, snap, now=None):
        now = time.monotonic() if now is None else now
        cfg = state.get("daemon") or {}
        if not cfg.get("volume_memory", True):
            return
        if not self._loaded:
            self.load()
        locks = set(cfg.get("volume_locks") or [])
        for nid in [k for k in self.first_seen if k not in snap.nodes]:
            del self.first_seen[nid]
            self.restoring.discard(nid)
        # a Conduit hub whose Conduit volume just changed: the daemon itself is moving that
        # node's volume (master volume / back to 1.0) -- not a change to remember or undo
        hubs = {core.VIRTUAL_SPEAKER: state["speaker"], core.VIRTUAL_MIC: state["mic"]}
        hubs.update({core.custom_node_name(c["id"]): c for c in state["custom"]["conduits"]})
        for name, hub in hubs.items():
            v = float(hub.get("volume", 1.0))
            if name in self.hub_vol and self.hub_vol[name] != v:
                self.quiet_until[name] = now + 4.0
            self.hub_vol[name] = v
        for node in snap.nodes.values():
            if node.volume is None or not core.remembers_volume(state, node):
                continue
            if now < self.quiet_until.get(node.name, -1.0):
                continue
            want = self.mem.get(node.name)
            new = node.id not in self.first_seen
            if new:
                self.first_seen[node.id] = now
                if want is not None:
                    self.restoring.add(node.id)
            holding = node.id in self.restoring and now - self.first_seen[node.id] < self.RESTORE_S
            if want is not None and (holding or node.name in locks):
                if self._differs(node, want):
                    if new or node.name in locks:
                        why = "restoring" if new else "holding locked"
                        log(f"volume: {why} {node.display_label!r} at {want['volume']:.2f}"
                            + (" (muted)" if want.get("mute") and not node.is_ours else ""))
                    self._apply(node, want)
                continue
            cur = {"volume": round(float(node.volume), 4), "mute": bool(node.mute) and not node.is_ours}
            if want is None or self._differs(node, want):
                self.mem[node.name] = {**cur, "label": node.display_label}
                self.dirty = True
        self.save(now)


class Runtime:
    def __init__(self):
        self.loops = set()
        self.helper_epoch = None
        self.events = EventEngine()
        self.helpers = Helpers()
        self.applied = Applied()
        self.eq = EqControl()
        self.volumes = VolumeMemory()
        self.moves = StreamMoves()
        self.doubled = {}                   # (app, output, ways) -> cycles in a row seen


def print_inventory(snap):
    log(f"node inventory ({len(snap.nodes)} nodes):")
    for n in sorted(snap.nodes.values(), key=lambda n: n.display_label.lower()):
        log(f"  {n.display_label!r} (name={n.name!r} class={n.media_class!r} "
            f"in_ports={len(n.input_ports)} out_ports={len(n.output_ports)} "
            f"client_id={n.client_id} state={n.state})")


def _was_linked(state, snap, l) -> bool:
    """Is the configured link `l` (now refused as a loop) currently live in the graph?"""
    srcs = {n.id for n in core.cell_nodes(state, l["src"], "out", snap)}
    dsts = {n.id for n in core.cell_nodes(state, l["dst"], "in", snap)}
    return any(snap.port_owner.get(o) in srcs and snap.port_owner.get(i) in dsts for o, i in snap.links)


def run_cycle(state, snap, rt, slow=True, now=None):
    """One reconcile pass.  Returns True when an event changed the config (so the caller
    should run another pass right away)."""
    rt.applied.forget_missing(snap)
    sync_custom_conduits(state, snap)
    sync_soundboards(state, snap, rt.applied, slow)
    sync_gain_nodes(core.gain_specs(state), snap, rt.applied, slow)
    sync_limiters(state, snap, rt.helpers)     # first: a limiter starts at the right ceiling
    sync_helpers(state, rt.helpers)
    sync_ns_controls(state, snap, rt.helpers)
    plan = core.compute_plan(state, snap)
    flush = False
    epoch = state.get("daemon", {}).get("restart_helpers", 0)
    if rt.helper_epoch is None:
        rt.helper_epoch = epoch
    elif epoch != rt.helper_epoch:
        rt.helper_epoch = epoch
        log("restarting EQ / noise suppression helpers (asked by the GUI)")
        flush = True
    if plan.loops != rt.loops:
        for lid in sorted(plan.loops - rt.loops):
            l = core.link_by_id(state, lid)
            if l is not None:
                log(f"not linking {core.cell_label(state, l['src'])} -> {core.cell_label(state, l['dst'])}: "
                    "it would close a feedback loop (constant buzz)")
                flush = flush or _was_linked(state, snap, l)
        rt.loops = set(plan.loops)
    reconcile(plan, snap)
    rt.moves.sync(plan, snap)
    seen = {}
    for key in core.doubled_routes(snap, plan):     # warned once it lasts (not mid-reroute)
        seen[key] = rt.doubled.get(key, 0) + 1
        if seen[key] == 4:
            app, out, ways = key
            log(f"warning: {app!r} reaches {out!r} by {ways} ways -- two copies a few ms apart sound "
                f"thin in the bass / hollow; check its links (an app linked into two conduits that both lead there?)")
    rt.doubled = seen
    if flush:
        # The loop was live before we cut it.  Audio that went round it can blow up to inf /
        # NaN, and a biquad (equaliser) or RNNoise that has swallowed a NaN outputs silence
        # forever -- restart the processing helpers so they start from a clean state.
        for key in list(rt.helpers.procs):
            log(f"restarting helper {key!r}")
            rt.helpers.stop(key)
            rt.helpers.last_start.pop(key, None)
    rt.eq.sync(state, snap, rt.helpers, now)
    enforce_defaults(snap, plan.mic_default, slow)
    enforce_master_controls(state, snap, rt.applied, slow, plan.mic_default, now)
    rt.volumes.sync(state, snap, now)
    fired = rt.events.step(state, snap, now)
    return EventEngine.apply(state, fired) if fired else False


class GraphMonitor(threading.Thread):
    """Runs `pw-dump --monitor` and sets ``wake`` whenever it prints anything, i.e. whenever
    the PipeWire graph changed.  The output itself is discarded -- each cycle takes its own
    fresh, complete `pw-dump`."""

    def __init__(self, wake):
        super().__init__(daemon=True)
        self.wake = wake
        self.alive = False

    def run(self):
        while True:
            try:
                proc = subprocess.Popen(["pw-dump", "--monitor"], stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0)
            except OSError as e:
                log(f"can't start pw-dump --monitor ({e}); falling back to polling")
                time.sleep(10)
                continue
            self.alive = True
            try:
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    self.wake.set()
            except OSError:
                pass
            self.alive = False
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
            time.sleep(2)       # PipeWire restarting: try again shortly


def _state_mtime():
    try:
        return core.STATE_FILE.stat().st_mtime_ns
    except OSError:
        return None


def main():
    core.ensure_config_exists()
    log(f"starting, watching {core.STATE_FILE}")
    write_capabilities()
    rt = Runtime()
    wake = threading.Event()
    monitor = GraphMonitor(wake)
    monitor.start()
    printed = False
    last_text = None                      # the last pw-dump, to skip work when nothing changed
    last_change = time.monotonic()
    last_cycle = last_slow = 0.0
    seen_mtime = object()
    state = core.load_state()
    recent = collections.deque(maxlen=64)
    while True:
        try:
            cfg = state.get("daemon") or core.DEFAULT_DAEMON
            poll = cfg["poll_ms"] / 1000.0        # the "polling rate" setting
            fired = wake.wait(min(0.1, poll / 2))
            if fired and not cfg["instant"]:
                wake.clear()                      # events are switched off: timer only
                fired = False
            now = time.monotonic()
            mtime = _state_mtime()
            state_changed = mtime != seen_mtime
            # Idle cost: with live events (instant mode, monitor running) every change wakes us
            # anyway, so the timed check only has to be a safety net; and once nothing has changed
            # for a while, re-pinning values (wpctl calls) can slow down too.
            if cfg["instant"] and monitor.alive:
                poll = max(poll, SAFETY_POLL_S)
            quiet = now - last_change > QUIET_AFTER
            poll_due = now - last_cycle >= poll
            slow_due = now - last_slow >= (SLOW_INTERVAL_IDLE if quiet else SLOW_INTERVAL)
            if not (fired or state_changed or poll_due):
                continue
            if fired and not state_changed:
                time.sleep(EVENT_DEBOUNCE)
                busy = sum(1 for t in recent if now - t < 5.0) >= BUSY_CYCLES_PER_5S
                gap = BUSY_CYCLE_GAP if busy else MIN_CYCLE_GAP
                wait = gap - (time.monotonic() - last_cycle)
                if wait > 0:
                    time.sleep(wait)
            wake.clear()
            if state_changed:
                seen_mtime = mtime
                state = core.load_state()
            text = core.pw_dump_text(log)
            last_cycle = time.monotonic()
            recent.append(last_cycle)
            if text is not None and text == last_text and not state_changed and not slow_due:
                continue                          # an event that changed nothing we can see
            if text != last_text:
                last_change = last_cycle
            last_text = text
            try:
                snap = core.Snapshot(json.loads(text) if text else [])
            except ValueError as e:
                log(f"pw-dump error: {e}")
                snap = core.Snapshot([])
            if not snap.ok:
                last_slow = last_cycle
                continue
            if not printed:
                print_inventory(snap)
                printed = True
            slow = slow_due or state_changed
            if slow:
                last_slow = last_cycle
            if run_cycle(state, snap, rt, slow=slow):
                wake.set()          # an event blocked / unblocked something: apply it now
        except Exception:
            traceback.print_exc()
            time.sleep(0.5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
