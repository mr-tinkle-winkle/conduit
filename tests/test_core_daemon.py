"""Core + daemon tests against the fake PipeWire.   python3 tests/test_core_daemon.py"""
from __future__ import annotations

import copy
import json
import math
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import conduit_core as core  # noqa: E402
import conduit_daemon as daemon  # noqa: E402
import conduit_eq  # noqa: E402
from fake_pw import standard_graph, fake_spawn, V1_README_STATE  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def use_tmp_config():
    d = Path(tempfile.mkdtemp())
    core.CONFIG_DIR = d
    daemon._last_cache_written = None
    core.STATE_FILE = d / "state.json"
    core.LAYOUT_FILE = d / "layout.json"
    core.LINK_CACHE_FILE = d / ".link_cache.json"
    core.V1_BACKUP_FILE = d / "state.v1.backup.json"
    return d


CLOCK = [1000.0]
daemon._RNNOISE_LADSPA_PATH = "/fake/librnnoise_ladspa.so"
daemon._DEEPFILTER_LADSPA_PATH = "/fake/libdeep_filter_ladspa.so"


def new_runtime(pw):
    """A daemon Runtime whose helper processes are nodes appearing in the fake graph."""
    rt = daemon.Runtime()
    rt.helpers.spawn = fake_spawn(pw)
    return rt


def cycles(pw, n=3, rt=None, slow=True):
    rt = rt or new_runtime(pw)
    for _ in range(n):
        CLOCK[0] += 2.0
        state = core.load_state()
        snap = core.Snapshot(pw.dump())
        daemon.run_cycle(state, snap, rt, slow=slow, now=CLOCK[0])
    return rt


def has_link(pw, a, ach, b, bch):
    try:
        return (pw.port(a, "output", ach), pw.port(b, "input", bch)) in pw.link_set()
    except KeyError:
        return False


def links_between(pw, a, b):
    out = []
    for o, i in pw.link_set():
        if pw.ports[o]["node"] == a and pw.ports[i]["node"] == b:
            out.append((pw.ports[o]["channel"], pw.ports[i]["channel"]))
    return sorted(out)


# ---------------------------------------------------------------- migration
def test_migration():
    st = core.migrate_v1(copy.deepcopy(V1_README_STATE))
    labels = {(c["box"], c["label"]) for c in st["cells"]}
    check(("mic", "Blue Yeti") in labels, "mic input becomes a mic-box cell")
    check(("speaker", "spotify") in labels, "bypass app becomes a speaker-box cell")
    tgt = [c for c in st["cells"] if c["label"] == "Ryzen HD Audio Controller Analog Stereo"]
    check(len(tgt) == 1 and tgt[0]["speaker"], "bypass destination and output share one speaker cell")
    yeti = next(c for c in st["cells"] if c["label"] == "Blue Yeti")
    ylinks = [l for l in st["links"] if l["src"] == yeti["id"]]
    check(len(ylinks) == 4, "mono entry -> every port to every port (4 links)")
    sp = next(c for c in st["cells"] if c["label"] == "spotify")
    anti = [l for l in st["links"] if l["src"] == sp["id"] and l["dst"] == core.HUB_SPEAKER]
    check(len(anti) == 1 and anti[0]["blocked"] and anti[0]["anti"] and anti[0]["src_port"] == "*",
          "bypass gets a default anti-link to the Virtual Speaker")
    direct = [l for l in st["links"] if l["src"] == sp["id"] and l["dst"] == tgt[0]["id"]]
    check(len(direct) == 2 and all(l["volume"] == 1.5 for l in direct), "bypass -> direct per-port links keep volume")
    p4 = next(c for c in st["cells"] if c["label"] == "P4next Analog Stereo")
    check(p4["box"] == "custom.1" and all(l["blocked"] for l in st["links"] if l["src"] == p4["id"]),
          "disabled entry -> blocked links, in its conduit's box")
    vc = next(c for c in st["cells"] if c["label"] == "vencord-screen-share")
    check(vc["auto_detect"]["same_app"] and vc["auto_detect"]["anti_keyword_text"] == "mic", "auto-detect kept on cell")
    check(st["mic"]["noise_suppression"] == "rnnoise" and st["custom"]["conduits"][0]["enabled"], "hub settings kept")
    again = core.migrate_v1(copy.deepcopy(V1_README_STATE))
    check(again == st, "migration is deterministic")
    check(core.normalize(json.loads(json.dumps(st))) == st, "v2 round-trips through normalize")


def test_ensure_migrates_file():
    d = use_tmp_config()
    core.STATE_FILE.write_text(json.dumps(V1_README_STATE))
    core.ensure_config_exists()
    raw = json.loads(core.STATE_FILE.read_text())
    check(raw.get("version") == 2, "v1 file rewritten as v2")
    check(json.loads(core.V1_BACKUP_FILE.read_text()) == V1_README_STATE, "v1 backup kept")


# ---------------------------------------------------------------- daemon
def test_daemon_routing():
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    core.save_state(core.migrate_v1(copy.deepcopy(V1_README_STATE)))
    cycles(pw, 4)

    check(links_between(pw, ids["chromium"], ids["vspk"]) == [("FL", "FL"), ("FR", "FR")], "Chromium -> Virtual Speaker")
    check(links_between(pw, ids["spotify"], ids["vspk"]) == [], "bypass anti-link prunes WirePlumber's spotify -> vspk")
    gain = pw.node_by_name(core.gain_node_name(
        next(l for l in core.load_state()["links"] if l["dst_port"] == "FL" and core.cell_label(core.load_state(), l["src"]) == "spotify" and not l["blocked"])["id"]))
    check(gain is not None, "volume 1.5 link has a gain node")
    check(pw.volumes.get(gain) == 1.5, "gain node pinned to 1.5")
    check(links_between(pw, ids["spotify"], gain) == [("FL", "MONO")], "spotify FL -> gain")
    check(links_between(pw, gain, ids["ryzen_sink"]) == [("MONO", "FL")], "gain -> Ryzen FL")
    check(links_between(pw, ids["vspk"], ids["ryzen_sink"]) == [("FL", "FL"), ("FR", "FR")], "vspk monitor -> Ryzen sink (not the source)")
    check(links_between(pw, ids["yeti"], ids["vmic"]) == [("MONO", "FL"), ("MONO", "FR")], "mono Yeti fans out to both mic channels")
    ns_in = pw.node_by_name(core.noise_processor_names("mic", "rnnoise")[0])
    ns_out = pw.node_by_name(core.noise_processor_names("mic", "rnnoise")[1])
    check(links_between(pw, ids["vmic"], ns_in) == [("FL", "FL"), ("FR", "FR")], "vmic -> rnnoise splice")
    check(pw.defaults and pw.defaults[-1] == ns_out, "default source = processor output")
    base = pw.node_by_name("conduit_custom_1")
    tap = pw.node_by_name("conduit_custom_1_mic")
    check(base is not None and tap is not None, "custom conduit + mic tap created")
    wi, wo = (pw.node_by_name(n) for n in core.noise_processor_names("custom.1", "webrtc"))
    check(links_between(pw, base, wi) and links_between(pw, wo, tap), "custom: base -> webrtc -> tap")
    check(links_between(pw, ids["p4"], base) == [], "blocked (disabled) entry not linked")
    check(links_between(pw, ids["vspk"], ids["vencord"]) == [("FL", "FL"), ("FR", "FR")], "vspk -> vencord")
    check(links_between(pw, ids["vmic"], ids["obs"]) == [("FL", "FL"), ("FR", "FR")], "unmanaged WirePlumber link left alone")
    # hub to hub (the List editor's "Virtual Speaker (Speaker)" entry in a conduit's Output)
    st = core.load_state()
    for ch in ("FL", "FR"):
        core.new_link(st, core.hub_custom("1"), ch, core.HUB_SPEAKER, ch)
        core.new_link(st, core.HUB_SPEAKER, ch, core.hub_custom("1"), ch)
    core.save_state(st)
    cycles(pw, 3)
    check(links_between(pw, base, ids["vspk"]) == [("FL", "FL"), ("FR", "FR")], "custom conduit hub -> Virtual Speaker (first link wins)")
    # ...but not both ways round: that's a feedback loop (a constant buzz at rate/quantum Hz)
    check(links_between(pw, ids["vspk"], base) == [], "the link back (Virtual Speaker -> conduit) is refused: feedback loop")
    plan = core.compute_plan(core.load_state(), core.Snapshot(pw.dump()))
    back = [l["id"] for l in core.load_state()["links"] if l["src"] == core.HUB_SPEAKER and l["dst"] == core.hub_custom("1")]
    check(back and set(back) <= plan.loops, "the plan names the refused links")
    # a loop through a helper (equaliser) is caught too
    st = core.load_state()
    st["links"] = [l for l in st["links"] if l["id"] not in back]
    core.save_state(st)
    cycles(pw, 2)
    plan = core.compute_plan(core.load_state(), core.Snapshot(pw.dump()))
    check(not plan.loops, "no loop once it's removed")


def test_per_port_and_blocks():
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    chrome = core.new_cell(st, "Chromium", "speaker")
    core.new_link(st, chrome["id"], "FL", core.HUB_SPEAKER, "FL")
    core.save_state(st)
    cycles(pw, 3)
    check(links_between(pw, ids["chromium"], ids["vspk"]) == [("FL", "FL")], "per-port link: only FL, WirePlumber's FR pruned")

    st = core.load_state()
    obs = core.new_cell(st, "OBS", "mic")
    obs["blocked"] = True
    core.save_state(st)
    cycles(pw, 2)
    check(links_between(pw, ids["vmic"], ids["obs"]) == [], "blocked cell: every link of the node removed")

    st = core.load_state()
    sp = core.new_cell(st, "spotify", "speaker")
    core.new_link(st, sp["id"], "FR", core.HUB_SPEAKER, "FR", blocked=True)
    core.save_state(st)
    cycles(pw, 2)
    check(links_between(pw, ids["spotify"], ids["vspk"]) == [("FL", "FL")], "blocked per-port link prunes just that pair")

    # remove the Chromium link -> undone once through the link cache (even across a 'restart')
    st = core.load_state()
    core.remove_links(st, [l["id"] for l in st["links"] if l["src"] == chrome["id"]])
    core.save_state(st)
    cycles(pw, 1)
    check(links_between(pw, ids["chromium"], ids["vspk"]) == [], "removed link undone via link cache")

    # cell volume x link volume
    st = core.load_state()
    sp = core.cell_by_id(st, sp["id"])
    sp["volume"] = 2.0
    l = core.new_link(st, sp["id"], "FL", core.HUB_SPEAKER, "FL", volume=0.25)
    core.save_state(st)
    cycles(pw, 3)
    g = pw.node_by_name(core.gain_node_name(l["id"]))
    check(g is not None and pw.volumes.get(g) == 0.5, "effective gain = cell 2.0 x link 0.25")

    # hub disabled -> its links go
    st = core.load_state()
    st["speaker"]["enabled"] = False
    core.save_state(st)
    cycles(pw, 2)
    check(links_between(pw, g, ids["vspk"]) == [], "disabled hub: links into it removed")


