"""
conduit_soundboard.py -- the soundboard: a library of sounds you can play *into* any Conduit
device (the Virtual Mic, the Virtual Speaker, a Custom Conduit).  Stdlib only: the GUI and the
command line share it.

How it plays: every device whose "Soundboard" option is on gets a mixing sink from the daemon,
conduit_soundboard_<device>, which the planner links to everything listening to that device
(after its EQ / noise suppression, so sounds aren't suppressed or coloured).  Playing a sound
is one `pw-play --target conduit_soundboard_<device>` (ffmpeg decodes formats libsndfile can't
read).  The players are named conduit_sbplay_* so the daemon never routes them anywhere else.

Library: state.json["soundboard"]["sounds"] = [{"id", "name", "file", "volume"}]; files added
from the GUI / --import-sounds are copied into ~/.config/conduit/sounds so the library is
self-contained.  A soundboard pack (export / import) is a .zip of those files plus
conduit-soundboard.json.

Volumes: the sound's own volume x the library's master volume x --sound-volume is baked into
the audio by ffmpeg; each device's soundboard volume (e.g. 5.0 into the mic, 0.5 into the
speaker) is the volume of that device's soundboard sink, set by the daemon -- it applies live.

Command line (also see `conduit --help`):
    conduit --soundboard=mic --sound="Airhorn"
    conduit --soundboard="mic,speaker" --sound=~/clips/bruh.mp3
    conduit --sound=Airhorn                 (every device whose soundboard is on)
    conduit --stop-sounds
    conduit --list-sounds
    conduit --import-sounds=pack.zip   /   --export-sounds=pack.zip
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
import zipfile
from pathlib import Path

import conduit_core as core

MANIFEST = "conduit-soundboard.json"
AUDIO_EXTS = {".wav", ".flac", ".ogg", ".oga", ".opus", ".mp3", ".aiff", ".aif", ".au", ".caf",
              ".m4a", ".aac", ".webm", ".mp4", ".mka", ".wma", ".wv"}
SNDFILE_EXTS = {".wav", ".flac", ".ogg", ".oga", ".opus", ".mp3", ".aiff", ".aif", ".au", ".caf", ".wv"}


def sounds_dir() -> Path:
    return core.CONFIG_DIR / "sounds"


# ---------------------------------------------------------------------------
# library
# ---------------------------------------------------------------------------

def library(state) -> dict:
    sb = state.get("soundboard")
    if not isinstance(sb, dict):
        sb = state["soundboard"] = core.default_soundboard()
    return sb


def sound_path(sound: dict) -> Path:
    p = Path(os.path.expanduser(sound["file"]))
    return p if p.is_absolute() else sounds_dir() / p


def is_audio(path) -> bool:
    return Path(path).suffix.lower() in AUDIO_EXTS


def _unique_file(dest_dir: Path, name: str) -> Path:
    stem, ext = Path(name).stem, Path(name).suffix
    safe = re.sub(r"[^\w .()\-]+", "_", stem).strip() or "sound"
    p = dest_dir / f"{safe}{ext}"
    n = 2
    while p.exists():
        p = dest_dir / f"{safe} ({n}){ext}"
        n += 1
    return p


def add_sound(state, src, name=None, volume=1.0, copy=True) -> dict:
    """Add an audio file to the library (copied into sounds_dir() unless copy=False)."""
    src = Path(os.path.expanduser(str(src))).resolve()
    if not src.is_file():
        raise FileNotFoundError(src)
    sb = library(state)
    if copy:
        sounds_dir().mkdir(parents=True, exist_ok=True)
        dest = _unique_file(sounds_dir(), src.name)
        shutil.copy2(src, dest)
        file = dest.name
    else:
        file = str(src)
    sound = {"id": f"s{sb['next_id']}", "name": name or src.stem, "file": file, "volume": float(volume)}
    sb["next_id"] += 1
    sb["sounds"].append(sound)
    return sound


def remove_sound(state, sound_id, delete_file=True):
    sb = library(state)
    for s in list(sb["sounds"]):
        if s["id"] == sound_id:
            sb["sounds"].remove(s)
            p = sound_path(s)
            inside = sounds_dir().resolve() in p.resolve().parents
            if delete_file and inside and p.exists() and not any(sound_path(o) == p for o in sb["sounds"]):
                p.unlink()
            return s
    return None


def find_sound(state, query):
    """A library sound by id, exact name (case-insensitive) or unique name prefix."""
    q = str(query).strip().lower()
    sounds = library(state)["sounds"]
    for s in sounds:
        if s["id"] == query or s["name"].strip().lower() == q:
            return s
    hits = [s for s in sounds if s["name"].strip().lower().startswith(q)]
    return hits[0] if len(hits) == 1 else None


def export_pack(state, dest) -> int:
    """Write the library as a .zip soundboard pack; returns how many sounds went in."""
    dest = Path(os.path.expanduser(str(dest)))
    if dest.suffix.lower() != ".zip":
        dest = dest.with_suffix(".zip")
    sb = library(state)
    entries, used = [], set()
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for s in sb["sounds"]:
            p = sound_path(s)
            if not p.is_file():
                continue
            arc = p.name
            n = 2
            while arc in used:
                arc = f"{p.stem} ({n}){p.suffix}"
                n += 1
            used.add(arc)
            z.write(p, f"sounds/{arc}")
            entries.append({"name": s["name"], "file": arc, "volume": s.get("volume", 1.0)})
        z.writestr(MANIFEST, json.dumps({"format": 1, "volume": sb.get("volume", 1.0), "sounds": entries}, indent=2))
    return len(entries)


def import_path(state, src) -> list:
    """Import a soundboard pack (.zip), a folder of audio files, or audio files; returns the
    sounds added.  Sounds whose name and file content are already in the library are skipped."""
    src = Path(os.path.expanduser(str(src)))
    added = []

    def known(f: Path) -> bool:
        size = f.stat().st_size
        return any(s["name"] == f.stem and sound_path(s).is_file() and sound_path(s).stat().st_size == size
                   for s in library(state)["sounds"])
    if src.is_dir():
        for f in sorted(src.iterdir()):
            if f.is_file() and is_audio(f) and not known(f):
                added.append(add_sound(state, f))
        return added
    if src.suffix.lower() == ".zip":
        sounds_dir().mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(src) as z:
            names = z.namelist()
            meta = {}
            if MANIFEST in names:
                try:
                    meta = json.loads(z.read(MANIFEST))
                except ValueError:
                    meta = {}
            listed = meta.get("sounds") if isinstance(meta.get("sounds"), list) else None
            if listed is None:                   # a plain zip of audio files
                listed = [{"file": n.split("/")[-1], "_arc": n} for n in names if is_audio(n) and not n.endswith("/")]
            have = {(s["name"], sound_path(s).stat().st_size) for s in library(state)["sounds"] if sound_path(s).is_file()}
            for e in listed:
                arc = e.get("_arc") or f"sounds/{e.get('file', '')}"
                if arc not in names or not is_audio(arc):
                    continue
                info = z.getinfo(arc)
                name = str(e.get("name") or Path(arc).stem)
                if (name, info.file_size) in have:
                    continue
                dest = _unique_file(sounds_dir(), Path(arc).name)
                with z.open(arc) as fin, open(dest, "wb") as fout:
                    shutil.copyfileobj(fin, fout)
                sb = library(state)
                sound = {"id": f"s{sb['next_id']}", "name": name, "file": dest.name,
                         "volume": max(0.0, min(4.0, float(e.get("volume", 1.0) or 1.0)))}
                sb["next_id"] += 1
                sb["sounds"].append(sound)
                added.append(sound)
        return added
    if src.is_file() and is_audio(src):
        return [] if known(src) else [add_sound(state, src)]
    raise ValueError(f"{src}: not a soundboard pack (.zip), folder or audio file")


# ---------------------------------------------------------------------------
# devices
# ---------------------------------------------------------------------------

def device_names(state) -> list:
    return ["mic", "speaker"] + [c.get("name") or f"Custom Conduit {c['id']}" for c in state["custom"]["conduits"]]


def resolve_device(state, name):
    """'mic' / 'microphone' / 'speaker' / a Custom Conduit's name or id -> box key, or None."""
    t = str(name).strip()
    tl = t.lower()
    if tl in ("mic", "microphone", "virtual mic"):
        return "mic"
    if tl in ("speaker", "speakers", "virtual speaker"):
        return "speaker"
    for c in state["custom"]["conduits"]:
        cname = (c.get("name") or f"Custom Conduit {c['id']}").strip().lower()
        if tl == cname or t in (f"custom.{c['id']}", f"custom:{c['id']}", str(c["id"])):
            return f"custom.{c['id']}"
    return None