def test_events():
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    obs = core.new_cell(st, "OBS", "mic")
    sp = core.new_cell(st, "spotify", "speaker")
    obs["events"] = [{"kind": "active", "outcomes": {sp["id"]: "block"}},
                     {"kind": "inactive", "outcomes": {sp["id"]: "unblock"}}]
    core.save_state(st)
    ev = cycles(pw, 3)
    check(not core.cell_by_id(core.load_state(), sp["id"])["blocked"], "no event for a device already idle at start")
    pw.nodes[ids["obs"]]["state"] = "running"
    cycles(pw, 1, ev)
    check(not core.cell_by_id(core.load_state(), sp["id"])["blocked"], "active is debounced (1 poll isn't enough)")
    cycles(pw, 3, ev)
    check(core.cell_by_id(core.load_state(), sp["id"])["blocked"], "OBS active -> spotify blocked (persisted)")
    check(links_between(pw, ids["spotify"], ids["vspk"]) == [], "...and silenced")
    pw.nodes[ids["obs"]]["state"] = "idle"
    cycles(pw, 3, ev)
    check(not core.cell_by_id(core.load_state(), sp["id"])["blocked"], "OBS inactive -> spotify unblocked")

    st = core.load_state()
    core.cell_by_id(st, obs["id"])["events"] = [{"kind": "deleted", "outcomes": {sp["id"]: "block"}},
                                                {"kind": "created", "outcomes": {sp["id"]: "unblock"}}]
    core.save_state(st)
    ev = cycles(pw, 2)
    pw.remove_node(ids["obs"])
    cycles(pw, 1, ev)
    check(core.cell_by_id(core.load_state(), sp["id"])["blocked"], "OBS deleted -> spotify blocked")
    pw.add_node("OBS", "OBS (Desktop Audio)", "Stream/Input/Audio", app="OBS", ins=("FL", "FR"), state="idle")
    cycles(pw, 1, ev)
    check(not core.cell_by_id(core.load_state(), sp["id"])["blocked"], "OBS created -> spotify unblocked")


def test_unmanaged_and_liveness():
    use_tmp_config()
    pw, ids = standard_graph()
    st = core.default_state()
    chrome = core.new_cell(st, "Chromium", "speaker")
    l1 = core.new_link(st, chrome["id"], "FL", core.HUB_SPEAKER, "FL")
    l2 = core.new_link(st, core.HUB_SPEAKER, "FL", core.new_cell(st, "OBS", "speaker")["id"], "FL")
    snap = core.Snapshot(pw.dump())
    plan = core.compute_plan(st, snap)
    check(core.link_live(plan, snap, l1["id"]), "existing link reads as live")
    check(not core.link_live(plan, snap, l2["id"]), "configured-but-missing link reads as pending")
    um = core.unmanaged_links(st, snap, plan)
    owners = {(snap.nodes[snap.port_owner[o]].display_label, snap.nodes[snap.port_owner[i]].display_label) for o, i in um}
    check(("spotify", "Conduit Virtual Speaker") in owners, "WirePlumber's spotify -> vspk listed as unmanaged")
    check(("Chromium", "Conduit Virtual Speaker") in owners, "Chromium FR (not configured) listed as unmanaged")
    check(len([1 for o, i in um if snap.port_owner[o] == ids["chromium"]]) == 1, "configured Chromium FL not listed")


def test_ns_toggle_moves_links():
    st = core.default_state()
    discord = core.new_cell(st, "Discord", "mic")
    core.new_link(st, core.HUB_MIC, "FL", discord["id"], "FL")
    core.set_noise_suppression(st, "mic", "rnnoise")
    check(st["links"][0]["src"] == core.NS_MIC, "turning NS on moves mic outputs to the processor")
    core.set_noise_suppression(st, "mic", "none")
    check(st["links"][0]["src"] == core.HUB_MIC, "...and back")


def test_remove_bypass_removes_anti():
    st = core.migrate_v1(copy.deepcopy(V1_README_STATE))
    sp = next(c for c in st["cells"] if c["label"] == "spotify")
    direct = [l["id"] for l in st["links"] if l["src"] == sp["id"] and not l["blocked"]]
    core.remove_links(st, direct)
    check(not any(l["src"] == sp["id"] for l in st["links"]), "deleting the bypass links removes its auto anti-link")


def test_gain_prunes_direct_path():
    """The doubling bug: WirePlumber's own stream -> default-sink link next to a gained link."""
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    chrome = core.new_cell(st, "Chromium", "speaker")
    for ch in ("FL", "FR"):
        core.new_link(st, chrome["id"], ch, core.HUB_SPEAKER, ch, volume=0.5)
    core.save_state(st)
    rt = cycles(pw, 3)
    check(links_between(pw, ids["chromium"], ids["vspk"]) == [], "gained link: WirePlumber's direct link is pruned (no doubling)")
    # WirePlumber rescans and puts the direct link back; a fast (event) cycle removes it again
    for ch in ("FL", "FR"):
        pw.link(pw.port(ids["chromium"], "output", ch), pw.port(ids["vspk"], "input", ch))
    n_cmds = len(pw.log)
    cycles(pw, 1, rt, slow=False)
    check(links_between(pw, ids["chromium"], ids["vspk"]) == [], "re-made direct link removed on the next event cycle")
    extra = [c for c in pw.log[n_cmds:] if c[0] == "wpctl"]
    check(not extra, f"event cycle issues no wpctl calls (no feedback loop) {extra[:2]}")
    n_cmds = len(pw.log)
    cycles(pw, 2, rt, slow=False)
    acts = [c for c in pw.log[n_cmds:] if c[0] != "pw-dump"]
    check(not acts, f"a settled graph produces no commands at all {acts[:2]}")


def test_equaliser():
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    ry = core.new_cell(st, "Ryzen HD Audio Controller Analog Stereo", "speaker", speaker=True)
    for ch in ("FL", "FR"):
        core.new_link(st, core.HUB_SPEAKER, ch, ry["id"], ch)
    st["speaker"]["eq"] = {"enabled": True, "preamp": -3.0,
                           "bands": [{"type": "peaking", "freq": 1000, "q": 1.0, "gain": 4.0, "enabled": True}]}
    core.save_state(st)
    rt = cycles(pw, 3)
    ein, eout = (pw.node_by_name(n) for n in conduit_eq.node_names("speaker"))
    check(ein is not None and eout is not None, "EQ helper started for the speaker hub")
    check(links_between(pw, ids["vspk"], ein) == [("FL", "FL"), ("FR", "FR")], "hub -> EQ in")
    check(links_between(pw, eout, ids["ryzen_sink"]) == [("FL", "FL"), ("FR", "FR")], "EQ out -> speaker")
    check(links_between(pw, ids["vspk"], ids["ryzen_sink"]) == [], "no un-equalised path next to it")
    check(pw.controls[ein].get("eq_b1:Gain") == 4.0 and pw.controls[ein].get("eq_pre:Gain") == -3.0, "config carries band + preamp")
    # live tweak: same structure -> set-param, no restart
    st = core.load_state()
    st["speaker"]["eq"]["bands"][0].update(freq=2500.0, gain=-6.0)
    core.save_state(st)
    cycles(pw, 2, rt)
    check(pw.node_by_name(conduit_eq.node_names("speaker")[0]) == ein, "tweaking a band doesn't restart the helper")
    check(pw.controls[ein].get("eq_b1:Freq") == 2500.0 and pw.controls[ein].get("eq_b1:Gain") == -6.0, "band change pushed live")
    # a long drag (values change every cycle, the graph hasn't reported them back yet) never
    # restarts the helper -- a restart drops the GUI's analyser and Listen
    pw.ignore_set_param = True
    for k in range(10):
        st = core.load_state()
        st["speaker"]["eq"]["bands"][0]["gain"] = -24.0 + 2.5 * k
        core.save_state(st)
        cycles(pw, 1, rt)
    check(pw.node_by_name(conduit_eq.node_names("speaker")[0]) == ein, "a long drag doesn't restart the helper")
    # ...but values that never show up while unchanged do, eventually
    cycles(pw, 8, rt)
    ein_r = pw.node_by_name(conduit_eq.node_names("speaker")[0])
    check(ein_r is not None and ein_r != ein, "a PipeWire that ignores live updates gets a restart with the values baked in")
    st = core.load_state()
    st["speaker"]["eq"]["bands"][0]["gain"] = 3.0
    core.save_state(st)
    cycles(pw, 10, rt)
    check(pw.node_by_name(conduit_eq.node_names("speaker")[0]) == ein_r, "...only once: later edits are pushed without restarts")
    pw.ignore_set_param = False
    rt.eq.blind.clear()
    cycles(pw, 2, rt)
    ein = pw.node_by_name(conduit_eq.node_names("speaker")[0])
    st = core.load_state()
    st["speaker"]["eq"]["bands"][0].update(freq=2500.0, gain=-6.0)
    core.save_state(st)
    cycles(pw, 2, rt)
    # structural change -> restart
    st = core.load_state()
    st["speaker"]["eq"]["bands"].append({"type": "highpass", "freq": 80, "q": 0.7, "gain": 0, "enabled": True})
    core.save_state(st)
    cycles(pw, 3, rt)
    ein2 = pw.node_by_name(conduit_eq.node_names("speaker")[0])
    check(ein2 is not None and ein2 != ein, "adding a band restarts the helper")
    check(links_between(pw, pw.node_by_name(conduit_eq.node_names("speaker")[1]), ids["ryzen_sink"]), "...and it is re-linked")
    # off -> back to the plain hub
    st = core.load_state()
    st["speaker"]["eq"]["enabled"] = False
    core.save_state(st)
    cycles(pw, 3, rt)
    check(pw.node_by_name(conduit_eq.node_names("speaker")[0]) is None, "EQ off stops the helper")
    check(links_between(pw, ids["vspk"], ids["ryzen_sink"]) == [("FL", "FL"), ("FR", "FR")], "...and the hub feeds the speaker directly again")
    # mic: EQ then noise suppression, default source follows
    st = core.load_state()
    st["mic"]["eq"] = {"enabled": True, "preamp": 0.0, "bands": []}
    st["mic"]["noise_suppression"] = "rnnoise"
    core.save_state(st)
    cycles(pw, 4, rt)
    min_, mout = (pw.node_by_name(n) for n in conduit_eq.node_names("mic"))
    nin, nout = (pw.node_by_name(n) for n in core.noise_processor_names("mic", "rnnoise"))
    check(links_between(pw, ids["vmic"], min_) and links_between(pw, mout, nin), "mic chain: hub -> EQ -> noise suppression")
    check(pw.defaults[-1] == nout, "default source is the end of the chain")
    # response maths sanity
    eq = {"preamp": 0, "bands": [{"type": "peaking", "freq": 1000, "q": 1, "gain": 6, "enabled": True}]}
    r = conduit_eq.response_db(eq, [1000, 20, 20000])
    check(abs(r[0] - 6) < 0.05 and abs(r[1]) < 0.2 and abs(r[2]) < 0.3, f"bell response peaks at its gain {r}")
    hp = conduit_eq.response_db({"preamp": 0, "bands": [{"type": "highpass", "freq": 100, "q": 0.707, "gain": 0, "enabled": True}]}, [100, 1000])
    check(abs(hp[0] + 3) < 0.2 and abs(hp[1]) < 0.1, f"high-pass is -3 dB at its corner {hp}")


def test_master_volume_and_cache():
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    st["speaker"]["volume"] = 2.0
    core.save_state(st)
    rt = cycles(pw, 2)
    check(pw.volumes.get(ids["vspk"]) == 2.0, "master volume applied")
    st["speaker"]["volume"] = 1.0
    core.save_state(st)
    rt = cycles(pw, 2)     # a fresh runtime: remembered across a restart
    check(pw.volumes.get(ids["vspk"]) == 1.0, "going back to 1.0 resets the device (it used to stay boosted)")
    cycles(pw, 4, rt)
    pw.volumes[ids["vspk"]] = 0.7     # the user's own wpctl change is then left alone (and remembered)
    cycles(pw, 2, rt)
    check(pw.volumes.get(ids["vspk"]) == 0.7, "at 1.0 the device's own volume is left alone")
    # link cache is by name: a stale id-based cache is ignored
    core.LINK_CACHE_FILE.write_text(json.dumps([[ids["spotify"], ids["vspk"]]]))
    cycles(pw, 1)
    check(links_between(pw, ids["spotify"], ids["vspk"]) == [("FL", "FL"), ("FR", "FR")], "old id-based link cache can't prune anything")


def test_loop_through_other_apps_loopbacks():
    """Jeeves-style: an app's loopback captures the Conduit mic into its own sink, whose
    monitor comes back out as a source -- routing that source into the Conduit mic closes a
    loop that no single link shows (the loopback carries it internally)."""
    print("-- loops through other apps' loopback modules")
    pw, ids = standard_graph()
    def mk(name, cls, ins=(), outs=(), group=None):
        nid = pw.add_node(name, name, cls, ins=ins, outs=outs)
        if group:
            pw.nodes[nid]["props"]["node.link-group"] = group
        return nid
    def port(nid, d, ch):
        return next(p for p, v in pw.ports.items() if v["node"] == nid and v["dir"] == d and v["channel"] == ch)
    lb_in = mk("input.loopback-1-14", "Stream/Input/Audio", ins=("FL", "FR"), group="loopback-1-14")
    lb_out = mk("output.loopback-1-14", "Stream/Output/Audio", outs=("FL", "FR"), group="loopback-1-14")
    jsink = mk("jeeves-mic", "Audio/Sink", ins=("FL", "FR"), outs=("FL", "FR"))
    jin = mk("input.jeeves-mic-source", "Stream/Input/Audio", ins=("FL", "FR"), group="loopback-1-13")
    jsrc = mk("jeeves-mic-source", "Audio/Source", outs=("FL", "FR"), group="loopback-1-13")
    for ch in ("FL", "FR"):
        pw.link(port(ids["vmic"], "output", ch), port(lb_in, "input", ch))     # WirePlumber: default mic -> loopback
        pw.link(port(lb_out, "output", ch), port(jsink, "input", ch))
        pw.link(port(jsink, "output", ch), port(jin, "input", ch))
    st = core.default_state()
    cell = core.new_cell(st, "jeeves-mic-source", "mic")
    for ch in ("FL", "FR"):
        core.new_link(st, cell["id"], ch, core.HUB_MIC, ch)
    snap = core.Snapshot(pw.dump())
    plan = core.compute_plan(st, snap)
    check(len(plan.loops) == 2 and not any(snap.port_owner.get(i) == ids["vmic"] and snap.port_owner.get(o) == jsrc
                                           for o, i in plan.desired),
          "routing the app's source back into the Conduit mic is refused (loop through its loopbacks)")
    for nid in (lb_in, lb_out, jin, jsrc):
        pw.nodes[nid]["props"].pop("node.link-group", None)
    plan = core.compute_plan(st, core.Snapshot(pw.dump()))
    check(not plan.loops, "(without the modules' link groups there is no visible path -- the groups are what reveal it)")


def test_restart_helpers():
    print("-- restart EQ / NS helpers on request")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    st["mic"]["eq"] = {"enabled": True, "preamp": 0.0,
                       "bands": [{"type": "peaking", "freq": 1000, "q": 1.0, "gain": 4.0, "enabled": True}]}
    core.save_state(st)
    rt = cycles(pw, 4)
    ein = pw.node_by_name(conduit_eq.node_names("mic")[0])
    check(ein is not None, "mic EQ running")
    st = core.load_state()
    st["daemon"]["restart_helpers"] = 1
    core.save_state(st)
    cycles(pw, 3, rt)
    ein2 = pw.node_by_name(conduit_eq.node_names("mic")[0])
    check(ein2 is not None and ein2 != ein, "bumping daemon.restart_helpers restarts the helpers")
    cycles(pw, 3, rt)
    check(pw.node_by_name(conduit_eq.node_names("mic")[0]) == ein2, "...once")


def test_soundboard_routing():
    """A device's soundboard sink is linked to everything listening to the device's last node
    (Conduit's links and WirePlumber's alike), after EQ / noise suppression."""
    print("-- soundboard routing")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    chrome_in = core.new_cell(st, "Chromium input", "mic")
    for ch in ("FL", "FR"):
        core.new_link(st, core.HUB_MIC, ch, chrome_in["id"], ch)
    st["mic"]["soundboard"] = True
    core.save_state(st)
    rt = cycles(pw, 4)
    sb = pw.node_by_name(core.soundboard_node_name("mic"))
    check(sb is not None, "turning the mic's soundboard on creates its mixing sink")
    check(links_between(pw, sb, ids["chromium_in"]) == [("FL", "FL"), ("FR", "FR")],
          "the soundboard reaches an app Conduit routed from the mic")
    check(links_between(pw, sb, ids["obs"]) == [("FL", "FL"), ("FR", "FR")],
          "...and one WirePlumber linked to the mic (default source)")
    check(links_between(pw, sb, ids["vmic"]) == [], "it is mixed in after the mic, not into it")
    # with noise suppression the sounds join after the processor (RNNoise would eat them)
    st = core.load_state()
    core.set_noise_suppression(st, "mic", "rnnoise")
    core.save_state(st)
    cycles(pw, 5, rt)
    ns_out = pw.node_by_name(core.noise_processor_names("mic", "rnnoise")[1])
    check(ns_out is not None and links_between(pw, ns_out, ids["chromium_in"]) and
          links_between(pw, sb, ids["chromium_in"]) == [("FL", "FL"), ("FR", "FR")],
          "with noise suppression on, the soundboard still reaches the app (after the processor)")
    ns_in = pw.node_by_name(core.noise_processor_names("mic", "rnnoise")[0])
    check(links_between(pw, sb, ns_in) == [], "...and never goes through the noise suppressor")
    # the speaker: sounds mixed next to the Virtual Speaker's monitor
    st = core.load_state()
    ry = core.new_cell(st, "Ryzen HD Audio Controller Analog Stereo", "speaker", speaker=True)
    for ch in ("FL", "FR"):
        core.new_link(st, core.HUB_SPEAKER, ch, ry["id"], ch)
    st["speaker"]["soundboard"] = True
    core.save_state(st)
    cycles(pw, 4, rt)
    ssb = pw.node_by_name(core.soundboard_node_name("speaker"))
    check(ssb is not None and links_between(pw, ssb, ids["ryzen_sink"]) == [("FL", "FL"), ("FR", "FR")],
          "the speaker's soundboard plays on the real speakers")
    # each device's soundboard volume is its sink's volume (wpctl, applies to playing sounds)
    st = core.load_state()
    st["mic"]["soundboard_volume"] = 5.0
    st["speaker"]["soundboard_volume"] = 0.5
    core.save_state(st)
    cycles(pw, 3, rt)
    vols = getattr(pw, "volumes", {})
    check(abs(vols.get(sb, 0) - 5.0) < 1e-6 and abs(vols.get(ssb, 0) - 0.5) < 1e-6,
          f"the soundboard sinks follow each device's soundboard volume ({vols.get(sb)}, {vols.get(ssb)})")
    # off again: sink and links go
    st = core.load_state()
    st["mic"]["soundboard"] = False
    core.save_state(st)
    cycles(pw, 3, rt)
    check(pw.node_by_name(core.soundboard_node_name("mic")) is None and links_between(pw, sb, ids["obs"]) == [],
          "turning it off removes the sink and its links")
    plan = core.compute_plan(core.load_state(), core.Snapshot(pw.dump()))
    check(not plan.loops, "no loops from the soundboard")