# ---------------------------------------------------------------------------
# playing
# ---------------------------------------------------------------------------

def _player_name(box) -> str:
    return f"{core.SOUNDBOARD_PLAY_PREFIX}{''.join(ch if ch.isalnum() else '_' for ch in box)}_{os.getpid()}_{time.monotonic_ns() % 10**9}"


def play_commands(path, box, volume=1.0) -> list:
    """[cmd] or [decoder, player].

    The gain is put into the audio itself by ffmpeg (`-af volume=`): pw-play's --volume is
    only applied once its stream is already streaming (the start of a short sound plays at
    full level) and WirePlumber's stream-volume restore can override it.  Without ffmpeg,
    pw-play --volume is the fallback.  The device's own soundboard volume is not in here:
    it is the soundboard sink's volume, set by the daemon."""
    target = core.soundboard_node_name(box)
    props = (f'{{ node.name = "{_player_name(box)}" media.name = "Soundboard: {Path(path).stem}" '
             'node.dont-reconnect = true media.role = "Production" '
             'state.restore-props = false state.restore-target = false }')
    volume = max(0.0, float(volume))
    play = ["pw-play", "--target", target, "-P", props]
    ffmpeg = shutil.which("ffmpeg")
    plain = Path(path).suffix.lower() in SNDFILE_EXTS
    if ffmpeg and (abs(volume - 1.0) > 1e-6 or not plain):
        dec = ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path)]
        if abs(volume - 1.0) > 1e-6:
            dec += ["-af", f"volume={volume:.4f}"]
        # raw float PCM: a WAV header written to a pipe has no real length, which not every
        # reader accepts -- raw with the format spelled out on both sides always works
        return [dec + ["-f", "f32le", "-acodec", "pcm_f32le", "-ac", "2", "-ar", "48000", "-"],
                play + ["--raw", "--format", "f32", "--rate", "48000", "--channels", "2", "-"]]
    return [play + ["--volume", f"{volume:.3f}", str(path)]]