def test_volume_memory():
    """Device volumes (what Plasma's volume applet shows) survive reboots / resets."""
    print("-- volume memory")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    core.save_state(core.default_state())
    rt = cycles(pw, 2)
    ry = ids["ryzen_sink"]
    pw.volumes[ry] = 0.42                        # the user drags Plasma's slider
    pw.mutes[ids["ryzen_src"]] = True
    cycles(pw, 6, rt)                            # past the start-up hold
    mem = json.loads((core.CONFIG_DIR / daemon.VOLUME_MEMORY_FILE_NAME).read_text())
    check(abs(mem["alsa_output.ryzen"]["volume"] - 0.42) < 1e-3 and mem["alsa_input.ryzen"]["mute"],
          "a volume / mute change is remembered")
    check("conduit_virtual_speaker" in mem, "the Virtual Speaker's volume (Plasma's main slider) is remembered too")
    # "reboot": the device comes back as a new node at WirePlumber's default volume, daemon restarts
    props = dict(pw.nodes[ry]["props"])
    pw.remove_node(ry)
    ry2 = pw.add_node(props["node.name"], props["node.description"], "Audio/Sink", ins=["FL", "FR"], outs=["FL", "FR"])
    pw.volumes[ry2] = 1.0
    rt = cycles(pw, 1, new_runtime(pw))
    check(abs(pw.volumes[ry2] - 0.42) < 1e-3, f"after a restart the device's volume is put back ({pw.volumes[ry2]})")
    pw.volumes[ry2] = 0.4                        # WirePlumber restores something stale a moment later
    cycles(pw, 1, rt)
    check(abs(pw.volumes[ry2] - 0.42) < 1e-3, "a reset right after it appears is undone")
    cycles(pw, 5, rt)
    pw.volumes[ry2] = 0.6                        # later: a real change by the user
    cycles(pw, 2, rt)
    check(abs(pw.volumes[ry2] - 0.6) < 1e-3, "a later change is the user's and stays")
    rt.volumes.save(1e12)
    mem = json.loads((core.CONFIG_DIR / daemon.VOLUME_MEMORY_FILE_NAME).read_text())
    check(abs(mem["alsa_output.ryzen"]["volume"] - 0.6) < 1e-3, "...and is remembered")
    # lock: changes nobody asked for are undone
    st = core.load_state()
    st["daemon"]["volume_locks"] = ["alsa_output.ryzen"]
    core.save_state(st)
    pw.volumes[ry2] = 1.0
    cycles(pw, 1, rt)
    check(abs(pw.volumes[ry2] - 0.6) < 1e-3, "a locked volume snaps back")
    # Conduit-owned volumes are left to Conduit
    st = core.load_state()
    st["speaker"]["volume"] = 2.0
    st["daemon"]["volume_locks"] = []
    core.save_state(st)
    vs = ids["vspk"]
    cycles(pw, 2, rt)
    check(not core.remembers_volume(st, core.Snapshot(pw.dump()).nodes[vs]), "a hub volume set in Conduit isn't fought over")
    # off
    st = core.load_state()
    st["daemon"]["volume_memory"] = False
    core.save_state(st)
    pw.remove_node(ry2)
    ry3 = pw.add_node(props["node.name"], props["node.description"], "Audio/Sink", ins=["FL", "FR"], outs=["FL", "FR"])
    pw.volumes[ry3] = 1.0
    cycles(pw, 2, rt)
    check(pw.volumes[ry3] == 1.0, "with volume memory off nothing is restored")


def test_deepfilternet():
    print("-- DeepFilterNet noise suppression")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    discord = core.new_cell(st, "Chromium input", "mic")
    for ch in ("FL", "FR"):
        core.new_link(st, core.HUB_MIC, ch, discord["id"], ch)
    core.set_noise_suppression(st, "mic", "deepfilter")
    core.save_state(st)
    rt = cycles(pw, 4)
    nin_name, nout_name = core.noise_processor_names("mic", "deepfilter")
    nin, nout = pw.node_by_name(nin_name), pw.node_by_name(nout_name)
    check(nin is not None and nout is not None and "ns:mic:deepfilter" in rt.helpers.procs,
          "picking DeepFilterNet starts its processor")
    check(links_between(pw, ids["vmic"], nin) and links_between(pw, nout, ids["chromium_in"]),
          "mic -> DeepFilterNet -> the app")
    cfg = daemon._deepfilter_config("a_in", "a_out", "Virtual Mic")
    check('plugin = "/fake/libdeep_filter_ladspa.so"' in cfg and "label = deep_filter_stereo" in cfg
          and "audio.rate = 48000" in cfg and '"Attenuation Limit (dB)"' in cfg,
          "its filter-chain: the LADSPA plugin, stereo, pinned to 48 kHz")
    check(core.cell_label(core.load_state(), core.NS_MIC) == "Noise Suppression (DeepFilterNet)", "named in the graph")
    # strength: baked into the config at start, then changed live (no restart)
    check('"Attenuation Limit (dB)" = 100.0' in daemon._deepfilter_config("a", "b", "x")
          and '"Attenuation Limit (dB)" = 24.0' in daemon._deepfilter_config("a", "b", "x", 24), "strength in the config")
    pushes = []
    real_run = daemon.run
    daemon.run = lambda cmd, *a, **k: (pushes.append(cmd) if cmd[:2] == ["pw-cli", "set-param"] else None) or real_run(cmd, *a, **k)
    st = core.load_state()
    st["mic"]["ns_strength"] = 24.0
    core.save_state(st)
    proc = rt.helpers.procs["ns:mic:deepfilter"]["popen"]
    cycles(pw, 2, rt)
    daemon.run = real_run
    sp = [p for p in pushes if "Attenuation Limit" in p[-1]]
    check(len(sp) == 1 and sp[0][2] == str(pw.node_by_name(nin_name)) and "24.00" in sp[0][-1]
          and rt.helpers.procs["ns:mic:deepfilter"]["popen"] is proc,
          f"changing the strength pushes it live, once, without restarting ({len(sp)} pushes)")
    check(core.ns_strength(core.load_state(), "mic") == 24.0, "strength saved")
    st = core.load_state(); st["mic"]["ns_strength"] = 500
    check(core.ns_strength(st, "mic") == 100.0, "...and clamped to 1-100 dB")
    st = core.load_state()
    core.set_noise_suppression(st, "mic", "rnnoise")
    core.save_state(st)
    cycles(pw, 4, rt)
    check(pw.node_by_name(nin_name) is None and pw.node_by_name(core.noise_processor_names("mic", "rnnoise")[0]) is not None,
          "switching to RNNoise replaces it")


def test_ns_models_and_dpdfnet():
    print("-- DeepFilterNet model choice, DPDFNet")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    saved = (daemon._DEEPFILTER_FULL_LADSPA_PATH, daemon._DEEPFILTER_DEFAULT_MODEL, daemon._DPDFNET_PYTHON,
             daemon._DPDFNET_DEFAULT_MODEL)
    daemon._DEEPFILTER_FULL_LADSPA_PATH = None
    daemon._DEEPFILTER_DEFAULT_MODEL = "low-latency"
    daemon._DPDFNET_PYTHON = "/fake/python3"
    daemon._DPDFNET_DEFAULT_MODEL = "dpdfnet2"
    try:
        st = core.default_state()
        app = core.new_cell(st, "Chromium input", "mic")
        for ch in ("FL", "FR"):
            core.new_link(st, core.HUB_MIC, ch, app["id"], ch)
        core.set_noise_suppression(st, "mic", "deepfilter")
        core.save_state(st)
        configs = []
        rt = daemon.Runtime()
        spawn = fake_spawn(pw)
        rt.helpers.spawn = lambda text, key: (configs.append(text), spawn(text, key))[1]
        cycles(pw, 4, rt)
        check(configs and "/fake/libdeep_filter_ladspa.so" in configs[-1] and "DeepFilterNet3 LL" in configs[-1],
              "default model: the low-latency plugin")
        caps = daemon.capabilities()
        check(caps["deepfilter_full"] is False and caps["dpdfnet"] is True and caps["deepfilter_model"] == "low-latency",
              f"capabilities: {caps}")
        daemon.write_capabilities()
        check(core.read_capabilities() == caps and not core.ns_available("deepfilter", "full")
              and core.ns_available("dpdfnet"), "written for the GUI, which greys out what isn't installed")
        # picking the full model without its plugin: keeps running the low-latency one
        st = core.load_state(); core.set_ns_model(st, "mic", "deepfilter", "full"); core.save_state(st)
        n = len(configs)
        cycles(pw, 3, rt)
        check(len(configs) == n, "full model not installed -> no restart, stays on low latency")
        # now it's installed (buildFullModel): the helper restarts on the full plugin
        daemon._DEEPFILTER_FULL_LADSPA_PATH = "/fake/full/libdeep_filter_ladspa.so"
        cycles(pw, 3, rt)
        check(len(configs) == n + 1 and "/fake/full/libdeep_filter_ladspa.so" in configs[-1]
              and "(DeepFilterNet3) - " in configs[-1],
              "full model -> restarted on the full plugin")
        check(core.ns_model(core.load_state(), "mic", "deepfilter") == "full", "the choice is saved per device")
        # declarative default (CONDUIT_DEEPFILTER_MODEL=full) applies when nothing's picked in the app
        st = core.load_state(); core.set_ns_model(st, "mic", "deepfilter", None); core.save_state(st)
        daemon._DEEPFILTER_DEFAULT_MODEL = "full"
        n = len(configs)
        cycles(pw, 3, rt)
        check(len(configs) == n, "Default + NixOS default 'full' -> keeps the full plugin")
        daemon._DEEPFILTER_DEFAULT_MODEL = "low-latency"
        cycles(pw, 3, rt)
        check(len(configs) == n + 1 and "/fake/libdeep_filter_ladspa.so" in configs[-1], "...and follows the default")

        # DPDFNet
        st = core.load_state(); core.set_noise_suppression(st, "mic", "dpdfnet"); st["mic"]["ns_strength"] = 12.0
        core.save_state(st)
        cycles(pw, 4, rt)
        nin_name, nout_name = core.noise_processor_names("mic", "dpdfnet")
        nin, nout = pw.node_by_name(nin_name), pw.node_by_name(nout_name)
        cmd = spawn.commands[-1] if spawn.commands else []
        check(nin is not None and nout is not None and "ns:mic:dpdfnet" in rt.helpers.procs,
              "picking DPDFNet starts its helper")
        check(cmd[:2] == ["/fake/python3", str(daemon._DPDFNET_SCRIPT)] and cmd[cmd.index("--model") + 1] == "dpdfnet2"
              and cmd[cmd.index("--strength") + 1] == "12.00", f"its command: {cmd}")
        check(links_between(pw, ids["vmic"], nin) and links_between(pw, nout, ids["chromium_in"]),
              "mic -> DPDFNet -> the app")
        check(pw.node_by_name(core.noise_processor_names("mic", "deepfilter")[0]) is None, "DeepFilterNet stopped")
        proc = rt.helpers.procs["ns:mic:dpdfnet"]["popen"]
        st = core.load_state(); st["mic"]["ns_strength"] = 30.0; core.save_state(st)
        cycles(pw, 3, rt)
        check(proc.stdin.lines == ["strength 30.00\n"] and rt.helpers.procs["ns:mic:dpdfnet"]["popen"] is proc,
              f"strength goes to its stdin live, once, no restart ({proc.stdin.lines})")
        st = core.load_state(); core.set_ns_model(st, "mic", "dpdfnet", "dpdfnet8"); core.save_state(st)
        cycles(pw, 4, rt)
        cmd = spawn.commands[-1]
        check(rt.helpers.procs["ns:mic:dpdfnet"]["popen"] is not proc and cmd[cmd.index("--model") + 1] == "dpdfnet8"
              and cmd[cmd.index("--strength") + 1] == "30.00", "another model restarts it with that model")
        check(core.cell_label(core.load_state(), core.NS_MIC) == "Noise Suppression (DPDFNet)", "named in the graph")
        # custom conduits keep their model choices through save / load
        st = core.load_state()
        c = core.add_conduit(st, "Stream")
        if c is not None:
            c["as_microphone"] = True
            core.set_noise_suppression(st, f"custom.{c['id']}", "dpdfnet")
            core.set_ns_model(st, f"custom.{c['id']}", "dpdfnet", "dpdfnet8")
            core.save_state(st)
            check(core.ns_model(core.load_state(), f"custom.{c['id']}", "dpdfnet") == "dpdfnet8",
                  "a custom conduit's model choice survives a reload")
        daemon._DPDFNET_PYTHON = None
        rt2 = daemon.Runtime()
        rt2.helpers.spawn = fake_spawn(pw)
        rt.helpers.stop_all()
        cycles(pw, 3, rt2)
        check("ns:mic:dpdfnet" not in rt2.helpers.procs, "not installed -> not started (logged)")
    finally:
        (daemon._DEEPFILTER_FULL_LADSPA_PATH, daemon._DEEPFILTER_DEFAULT_MODEL, daemon._DPDFNET_PYTHON,
         daemon._DPDFNET_DEFAULT_MODEL) = saved


def test_mute_from_tray():
    """Muting the mic / speakers outside Conduit (KDE Plasma's tray) is adopted, not fought or
    left on a node Conduit never unmutes."""
    print("-- mute from the system tray")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    core.set_noise_suppression(st, "mic", "rnnoise")
    core.save_state(st)
    rt = cycles(pw, 6)                             # past the start-up hold
    nsout = pw.node_by_name(core.noise_processor_names("mic", "rnnoise")[1])
    vmic, vspk = ids["vmic"], ids["vspk"]
    check(nsout is not None and not pw.mutes.get(nsout) and not pw.mutes.get(vmic), "starts unmuted")
    pw.mutes[nsout] = True                         # the tray mutes the default source (the NS output)
    cycles(pw, 3, rt)
    check(core.load_state()["mic"]["muted"] is True, "the tray's mute becomes Conduit's mute (saved)")
    check(pw.mutes.get(nsout) is True and not pw.mutes.get(vmic), "...stays on the default source, where the tray can undo it")
    pw.mutes[nsout] = False                        # the tray unmutes
    cycles(pw, 3, rt)
    check(core.load_state()["mic"]["muted"] is False and not pw.mutes.get(nsout), "the tray's unmute works too")
    pw.mutes[vmic] = True                          # something mutes the Virtual Mic behind the suppressor
    cycles(pw, 3, rt)
    check(core.load_state()["mic"]["muted"] is True and pw.mutes.get(nsout) is True and not pw.mutes.get(vmic),
          "a mute inside the chain moves to the default source (visible in the tray)")
    st = core.load_state(); st["mic"]["muted"] = False; core.save_state(st)    # Conduit's own Unmute
    cycles(pw, 3, rt)
    check(not pw.mutes.get(nsout) and not pw.mutes.get(vmic), "Conduit's Unmute clears it everywhere")
    st = core.load_state(); st["mic"]["muted"] = True; core.save_state(st)
    cycles(pw, 2, rt)
    st = core.load_state(); core.set_noise_suppression(st, "mic", "none"); core.save_state(st)
    cycles(pw, 4, rt)
    check(pw.mutes.get(vmic) is True and core.load_state()["mic"]["muted"] is True,
          "noise suppression off while muted: the mute moves to the Virtual Mic")
    st = core.load_state(); st["mic"]["muted"] = False; core.save_state(st)
    cycles(pw, 2, rt)
    pw.mutes[vspk] = True                          # the tray mutes the speakers
    cycles(pw, 3, rt)
    check(pw.mutes.get(vspk) is True and core.load_state()["speaker"]["muted"] is True,
          "the speakers' tray mute is adopted, not undone")
    pw.mutes[vspk] = False
    cycles(pw, 3, rt)
    check(core.load_state()["speaker"]["muted"] is False, "...and its unmute")
    # a stale mute at start-up (WirePlumber restoring an old one) loses to Conduit's state
    rt.volumes.save(1e12)
    mem = json.loads((core.CONFIG_DIR / daemon.VOLUME_MEMORY_FILE_NAME).read_text())
    check(not any(v.get("mute") for k, v in mem.items() if k.startswith("conduit_")),
          "volume memory never keeps a mute for Conduit's own devices")
    mem["conduit_virtual_mic"] = {"volume": 1.0, "mute": True}   # an old file from before this fix
    (core.CONFIG_DIR / daemon.VOLUME_MEMORY_FILE_NAME).write_text(json.dumps(mem))
    pw.mutes[vmic] = True
    rt = cycles(pw, 1, new_runtime(pw))
    check(not pw.mutes.get(vmic) and core.load_state()["mic"]["muted"] is False,
          "after a restart a leftover mute is cleared, not restored or adopted")
    pw.mutes[vmic] = True                          # WirePlumber re-applies its saved mute a moment later
    cycles(pw, 1, rt)
    check(not pw.mutes.get(vmic) and core.load_state()["mic"]["muted"] is False,
          "...and a stale mute right after start-up is undone, not adopted")
    cycles(pw, 4, rt)
    pw.mutes[vmic] = True                          # later: a real mute from the tray
    cycles(pw, 2, rt)
    check(core.load_state()["mic"]["muted"] is True, "after the hold, the tray's mute is adopted again")


def test_limiter():
    print("-- loudness limiter")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    saved = daemon._LIMITER_LADSPA_PATH
    daemon._LIMITER_LADSPA_PATH = "/fake/fast_lookahead_limiter_1913.so"
    try:
        c = daemon.limiter_controls(-15.0)
        check(c["lim:Limit (dB)"] == -15.0 and c["pre_l:Gain 1"] == 1.0 and c["post_r:Gain 1"] == 1.0
              and c["lim:Input gain (dB)"] == 0.0, "down to -20 dBFS: just the plugin's limit")
        c = daemon.limiter_controls(-50.0)
        lift = 20 * math.log10(c["pre_l:Gain 1"]) + c["lim:Input gain (dB)"]
        drop = 20 * math.log10(c["post_l:Gain 1"])
        check(c["lim:Limit (dB)"] == -20.0 and abs(lift + drop) < 1e-9 and abs(c["lim:Limit (dB)"] + drop + 50) < 1e-9
              and c["pre_l:Gain 1"] <= 10.0 + 1e-9 and c["lim:Input gain (dB)"] <= 20.0,
              "below that: lifted into the limiter and dropped after -- quiet audio unchanged, peaks at -50")
        st = core.default_state()
        ry = core.new_cell(st, "Ryzen HD Audio Controller Analog Stereo", "speaker")
        for ch in ("FL", "FR"):
            core.new_link(st, core.HUB_SPEAKER, ch, ry["id"], ch)
        core.set_limiter(st, "speaker", True, 85)
        core.save_state(st)
        check({k: core.load_state()["speaker"]["limiter"][k] for k in ("enabled", "db")} == {"enabled": True, "db": 85.0}, "saved in state.json")
        (core.CONFIG_DIR / "hearing.json").write_text(json.dumps({"devices": {"alsa_output.ryzen": {"calibration": 100}}}))
        daemon.conduit_hearing.config_dir = lambda: core.CONFIG_DIR
        configs = []
        rt = daemon.Runtime()
        spawn = fake_spawn(pw)
        rt.helpers.spawn = lambda text, key: (configs.append(text), spawn(text, key))[1]
        cycles(pw, 4, rt)
        lin, lout = (pw.node_by_name(n) for n in core.limiter_names("speaker"))
        cfg = next((t for t in configs if "fastLookaheadLimiter" in t), "")
        check(lin is not None and lout is not None and '"Limit (dB)" = -15.000' in cfg,
              "starts at the right ceiling: 85 dB on a 100 dB device at full volume = -15 dBFS peaks")
        check(links_between(pw, ids["vspk"], lin) and links_between(pw, lout, ids["ryzen_sink"])
              and not links_between(pw, ids["vspk"], ids["ryzen_sink"]), "Virtual Speaker -> limiter -> the output")
        pw.volumes[ids["ryzen_sink"]] = 0.9                          # turn it down a bit (wpctl scale)
        cycles(pw, 2, rt)
        got = pw.controls.get(lin, {}).get("lim:Limit (dB)")
        want = 85 - 100 - 20 * math.log10(0.9 ** 3)
        check(got is not None and abs(got - want) < 0.05, f"follows the volume live ({got} vs {want:.2f})")
        pw.volumes[ids["ryzen_sink"]] = 0.4
        cycles(pw, 2, rt)
        check(pw.controls[lin]["lim:Limit (dB)"] == 0.0, "quiet enough already: the limiter stays out of the way")
        pw.volumes[ids["ryzen_sink"]] = 1.0
        (core.CONFIG_DIR / "hearing.json").write_text(json.dumps({"devices": {"alsa_output.ryzen": {"calibration": 118}}}))
        cycles(pw, 2, rt)
        ctl = pw.controls[lin]
        peak = ctl["lim:Limit (dB)"] + 20 * math.log10(ctl["post_l:Gain 1"])
        check(abs(peak - (85 - 118)) < 0.05, f"a louder device's calibration lowers it past -20 dBFS ({peak:.2f})")
        check(len([t for t in configs if "fastLookaheadLimiter" in t]) == 1, "all live: never restarted")
        # an app sent straight to the output (around the Virtual Speaker) is held down too
        for ch in ("FL", "FR"):
            pw.link(pw.port(ids["spotify"], "output", ch), pw.port(ids["ryzen_sink"], "input", ch))
        cycles(pw, 3, rt)
        check(not links_between(pw, ids["spotify"], ids["ryzen_sink"]) and routes(pw, ids["spotify"], ids["ryzen_sink"]) == 1,
              "Reduce Loud Audio: an app also sent straight to the output loses that second copy (one way, through the limit)")
        # the soundboard goes through the limiter
        st = core.load_state(); core.set_soundboard(st, "speaker", True) if hasattr(core, "set_soundboard") else st["speaker"].update(soundboard=True)
        core.save_state(st)
        cycles(pw, 4, rt)
        sb = pw.node_by_name(core.soundboard_node_name("speaker"))
        check(sb is not None and links_between(pw, sb, lin) and not links_between(pw, sb, ids["ryzen_sink"]),
              "soundboard sounds can't get past it")
        st = core.load_state(); core.set_limiter(st, "speaker", False); core.save_state(st)
        cycles(pw, 4, rt)
        check(pw.node_by_name(core.limiter_names("speaker")[0]) is None and links_between(pw, ids["vspk"], ids["ryzen_sink"]),
              "off: removed, the Virtual Speaker plays straight to the output again")
        check(core.limiter_supported("mic") and core.limiter_mode(core.load_state(), "mic") == "peak",
              "the mic has one too, as a peak level")
    finally:
        daemon._LIMITER_LADSPA_PATH = saved