def play(path, box, volume=1.0, wait=False):
    """Start playing `path` into `box`'s soundboard sink.  Returns the player's Popen."""
    cmds = play_commands(path, box, volume)
    kw = {"start_new_session": not wait, "stdout": subprocess.DEVNULL, "stderr": subprocess.PIPE}
    if len(cmds) == 1:
        p = subprocess.Popen(cmds[0], stdin=subprocess.DEVNULL, **kw)
    else:
        dec = subprocess.Popen(cmds[0], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, start_new_session=not wait)
        p = subprocess.Popen(cmds[1], stdin=dec.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             start_new_session=not wait)
        dec.stdout.close()
    if wait:
        p.wait()
    return p


def stop_all() -> int:
    """Stop every sound that is playing (from the GUI or the command line)."""
    n = 0
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            cmd = (pid_dir / "cmdline").read_bytes()
        except OSError:
            continue
        argv0 = cmd.split(b"\0")[0].rsplit(b"/", 1)[-1]
        if argv0 in (b"pw-play", b"pw-cat") and core.SOUNDBOARD_PLAY_PREFIX.encode() in cmd:
            try:
                os.kill(int(pid_dir.name), signal.SIGTERM)
                n += 1
            except OSError:
                pass
    return n


def live_sinks() -> set:
    """Names of the soundboard sinks that exist right now (pw-dump)."""
    try:
        r = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5)
        dump = json.loads(r.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()
    out = set()
    for o in dump:
        name = ((o.get("info") or {}).get("props") or {}).get("node.name") or ""
        if name.startswith(core.SOUNDBOARD_NODE_PREFIX):
            out.add(name)
    return out


# ---------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------

def cli(args) -> int:
    """--soundboard / --sound / --stop-sounds / --list-sounds / --import-sounds / --export-sounds."""
    import sys
    core.ensure_config_exists()
    state = core.load_state()
    err = lambda msg: print(f"conduit: {msg}", file=sys.stderr)
    changed = False
    if args.import_sounds:
        try:
            added = import_path(state, args.import_sounds)
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            err(str(e))
            return 1
        print(f"conduit: imported {len(added)} sound(s)")
        changed = True
    if args.export_sounds:
        n = export_pack(state, args.export_sounds)
        print(f"conduit: exported {n} sound(s) to {args.export_sounds}")
    if args.list_sounds:
        boxes = core.soundboard_boxes(state)
        print("soundboard on:", ", ".join(core.box_label(state, b) for b in boxes) or "(no device)")
        for s in library(state)["sounds"]:
            ok = "" if sound_path(s).is_file() else "   (file missing)"
            print(f"  {s['name']}{ok}")
    if args.stop_sounds:
        print(f"conduit: stopped {stop_all()} sound(s)")
    if args.sound is None and args.soundboard is not None and not changed:
        err("--soundboard needs --sound, e.g. --soundboard=mic --sound=\"Airhorn\"")
        return 1
    if args.sound is not None:
        # what to play
        snd = find_sound(state, args.sound)
        path = sound_path(snd) if snd else Path(os.path.expanduser(args.sound))
        if snd is None and not path.is_file():
            names = ", ".join(s["name"] for s in library(state)["sounds"]) or "(the library is empty)"
            err(f"no sound or file {args.sound!r}. Sounds: {names}")
            return 1
        if not path.is_file():
            err(f"{snd['name']}: its file is missing ({path})")
            return 1
        volume = (snd.get("volume", 1.0) if snd else 1.0) * library(state).get("volume", 1.0)
        if args.sound_volume is not None:
            volume *= args.sound_volume
        # where to play it
        if args.soundboard:
            boxes = []
            for name in [x for x in re.split(r"[,;]", args.soundboard) if x.strip()]:
                box = resolve_device(state, name)
                if box is None:
                    err(f"no device {name!r}. Devices: {', '.join(device_names(state))}")
                    return 1
                boxes.append(box)
        else:
            boxes = core.soundboard_boxes(state)
            if not boxes:
                err("no device has its soundboard on: use --soundboard=mic (or turn it on in Conduit)")
                return 1
        off = [b for b in boxes if not core.soundboard_on(state, b)]
        if off:
            for b in off:
                core.hub_config(state, b)["soundboard"] = True
            core.save_state(state)
            core.notify_daemon()
            print(f"conduit: turned the soundboard on for {', '.join(core.box_label(state, b) for b in off)}")
            changed = False
        want = {core.soundboard_node_name(b) for b in boxes}
        deadline = time.monotonic() + (4.0 if off else 0.5)
        live = live_sinks()
        while not want <= live and time.monotonic() < deadline:
            time.sleep(0.15)
            live = live_sinks()
        missing = [b for b in boxes if core.soundboard_node_name(b) not in live]
        if missing:
            err(f"the soundboard of {', '.join(core.box_label(state, b) for b in missing)} isn't running "
                "-- is conduit-daemon running? (systemctl --user status conduit-daemon)")
            boxes = [b for b in boxes if b not in missing]
            if not boxes:
                return 1
        procs = [play(path, b, volume, wait=False) for b in boxes]
        if args.wait:
            for p in procs:
                p.wait()
    if changed:
        core.save_state(state)
        core.notify_daemon()
    return 0