def routes(pw, src, dst):
    """How many distinct ways audio from `src` reaches `dst` (a limiter's in -> out counts as
    one hop: that's inside the filter)."""
    snap = core.Snapshot(pw.dump())
    pt = snap.port_owner
    nxt = {}
    for o, i in snap.links:
        nxt.setdefault(pt[o], set()).add(pt[i])
    for n in snap.nodes.values():
        if n.name.startswith((core.LIMITER_NODE_PREFIX, core.EQ_NODE_PREFIX)) and n.name.endswith("_in"):
            out = snap.by_name.get(n.name[:-3] + "_out")
            if out is not None:
                nxt.setdefault(n.id, set()).add(out.id)
    count = 0

    def walk(n, seen):
        nonlocal count
        if n == dst:
            count += 1
            return
        for m in nxt.get(n, ()):
            if m not in seen and len(seen) < 10:
                walk(m, seen | {m})
    walk(src, {src})
    return count


def test_linked_apps_one_way():
    """An app you've linked in Conduit (into a conduit) plays by that link only: WirePlumber's own
    link to the default output -- the Virtual Speaker, which also feeds that conduit -- would be
    a second, later copy (hollow / airy), with no limiter anywhere."""
    print("-- linked apps: one way, no limiters involved")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    st = core.default_state()
    ry = core.new_cell(st, "Ryzen HD Audio Controller Analog Stereo", "speaker", speaker=True)
    hp = core.add_conduit(st, "Headphones"); hub = core.hub_custom(hp["id"])
    kop = core.new_cell(st, "kopuz", f"custom.{hp['id']}")
    core.new_link(st, core.HUB_SPEAKER, "*", hub, "*")
    core.new_link(st, kop["id"], "*", hub, "*")
    core.new_link(st, hub, "*", ry["id"], "*")
    core.save_state(st)
    kp = pw.add_node("kopuz", "kopuz", "Stream/Output/Audio", app="kopuz", outs=("FL", "FR"))
    pw.set_target(kp, "conduit_virtual_speaker")
    pw.wireplumber()
    rt = cycles(pw, 6)
    for _ in range(3):
        cycles(pw, 1, rt)
        pw.wireplumber()
    hpn = pw.node_by_name(core.custom_node_name(hp["id"]))
    check(routes(pw, kp, hpn) == 1 and routes(pw, kp, ids["vspk"]) == 0, "kopuz reaches Headphones once, not also via the Virtual Speaker")
    check(pw.metadata.get((kp, "target.object")) == hpn_name if (hpn_name := core.custom_node_name(hp["id"])) else False,
          "WirePlumber is pointed at the conduit, so it doesn't link the Virtual Speaker back")
    before = set(pw.links.values()); cycles(pw, 2, rt); pw.wireplumber()
    check(set(pw.links.values()) == before, "settled: no unlink / relink churn")
    st = core.load_state(); st["links"] = [l for l in st["links"] if l["src"] != kop["id"]]; core.save_state(st)
    cycles(pw, 3, rt)
    check(pw.metadata.get((kp, "target.object")) == "conduit_virtual_speaker",
          "its link removed: WirePlumber gets back the output it had")


def test_one_route_each():
    print("-- every sound takes one way to the output (no comb filtering)")
    for hub_on, dev_on in ((True, False), (False, True), (True, True)):
        use_tmp_config()
        pw, ids = standard_graph()
        pw.install(core, daemon)
        saved = daemon._LIMITER_LADSPA_PATH
        daemon._LIMITER_LADSPA_PATH = "/fake/l.so"
        daemon.conduit_hearing.config_dir = lambda: core.CONFIG_DIR
        try:
            st = core.default_state()
            sp = core.new_cell(st, "spotify", "speaker")
            ry = core.new_cell(st, "Ryzen HD Audio Controller Analog Stereo", "speaker", speaker=True)
            for ch in ("FL", "FR"):
                core.new_link(st, sp["id"], ch, core.HUB_SPEAKER, ch)
                core.new_link(st, core.HUB_SPEAKER, ch, ry["id"], ch)
            core.save_state(st)
            rt = daemon.Runtime()
            rt.helpers.spawn = fake_spawn(pw)
            cycles(pw, 3, rt)                          # before any limit: the plain routing
            st = core.load_state()
            core.set_limiter(st, "speaker", enabled=hub_on, level=60)
            core.set_limiter(st, ry["id"], enabled=dev_on, level=60)
            core.save_state(st)
            pw.set_target(ids["spotify"], "alsa_output.ryzen")     # WirePlumber also wants it there
            pw.set_target(ids["chromium"], "alsa_output.ryzen")    # ...and an app Conduit doesn't route
            for _ in range(6):
                pw.wireplumber()
                cycles(pw, 1, rt)
            pw.wireplumber()
            cycles(pw, 2, rt)
            label = "+".join(x for x, on in (("Reduce Loud Audio", hub_on), ("the output's limit", dev_on)) if on)
            check(routes(pw, ids["spotify"], ids["ryzen_sink"]) == 1 and routes(pw, ids["chromium"], ids["ryzen_sink"]) == 1,
                  f"{label}: Spotify {routes(pw, ids['spotify'], ids['ryzen_sink'])} way, "
                  f"Chromium {routes(pw, ids['chromium'], ids['ryzen_sink'])} way")
            check(not links_between(pw, ids["vspk"], ids["ryzen_sink"]) or not (hub_on or dev_on),
                  f"{label}: nothing reaches the output around the limit")
        finally:
            daemon._LIMITER_LADSPA_PATH = saved


def test_cell_limiters():
    print("-- loudness limits on any app / device")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    saved = daemon._LIMITER_LADSPA_PATH
    daemon._LIMITER_LADSPA_PATH = "/fake/fast_lookahead_limiter_1913.so"
    daemon.conduit_hearing.config_dir = lambda: core.CONFIG_DIR
    try:
        st = core.default_state()
        sp = core.new_cell(st, "spotify", "speaker")
        ry = core.new_cell(st, "Ryzen HD Audio Controller Analog Stereo", "speaker", speaker=True)
        yeti = core.new_cell(st, "Blue Yeti", "mic")
        for ch in ("FL", "FR"):
            core.new_link(st, sp["id"], ch, core.HUB_SPEAKER, ch)
            core.new_link(st, core.HUB_SPEAKER, ch, ry["id"], ch)
        core.new_link(st, yeti["id"], "MONO", core.HUB_MIC, "FL")
        core.new_link(st, yeti["id"], "MONO", core.HUB_MIC, "FR")
        check(core.limiter_supported(sp["id"], st) and core.limiter_supported(ry["id"], st)
              and not core.limiter_supported(core.HUB_SPEAKER), "offered on apps and devices (not the hub stand-ins)")
        check(core.limiter_mode(st, sp["id"]) == "spl" and core.limiter_mode(st, yeti["id"]) == "peak",
              "what you hear: estimated dB; the mic side: a peak level")
        core.set_limiter(st, sp["id"], enabled=True, level=80)
        core.save_state(st)
        (core.CONFIG_DIR / "hearing.json").write_text(json.dumps({"devices": {"alsa_output.ryzen": {"calibration": 100}}}))
        configs = []
        rt = daemon.Runtime()
        spawn = fake_spawn(pw)
        rt.helpers.spawn = lambda text, key: (configs.append(text), spawn(text, key))[1]
        cycles(pw, 5, rt)
        lin, lout = (pw.node_by_name(n) for n in core.limiter_names(sp["id"]))
        check(lin is not None and links_between(pw, ids["spotify"], lin) and links_between(pw, lout, ids["vspk"])
              and not links_between(pw, ids["spotify"], ids["vspk"]), "Spotify -> its limiter -> the Virtual Speaker")
        check(links_between(pw, ids["vspk"], ids["ryzen_sink"]), "...the rest untouched")
        cfg = next((t for t in configs if core.limiter_names(sp["id"])[0] in t), "")
        check('"Limit (dB)" = -20.000' in cfg, "its ceiling comes from the output it reaches through the Virtual Speaker (80-100 = -20 dBFS)")
        pw.volumes[ids["ryzen_sink"]] = 0.8
        cycles(pw, 2, rt)
        got = pw.controls.get(lin, {}).get("lim:Limit (dB)")
        want = 80 - 100 - 20 * math.log10(0.8 ** 3)
        check(got is not None and abs(got - want) < 0.05, f"...and follows that output's volume ({got} vs {want:.2f})")
        pw.volumes[ids["ryzen_sink"]] = 1.0
        # an output: the limiter goes in front of it
        st = core.load_state(); core.set_limiter(st, ry["id"], enabled=True, level=90); core.save_state(st)
        cycles(pw, 5, rt)
        rin, rout = (pw.node_by_name(n) for n in core.limiter_names(ry["id"]))
        check(rin is not None and links_between(pw, ids["vspk"], rin) and links_between(pw, rout, ids["ryzen_sink"])
              and not links_between(pw, ids["vspk"], ids["ryzen_sink"]), "an output: Virtual Speaker -> its limiter -> the output")
        # an app Conduit doesn't route, that WirePlumber sends straight to the output (it remembers
        # the app's output), is caught too -- and WirePlumber re-making its link doesn't win
        mpv = pw.add_node("mpv", "mpv", "Stream/Output/Audio", app="mpv", outs=("FL", "FR"))
        pw.set_target(mpv, "alsa_output.ryzen")
        pw.wireplumber()
        for _ in range(4):
            cycles(pw, 1, rt)
            pw.wireplumber()
        check(pw.metadata.get((mpv, "target.object")) == core.limiter_names(ry["id"])[0],
              "an app playing only to the output is retargeted to the limiter (like moving it in the volume settings)")
        check(not links_between(pw, mpv, ids["ryzen_sink"]) and links_between(pw, mpv, rin),
              "...so WirePlumber stops putting the direct link back: it plays through the limiter")
        check(routes(pw, mpv, ids["ryzen_sink"]) == 1, "...by exactly one route")
        # Spotify is routed by Conduit (-> Virtual Speaker); WirePlumber also sending it straight to
        # the output would be a SECOND copy, a few ms apart through the limiter: comb-filtered, "airy"
        pw.set_target(ids["spotify"], "alsa_output.ryzen")
        pw.wireplumber()
        for _ in range(4):
            cycles(pw, 1, rt)
            pw.wireplumber()
        check(routes(pw, ids["spotify"], ids["ryzen_sink"]) == 1 and not links_between(pw, ids["spotify"], rin)
              and not links_between(pw, ids["spotify"], ids["ryzen_sink"]),
              "an app Conduit routes reaches the output by ONE way only (no delayed second copy)")
        check(pw.metadata.get((ids["spotify"], "target.object")) == core.limiter_names(sp["id"])[0],
              "...WirePlumber is pointed where Conduit sends it (here: Spotify's own limiter), so it stops re-making the duplicate")
        # leaving something out of an output's limit
        feeds = core.limiter_feeds(core.load_state(), ry["id"], core.compute_plan(core.load_state(), core.Snapshot(pw.dump())))
        keys = [k for k, _l, _x in feeds]
        check(core.HUB_SPEAKER in keys and "app:mpv" in keys and not any(x for _k, _l, x in feeds),
              f"what feeds the Ryzen limit is listed to exclude: {[l for _k, l, _x in feeds]}")
        st = core.load_state(); core.set_limiter_excluded(st, ry["id"], "app:mpv", True); core.save_state(st)
        for _ in range(4):
            cycles(pw, 1, rt)
            pw.wireplumber()
        check(links_between(pw, mpv, ids["ryzen_sink"]) and not links_between(pw, mpv, rin)
              and routes(pw, mpv, ids["ryzen_sink"]) == 1, "an excluded app plays straight into the output, by one route")
        check(pw.metadata.get((mpv, "target.object")) == "alsa_output.ryzen",
              "...and WirePlumber is pointed back at the output, so it stays there")
        check(links_between(pw, ids["vspk"], rin) and not links_between(pw, ids["vspk"], ids["ryzen_sink"]),
              "...while everything else still goes through the limit")
        feeds = core.limiter_feeds(core.load_state(), ry["id"], core.compute_plan(core.load_state(), core.Snapshot(pw.dump())))
        check(("app:mpv", "mpv", True) in feeds, "listed as excluded")
        st = core.load_state(); core.set_limiter_excluded(st, ry["id"], core.HUB_SPEAKER, True); core.save_state(st)
        cycles(pw, 4, rt)
        check(links_between(pw, ids["vspk"], ids["ryzen_sink"]) and not links_between(pw, ids["vspk"], rin)
              and routes(pw, ids["vspk"], ids["ryzen_sink"]) == 1, "excluding the Virtual Speaker: straight in too")
        check(core.limiter_settings(core.load_state(), ry["id"])["exclude"] == ["app:mpv", core.HUB_SPEAKER],
              "the exclude list is saved with the limit")
        st = core.load_state()
        core.set_limiter_excluded(st, ry["id"], "app:mpv", False)
        core.set_limiter_excluded(st, ry["id"], core.HUB_SPEAKER, False)
        core.save_state(st)
        for _ in range(4):
            cycles(pw, 1, rt)
            pw.wireplumber()
        check(links_between(pw, mpv, rin) and not links_between(pw, mpv, ids["ryzen_sink"])
              and links_between(pw, ids["vspk"], rin) and not links_between(pw, ids["vspk"], ids["ryzen_sink"]),
              "included again: both go back through the limit")
        # an app inside a conduit that's linked on to the limited output (the Headphones case)
        st = core.load_state()
        hp = core.add_conduit(st, "Headphones")
        hub = core.hub_custom(hp["id"])
        kop = core.new_cell(st, "kopuz", f"custom.{hp['id']}")
        core.new_link(st, kop["id"], "*", hub, "*", volume=0.5)
        core.new_link(st, hub, "*", ry["id"], "*")
        core.save_state(st)
        kp = pw.add_node("kopuz", "kopuz", "Stream/Output/Audio", app="kopuz", outs=("FL", "FR"))
        cycles(pw, 5, rt)
        hpn = pw.node_by_name(core.custom_node_name(hp["id"]))
        check(hpn is not None and routes(pw, kp, hpn) == 1, "the app plays into the Headphones conduit")
        feeds = core.limiter_feeds(core.load_state(), ry["id"], core.compute_plan(core.load_state(), core.Snapshot(pw.dump())))
        check(kop["id"] in [k for k, _l, _x in feeds] and hub in [k for k, _l, _x in feeds],
              f"Don't Limit lists the conduit and what's in it: {[l for _k, l, _x in feeds]}")
        pw.set_target(kp, "conduit_virtual_speaker")        # WirePlumber's own link, to the default output
        for _ in range(3):
            cycles(pw, 1, rt)
            pw.wireplumber()
        st = core.load_state(); core.set_limiter_excluded(st, ry["id"], kop["id"], True); core.save_state(st)
        for _ in range(5):
            cycles(pw, 1, rt)
            pw.wireplumber()
        before = set(pw.links.values()); cycles(pw, 1, rt); pw.wireplumber()
        check(set(pw.links.values()) == before, "settled: nothing unlinked and relinked each cycle (no crackle)")
        check(routes(pw, kp, ids["vspk"]) == 0, "WirePlumber's own link into the Virtual Speaker is gone too (played it twice)")
        g = pw.node_by_name(core.gain_node_name(kop_link := next(l["id"] for l in core.load_state()["links"] if l["src"] == kop["id"]) + ">" +
                                                next(l["id"] for l in core.load_state()["links"] if l["src"] == hub)))
        check(g is not None and links_between(pw, kp, g) and links_between(pw, g, ids["ryzen_sink"])
              and routes(pw, kp, hpn) == 0, "excluded: it skips the conduit and plays straight into the output (its 0.5x kept)")
        check(routes(pw, kp, ids["ryzen_sink"]) == 1 and not links_between(pw, kp, rin), "...by one route, around the limiter")
        feeds = core.limiter_feeds(core.load_state(), ry["id"], core.compute_plan(core.load_state(), core.Snapshot(pw.dump())))
        check([l for _k, l, _x in feeds if l.startswith("kopuz")] == ["kopuz (in Headphones)"]
              and (kop["id"], "kopuz (in Headphones)", True) in feeds,
              f"listed once, ticked -- not again as a plain app once it plays straight in ({[l for _k, l, _x in feeds]})")
        kp2 = pw.add_node("kopuz", "kopuz", "Stream/Output/Audio", app="kopuz", outs=("FL", "FR"))
        pw.set_target(kp2, "conduit_virtual_speaker"); pw.wireplumber()
        for _ in range(4):
            cycles(pw, 1, rt)
            pw.wireplumber()
        check(routes(pw, kp2, ids["ryzen_sink"]) == 1 and not links_between(pw, kp2, rin) and routes(pw, kp2, ids["vspk"]) == 0,
              "a second stream of the same app (a new track, a new sample rate) is left out of the limit too")
        pw.remove_node(kp2) if hasattr(pw, "remove_node") else None
        check(links_between(pw, hpn, rin), "the conduit itself is still limited")
        # ...but not out of the conduit's equaliser: it gets its own copy of it
        st = core.load_state(); core.eq_config(st, f"custom.{hp['id']}")["enabled"] = True; core.save_state(st)
        for _ in range(5):
            cycles(pw, 1, rt)
            pw.wireplumber()
        copies = core.eq_copies(core.load_state())
        cin, cout = (pw.node_by_name(n) for n in conduit_eq.node_names(next(iter(copies)))) if copies else (None, None)
        check(len(copies) == 1 and cin is not None and routes(pw, kp, cin) == 1 and links_between(pw, cout, ids["ryzen_sink"]) is not None
              and routes(pw, kp, ids["ryzen_sink"]) == 1 and routes(pw, kp, hpn) == 0 and not links_between(pw, kp, rin),
              "Headphones EQ on: the excluded app goes app -> its copy of that EQ -> the output (still once, still unlimited)")
        st = core.load_state(); eqc = core.eq_config(st, f"custom.{hp['id']}"); eqc["preamp"] = -4.0; core.save_state(st)
        n0 = len([c for c in pw.calls if c[:2] == ["pw-cli", "set-param"] and c[2] == str(cin)]) if hasattr(pw, "calls") else None
        cycles(pw, 2, rt)
        check(rt.eq.sent.get(next(iter(copies)), {}).get("eq_pre:Gain") == -4.0, "...and follows that EQ's changes live")
        st = core.load_state(); core.eq_config(st, f"custom.{hp['id']}")["enabled"] = False; core.save_state(st)
        for _ in range(4):
            cycles(pw, 1, rt)
            pw.wireplumber()
        check(not core.eq_copies(core.load_state()) and pw.node_by_name(conduit_eq.node_names(next(iter(copies)))[0]) is None
              and routes(pw, kp, ids["ryzen_sink"]) == 1, "EQ off: the copy goes too")
        plan = core.compute_plan(core.load_state(), core.Snapshot(pw.dump()))
        check(plan.link_paths.get(kop_link), "the app's link into the conduit still shows as live")
        st = core.load_state(); hpc = core.conduit_by_id(st, hp["id"]); hpc["muted"] = True; core.save_state(st)
        cycles(pw, 3, rt)
        check(not links_between(pw, kp, g) or not links_between(pw, g, ids["ryzen_sink"]),
              "muting the conduit still silences it")
        st = core.load_state(); core.conduit_by_id(st, hp["id"])["muted"] = False
        core.set_limiter_excluded(st, ry["id"], kop["id"], False); core.save_state(st)
        for _ in range(5):
            cycles(pw, 1, rt)
            pw.wireplumber()
        check(routes(pw, kp, hpn) == 1 and not links_between(pw, kp, g),
              "included again: back through the conduit")
        _first = {pw.ports[i]["node"] for o, i in pw.links.values() if pw.ports[o]["node"] == kp}
        check(routes(pw, kp, ids["ryzen_sink"]) == 1 and routes(pw, kp, ids["vspk"]) == 0
              and pw.metadata.get((kp, "target.object")) in {pw.nodes[n]["props"]["node.name"] for n in _first},
              "...by one route: WirePlumber's link to the Virtual Speaker (a second copy) stays gone")
        pw.wp_targets.pop(kp, None)
        # speakers that something also records from (Afterglow, a listen link) still limit what plays
        st = core.load_state()
        rec = core.new_cell(st, "Chromium input", "speaker")
        core.new_link(st, ry["id"], "FL", rec["id"], "FL")
        core.save_state(st)
        check(core.cell_limiter_side(core.load_state(), ry["id"]) == "in",
              "an output that's also recorded from still limits what goes into it")
        cycles(pw, 4, rt)
        check(links_between(pw, ids["vspk"], rin) and links_between(pw, rout, ids["ryzen_sink"])
              and not links_between(pw, ids["vspk"], ids["ryzen_sink"]), "...and the splice stays in front of it")
        st = core.load_state(); st["links"] = [l for l in st["links"] if l["dst"] != rec["id"]]; core.save_state(st)
        # the mic side: a plain peak level
        st = core.load_state(); core.set_limiter(st, yeti["id"], enabled=True, level=-10); core.save_state(st)
        cycles(pw, 5, rt)
        yin, yout = (pw.node_by_name(n) for n in core.limiter_names(yeti["id"]))
        cfg = next((t for t in configs if core.limiter_names(yeti["id"])[0] in t), "")
        check(yin is not None and links_between(pw, ids["yeti"], yin) and links_between(pw, yout, ids["vmic"])
              and '"Limit (dB)" = -10.000' in cfg, "a mic: Yeti -> its limiter (peaks at -10 dBFS) -> the Virtual Mic")
        st = core.load_state(); core.set_limiter(st, "mic", enabled=True, level=-3); core.save_state(st)
        cycles(pw, 5, rt)
        min_, mout = (pw.node_by_name(n) for n in core.limiter_names("mic"))
        check(min_ is not None and links_between(pw, ids["vmic"], min_), "and the Virtual Mic itself")
        check(core.load_state()["cells"][0]["limiter"]["db"] == 80.0, "an app's limit is saved with it")
        st = core.load_state()
        for t in (sp["id"], ry["id"], yeti["id"], "mic"):
            core.set_limiter(st, t, enabled=False)
        core.save_state(st)
        cycles(pw, 5, rt)
        check(pw.metadata.get((mpv, "target.object")) == "alsa_output.ryzen",
              "limit off: that app goes back to the output it was playing to")
        check(pw.metadata.get((ids["spotify"], "target.object")) == "conduit_virtual_speaker",
              "...a duplicate isn't put back: Spotify is pointed where Conduit now sends it (the Virtual Speaker)")
        check(not any(n["props"]["node.name"].startswith(core.LIMITER_NODE_PREFIX) for n in pw.nodes.values())
              and links_between(pw, ids["spotify"], ids["vspk"]) and links_between(pw, ids["vspk"], ids["ryzen_sink"]),
              "all off: every limiter gone, the links straight again")
    finally:
        daemon._LIMITER_LADSPA_PATH = saved


def test_elastic_limits():
    print("-- elastic loudness limits")
    check(core.elastic_examples(85, 2) == "95 → 90 · 105 → 95 · 115 → 100 dB", "2:1 at 85: 95->90, 105->95, 115->100")
    check(core.elastic_out(85, 2, 80) == 80, "quieter audio untouched")
    for ceiling in (-6.0, -25.0, -50.0):
        c = daemon.elastic_controls(ceiling, 2.0)
        lift = 20 * math.log10(c["pre1_l:Gain 1"]) + 20 * math.log10(c["pre2_l:Gain 1"])
        drop = 20 * math.log10(c["post_l:Gain 1"])
        thr = c["comp:Threshold level (dB)"]
        check(abs(lift + drop) < 1e-9 and abs((thr - lift) - (ceiling + daemon.SINE_RMS_DB)) < 1e-9
              and thr >= daemon.SC4_THRESHOLD_MIN and c["pre1_l:Gain 1"] <= 10 + 1e-9 and c["pre2_l:Gain 1"] <= 10 + 1e-9,
              f"ceiling {ceiling:g} dBFS: SC4 at {thr:.2f} with {lift:.1f} dB lifted in and dropped after")
    use_tmp_config()
    pw, ids = standard_graph()
    pw.install(core, daemon)
    saved = (daemon._LIMITER_LADSPA_PATH, daemon._COMPRESSOR_LADSPA_PATH)
    daemon._LIMITER_LADSPA_PATH = "/fake/fast_lookahead_limiter_1913.so"
    daemon._COMPRESSOR_LADSPA_PATH = "/fake/sc4_1882.so"
    daemon.conduit_hearing.config_dir = lambda: core.CONFIG_DIR
    try:
        st = core.default_state()
        ry = core.new_cell(st, "Ryzen HD Audio Controller Analog Stereo", "speaker", speaker=True)
        for ch in ("FL", "FR"):
            core.new_link(st, core.HUB_SPEAKER, ch, ry["id"], ch)
        core.set_limiter(st, "speaker", enabled=True, level=85, style="elastic", ratio=2)
        core.save_state(st)
        (core.CONFIG_DIR / "hearing.json").write_text(json.dumps({"devices": {"alsa_output.ryzen": {"calibration": 100}}}))
        configs = []
        rt = daemon.Runtime()
        spawn = fake_spawn(pw)
        rt.helpers.spawn = lambda text, key: (configs.append(text), spawn(text, key))[1]
        cycles(pw, 5, rt)
        cfg = next((t for t in configs if "label = sc4" in t), "")
        lin = pw.node_by_name(core.limiter_names("speaker")[0])
        check(cfg and '"Ratio (1:n)" = 2.000' in cfg and lin is not None and links_between(pw, ids["vspk"], lin),
              "elastic runs SC4 in the Virtual Speaker's place for the limiter")
        check(f'"Threshold level (dB)" = {-15 + daemon.SINE_RMS_DB:.3f}' in cfg,
              "at the level the widget would read 85 dB (a sine peaking at -15 dBFS)")
        n = len(configs)
        st = core.load_state(); core.set_limiter(st, "speaker", ratio=4); core.save_state(st)
        cycles(pw, 2, rt)
        check(len(configs) == n and pw.controls.get(lin, {}).get("comp:Ratio (1:n)") == 4.0, "the ratio changes live, no restart")
        st = core.load_state(); core.set_limiter(st, "speaker", style="hard"); core.save_state(st)
        cycles(pw, 4, rt)
        check(len(configs) == n + 1 and "fastLookaheadLimiter" in configs[-1], "back to a hard limit: swapped once")
        check(core.limiter_label(core.load_state(), "speaker") == "85 dB", "labels")
        st = core.load_state(); core.set_limiter(st, "speaker", style="elastic"); core.save_state(st)
        check(core.limiter_label(core.load_state(), "speaker") == "85 dB ~4:1", "...elastic shows its ratio")
        daemon._COMPRESSOR_LADSPA_PATH = None
        cycles(pw, 4, rt)
        check("fastLookaheadLimiter" in configs[-1] and "label = sc4" not in configs[-1],
              "without SC4 installed it falls back to a hard limit")
    finally:
        daemon._LIMITER_LADSPA_PATH, daemon._COMPRESSOR_LADSPA_PATH = saved


if __name__ == "__main__":
    test_one_route_each()
    test_linked_apps_one_way()
    test_elastic_limits()
    test_cell_limiters()
    test_limiter()
    test_mute_from_tray()
    test_ns_models_and_dpdfnet()
    test_deepfilternet()
    test_volume_memory()
    test_soundboard_routing()
    test_restart_helpers()
    test_loop_through_other_apps_loopbacks()
    test_gain_prunes_direct_path()
    test_equaliser()
    test_master_volume_and_cache()
    test_migration()
    test_ensure_migrates_file()
    test_daemon_routing()
    test_per_port_and_blocks()
    test_events()
    test_unmanaged_and_liveness()
    test_ns_toggle_moves_links()
    test_remove_bypass_removes_anti()
    print("\n" + ("ALL PASS" if not FAILS else f"{len(FAILS)} FAILED"))
    sys.exit(1 if FAILS else 0)
