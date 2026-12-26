# Conduit

<img src="assets/conduit_logo.png" width="120" alt="Conduit logo" />

A PipeWire virtual mic/speaker router for NixOS, with a node-graph editor. Two
virtual devices — **Conduit Virtual Speaker** and **Conduit Virtual
Mic** — get created system-wide and set as your defaults. You then
patch real apps and real hardware in and out of them -- on a
qpwgraph-style canvas or in the classic lists -- and the routing
survives reboots.

## What it does

- Creates `Conduit Virtual Speaker` and `Conduit Virtual Mic`, sets
  them as your default output/input.
- Lets you route specific apps into the virtual speaker (for further
  mixing/processing) and specific real mics into the virtual mic.
- Lets you **bypass** an app around the virtual speaker entirely —
  e.g. Spotify goes straight to your real speakers instead of through
  the mix.
- Per-port links (just the left channel, a mono mic fanned to both),
  per-link and per-device volume, blocks that silence a device or keep
  a pair from ever being linked, and events ("when OBS starts
  recording, block Spotify").
- A parametric equaliser on every Conduit device, edited on a real
  response graph with the live spectrum behind it.
- Eleven themes that change the whole look and motion, including a
  mixing-desk view with channel strips instead of a graph.
- Everything is saved to `~/.config/conduit/state.json` and re-applied
  continuously by a background service, so replugging headphones or
  reopening an app doesn't lose the routing, and nothing needs to be
  redone after a reboot.

## Requirements

Your existing NixOS config needs PipeWire (with the PulseAudio
compatibility layer) already enabled:

```nix
services.pulseaudio.enable = false;
security.rtkit.enable = true;
services.pipewire = {
  enable = true;
  alsa.enable = true;
  pulse.enable = true;
};
```

(This is already the case in your `configuration.nix`.)

## Install

In your system flake:

```nix
inputs = {
  # ...
  conduit = {
    url = "github:mr-tinkle-winkle/conduit";
    inputs.nixpkgs.follows = "nixpkgs";
  };
};

outputs = inputs@{ self, nixpkgs, ... }: {
  nixosConfigurations.mrtw = nixpkgs.lib.nixosSystem {
    # ...
    modules = [
      ./configuration.nix
      inputs.conduit.nixosModules.default
      {
        services.conduit = {
          enable = true;
          user = "mrtw";
        };
      }
    ];
  };
};
```

Then:

```fish
sudo nixos-rebuild switch --flake .
```

Log out and back in (the daemon is a per-user systemd service that
starts with your session), then either run `conduit` from a terminal
or find **Conduit** in your app launcher.

## The window

At the very top, **Graphical | List** switches between the two editors.
Both edit the same config; switch whenever you like.

The toolbar keeps **Refresh devices**, **Auto Refresh Devices** (on by
default -- it's what keeps the canvas's link colours live), **Show
Unmanaged Links** (canvas only), **Auto-apply** and **Close to Tray**.

**Auto-apply** (on by default): every edit writes `state.json`, and the
daemon -- which watches that file -- applies it within about 100 ms. No
service restart is involved any more, so editing never interrupts noise
suppression or an equaliser. Turn Auto-apply off and edits stay pending:
the top bar shows "● Unsaved changes" and a **Save** / **Discard** pair.
Closing the window with pending edits asks whether to save them.

**Polling: …** sets how quickly the daemon notices new apps and devices:

- *Instant* (on by default): the daemon listens to PipeWire's own change
  events and links a new stream a few tens of milliseconds after it
  appears. This is what you want.
- *Also re-check every …* (100 ms – 5 s, default 2 s): a timer on top of
  that, as a safety net. With Instant switched off it is the only
  trigger, and the delay before a new thing connects is up to that long.
  Short intervals cost CPU (each check is a full `pw-dump`).

### Themes

**Theme: …** (top right) switches the whole look. Each theme has its own
layout details, lettering (fonts ship in `assets/fonts`), port and link
drawing, wording for the box titles, and its own motion for four
moments: a link being made, a block, audio flowing, a device closing.

| Theme | What it is | Its motion |
|---|---|---|
| Studio | the plain black-and-white look | none |
| Patch Rack | engraved rack modules, jack sockets, a VU needle on each hub | cables drop in and swing; a toggle switch flips on block |
| Oscilloscope | phosphor CRT with a graticule | links are traces that wave with audio; power-on sweep; SIG LOST |
| Transit Map | 45° lines, station dots, interchange capsules | lines extend; trains run on live lines; SERVICE SUSPENDED |
| Schematic | components, designators, orthogonal nets | current-flow dashes; a switch opens on block; DNP stamp |
| Terminal | box drawing and monospace, F-key bar | links type out; packets step along wires; [BLOCKED] flash |
| Liquid Glass | frosted cards over a drifting aurora | a droplet travels a new link; cards sink and get a lock |
| Swiss Poster | black, white, one red; big numbers | no easing: everything snaps in hard steps |
| Mixing Desk | a console (see below) | meters, lit routing buttons |
| Notebook | sticky notes and pen arrows on lined paper | a pencil draws new links; blocks get scribbled out |
| Arcade | 8-bit sprites, dotted links, a score HUD | chase lights; "+1 LINK!"; shake on block |

"Audio flowing" is inferred (the source is running and the link is
live); it is activity, not a level measurement. The **Animations**
switch in the Theme menu turns all motion off. While something is
animating the canvas repaints at up to 25 fps and backs off by itself
when painting gets expensive; idle themes only repaint a few times a
second for blinks. Cells, links and the background are drawn once and reused, so
dragging cells, drawing links and scrolling only repaint what moved; the
mouse wheel eases into each zoom step (`tests/bench_drag.py` measures it). Keys in every theme: **F2** new cell, **F5** refresh
devices, **F9** block / unblock the selected links, **Del** delete them.

The three light themes (Transit Map, Swiss Poster, Notebook) have a dark
version: **Theme → Dark mode** (remembered, and used by whichever light
theme you pick; the other themes are dark already).

The lists and dialogs take each theme's colours, corners and font; the
List editor's layout itself is the same in every theme. Themes whose
display face is condensed (Patch Rack, Oscilloscope, Mixing Desk,
Notebook) use a wider companion font for buttons and lists. The bundled
fonts are static weights (Qt only sees one weight of a variable font).

**Random theme on startup.** Theme menu > *Random Theme on Startup* opens Conduit in a
random theme each launch (never the same one twice in a row). *Themes in the Mix* is a
checklist of which ones it picks from -- light themes are listed twice, light and dark, so you
can mix either -- with *All* and *Only Dark Ones* shortcuts. *Shuffle Now* switches to a random
one right away. Your own chosen theme stays saved: turn random off and it comes back.

### Mixing Desk

The Mixing Desk theme adds a third editor, **Desk | Patch | List**. Every
cell is a channel strip, each box's virtual device is its master strip:

- **IN** -- the device plays into the box's mix; **OUT** -- the mix is
  sent to the device; **D:name** (Speaker box) -- straight to that real
  speaker, bypassing the mix. Lit means linked; click to link / unlink.
  A red rim means the links exist but are blocked.
- the fader is the cell's volume (0–2x, snaps at 1x, double-click resets);
  on a master strip it is the master volume.
- **MUTE** blocks the cell (master: mutes the device). **ON**, **EQ**,
  **NS** on a master strip: enable the box, open its equaliser, noise
  suppression.
- **+ Device** adds a strip; right-click a strip's name for more.

The desk edits the same links as the graph (the Both-to-Both ones).
Per-port links, cell-to-cell links, events and colours aren't shown on
it and are left alone -- use **Patch** for those.

### Graphical editor

One canvas split into boxes: **Speaker** top-left, **Microphone**
top-right, and each **Custom Conduit** in a row along the bottom. Drag
the dividers to resize them. Each box has its own zoom (mouse wheel) and
a **⛶** button that fills the window with that box (the same button or
**Esc** restores).

**Cells** are devices or app streams (matched by name, exactly like the
old list entries). Each box has fixed **hub** cells: the Virtual
Speaker, the Virtual Mic, and each Custom Conduit's sink (plus its mic
when "As Microphone" is ticked). Ports are drawn like qpwgraph: **L** and
**R** for stereo, one port for mono -- with a **Both** port behind L and
R. Drag from Both and you get the left *and* right link in one go.

| Do this | To |
|---|---|
| drag from a port to a port | link them (any output to any input, any box -- cell-to-cell links that skip the hubs are fine) |
| drag a cell | move it; drop it on another box to move it there |
| right-click empty canvas | **New Cell** (anything PipeWire has now, plus closed devices Conduit remembers), or in Speaker, **New Speaker** |
| right-click a cell | Auto-Detect, Add Event, Volume, Recolor, Block, Real Speaker, Move to, Delete |
| right-click a hub | enable / disable the box (a disabled box is dimmed and routes nothing), master volume, mute, noise suppression |
| right-click a link | Volume, Recolor, Block, Delete (applies to all selected links) |
| click / Shift-click a link, or drag a rectangle on empty canvas | select links; **Delete** removes them |
| middle-click a cell or link | block / unblock it (middle-click never pans) |
| Ctrl+drag empty canvas | pan (or use the scroll bars) |
| double-click empty canvas | fit the box |

**Link colours.** Gray: configured in Conduit but not linked in PipeWire
(yet -- e.g. the device is closed). Once live: **blue** into a virtual
device, **orange** out of a virtual device, **green** for an app linked
straight to a real speaker (bypass), **yellow** for any other
cell-to-cell link. **Very dark red**: blocked. Any link can be
recoloured; a recoloured link still goes gray while it isn't live. A
link volume shows as a gap in the line with the value in it; a cell's
volume shows above the cell.

**Cell states.** Blocked (very dark red) wins over everything: every
PipeWire link of that device is removed -- including WirePlumber's own --
so it's silent. Closed (the device doesn't exist right now): dimmed,
purple. Inactive (exists, no audio flowing): dimmed. A small "also in
…" line means the same device has another cell in another box.

**Speakers and bypass.** *New Speaker* adds a real output device and
links the Virtual Speaker to it; add as many as you like (speakers,
headphones, earbuds) and middle-click whichever you want silenced.
Linking an app straight to a speaker cell also creates a dark-red
**anti-link** from that app to the Virtual Speaker, which keeps
WirePlumber from also sending it into the mix. Delete the anti-link if
you want both. (This replaces the old Bypass list and Destination
picker.)

**Volumes** on cells and links are inline gain stages (a small
dedicated volume node per link), never the device's own volume. A link's
effective volume is cell × link × cell. The hub's master Vol / Mute in
the box header still uses `wpctl` on the virtual device itself.

**Events** (right-click a cell → Add Event): *becomes Active* (audio
flowing, debounced), *is Created*, *becomes Inactive*, *is Deleted*.
**Select Outcome** greys out the box -- middle-click a cell once to
block it, twice to unblock it (three times clears) -- then **Done**.
The daemon runs events even with the window closed, and the blocks they
set are saved (they survive reboots). Events don't fire for devices that
already existed when the daemon started.

**Show Unmanaged Links** also draws, dashed, the links Conduit didn't
make (WirePlumber's, an app's own) that touch anything on the canvas,
with dashed "ghost" cells for devices that aren't cells yet.
Right-click a dashed link → **Add to Conduit** or **Block**; right-click
a ghost cell → **Add as Cell**.

Cell positions, zoom, divider sizes and the remembered devices live in
`~/.config/conduit/layout.json`. The daemon never reads it, and moving
things never touches the daemon.

### List editor

The old Speaker / Microphone / Custom Conduit panels. Each shows only
what's linked to that box's hub: **Input** (into the hub) and **Output**
(out of it). A row stands for every link between that thing and the
hub: its checkbox blocks / unblocks them, its spinbox sets their volume,
**^** is the cell's Auto-Detect, and **✕** removes just those links (and
the cell, if nothing else uses it). Anything the lists can't show --
per-port choices, cell-to-cell and bypass links, anti-links, events,
colours, positions, blocked cells -- is left exactly as it is.

### Auto-Detect

Per cell, unchanged from before -- for things like Discord/Vesktop that
spin up a differently-named stream per screen share:

- *Prefix match* -- "Chromium input-2" counts as a saved "Chromium input".
- *Keyword match* -- anything whose name contains the text, e.g. "vencord".
- *Same source app* -- every stream the same running app creates (only
  while the cell's own device is live).
- *Anti-Auto-Detect* -- comma-separated keywords that keep matches out
  of the sweep (never the cell's own device).

Matches are a routing-time decision only; they never get written back.

## Custom Conduits

**+ Custom Conduit** (above the bottom row) adds your own virtual patch
point. The box header has its **name** (click to rename), **As Speaker**
/ **As Microphone**, noise suppression (with As Microphone), **Vol** /
**Mute**, and **✕** to remove it (asks first). "As Microphone" adds a
second device that taps the conduit's mix as a recording device -- the
classic "Stereo Mix" pattern. Route anything into the conduit's hub and
out of it to anything else, including another conduit or the Virtual
Speaker.

Custom Conduits are created live by the daemon (no rebuild): renaming is
a quick destroy-and-recreate, and if the daemon isn't running the
conduit's device doesn't exist either.

## Master Volume and Mute

Every box header has a **Vol** field and a **Mute** checkbox — the
virtual device's own overall volume, distinct from cell and link
volumes (inline gain stages, 0–10x). This one is a plain text field with no upper limit — type whatever
multiplier you want. Volume of exactly `1.0` is left alone entirely
(same "not managing this" convention as everywhere else); mute is
always actively held either way, continuously re-applied every
reconcile cycle just like everything else in this app that's meant to
stay pinned rather than drift.

Every Custom Conduit has the same Vol/Mute pair for its own base
device (see above).

**Muting from KDE Plasma's tray (or volume keys, pavucontrol) is the same
mute as Conduit's.** The tray mutes the default input / output, which for
the mic is the noise suppressor's or equaliser's output when they're on;
the daemon notices, saves it as Conduit's mute (so the app shows it and
its Unmute works) and keeps it on that node, where the tray can undo it.
A mute that lands anywhere else in the chain is moved there; the rest of
the chain always stays unmuted. Volume memory never remembers a mute for
Conduit's own devices, so a mute can't come back on its own after a
restart or reboot.

### Command-line flags

The same volume and mute controls are scriptable without opening the
GUI at all — useful for binding to a hotkey:

```fish
conduit --micVolume=0.5          # set the Microphone panel's overall volume
conduit --speakerVolume=2.0      # set the Speaker panel's overall volume
conduit --mute=mic               # mute the microphone
conduit --unmute=speaker         # unmute the speaker
conduit --togglemute="Game Mix"  # toggle mute on a Custom Conduit by name
```

`--mute` / `--unmute` / `--togglemute` take a target: `speaker`, `mic`,
or a Custom Conduit's name (quote it if it has spaces). Running any of
these applies the change and exits immediately without opening a
window — the GUI only opens when `conduit` is run with no flags at
all. Getting the target wrong (or leaving it off) prints the list of
currently valid targets and exits with an error rather than guessing.

## Equaliser

Every Conduit device -- the Virtual Speaker, the Virtual Mic, each Custom
Conduit -- has its own parametric EQ: the **EQ** button in the box header
(or right-click the hub → Equaliser…). It shows "EQ ●" while enabled.

The window is a response graph, 20 Hz – 20 kHz against gain in dB:

- the thick curve is what the whole EQ does; thin curves are single bands
- each band is a numbered handle: **drag** it for frequency and gain,
  **mouse wheel** for width (Q), **double-click empty space** to add a
  band there, **double-click a handle** to bypass it, **right-click**
  for its type (Bell, Low / High shelf, High- / Low-pass, Notch) or to
  remove it; **Delete** removes the selected band
- the row underneath edits the selected band by number; **Preamp** is an
  overall gain (pull it down when you boost, to avoid clipping)
- **Preset** has starting points (Bass boost, Vocal clarity, Podcast
  mic, …); up to 12 bands
- **default points**: the first time a device's EQ is opened it gets
  flat, labelled handles on the areas worth tuning -- voice points on a
  microphone (Boom, Mud, Boxy, Nasal, Presence, Sibilance, Air), audio
  points elsewhere (Sub-bass, Bass, Low-mids, Mids, Upper mids, Presence,
  Air). They do nothing until you move one; the first edit switches the
  EQ on. Preset → *Voice / Audio tuning points* brings them back
- **Lock X** (or hold **Shift** while dragging) keeps a handle on its
  frequency, so dragging only changes the gain
- behind the curves, the **live spectrum** of what is coming out of the
  device right now, after the EQ. **Smoothing** blends it across
  neighbouring frequencies, **Time smoothing** stops it jumping large
  amounts between frames; both are on by default with an adjustable
  amount (remembered in layout.json). Wherever either one is reshaping
  the spectrum it is tinted in its own colour (see the legend), stronger
  the harder it is working
- **Listen** plays the device through your speakers while you tune it

### Volume memory

KDE Plasma's device volumes sometimes come back wrong after a reboot (or
jump on their own when a device re-appears). The daemon remembers every
device's volume and mute -- the ones Plasma's volume applet shows: your
real outputs and inputs, and Conduit's Virtual Speaker / Mic (Plasma's
main slider) while their Conduit volume is 1.0 -- in
`~/.config/conduit/.volume_memory.json`, and puts them back:

- when a device appears (boot, profile switch, Bluetooth reconnect) it
  gets its remembered volume, and is held there for a few seconds so
  WirePlumber's own late restore can't win
- any change after that (Plasma's slider, the volume keys) is yours and
  is remembered
- **Lock Volume** (right-click a device or hub) also undoes changes
  nobody asked for while the device is running -- unlock it to change it
- turn it all off in the **Polling** menu: *Remember device volumes*

App streams aren't touched (WirePlumber restores those per app).

### Soundboard

A library of sounds you can play *into* any Conduit device -- the Virtual
Mic (everyone in your call hears them), the Virtual Speaker, or a Custom
Conduit.

- **Turn it on per device**: the **Soundboard** checkbox in a device's
  List header, **Soundboard** in its hub menu on the graph, or the
  **Play into** checkboxes at the top of the Soundboard window
- **A volume per device**: the box next to each device under **Play
  into** (or **Soundboard Volume…** in its hub menu) sets how loud the
  soundboard plays into that device, 0 to 10 -- e.g. 5.00 into the mic
  and 0.50 into the speaker you monitor on (the same scale as Conduit's
  other volumes). It is the volume of that device's soundboard sink, so
  it also changes sounds that are already playing, and the command line
  uses it too. A sound's own volume, the master volume and
  `--sound-volume` are baked into the audio by ffmpeg as it plays
- **Soundboard** (toolbar) opens the pads: click to play into every
  ticked device; right-click a pad to play into one device only, rename
  it, set its volume, **Copy Command** (for a hotkey) or remove it.
  **Stop All**, a master volume and a filter box are along the top
- **Add Sounds…** (or drop audio files on the window) copies files into
  `~/.config/conduit/sounds`; **Export Pack…** writes the whole library
  as a `.zip` (the sounds + `conduit-soundboard.json`), **Import Pack…**
  reads one back (or any zip / folder of audio files)
- sounds are mixed in **after** the device's EQ and noise suppression,
  so RNNoise doesn't eat them: the daemon gives each device with a
  soundboard a mixing sink (`conduit_soundboard_<device>`) and links it to
  everything listening to the device -- Conduit's links and WirePlumber's
  (apps using the default mic) alike
- WAV / FLAC / OGG / Opus / MP3 play directly with `pw-play`; other
  formats (M4A, AAC, WebM, …) are decoded with ffmpeg

From the command line (bind these to keyboard shortcuts in KDE):

```bash
conduit --soundboard=mic --sound="Air Horn"          # a sound from the library
conduit --soundboard="mic,speaker" --sound=~/clips/bruh.mp3   # any file; several devices
conduit --sound="Air Horn"          # every device whose soundboard is on
conduit --sound="Air Horn" --sound-volume=0.5 --wait
conduit --stop-sounds
conduit --list-sounds
conduit --import-sounds=pack.zip    # or a folder / audio file
conduit --export-sounds=pack.zip
```

`--soundboard` takes `mic`, `speaker` or a Custom Conduit's name, and
turns that device's soundboard on if it was off.

### Meters and controls on the graph

The themes' meters show real levels: Patch Rack's VU needles (RMS) and
LED strips, the Oscilloscope's dB readouts, the terminal's bar meters,
Frosted Glass's bars, the Mixing Desk's strips. Every device carrying
audio gets a tiny `pw-record` capture (`conduit_meter_*`, mono 12 kHz)
linked to it with *passive* links, so a meter never keeps a device
awake; meters stop a few seconds after a device goes quiet, and nothing
is metered while the graph isn't shown or Animations are off.

Controls a theme draws on a cell work: Patch Rack's ON/OFF toggle,
the Mixing Desk theme's MUTE buttons, the Schematic's open switch and
the terminal's [BLOCKED] line all block / unblock the device when
clicked (the pointer turns into a hand over them).

### Listen to this Device

Right-click any cell or hub → **Listen to this Device** (or tick
**Listen** in its EQ window) to hear it through your real speakers --
handy for hearing your own mic with its EQ and noise suppression. It is a
`pw-loopback` from the device to the output the Virtual Speaker plays on
(or the cell marked Real Speaker, or the default hardware sink). Cells
being listened to show **LSN**. It follows the device if it restarts or
appears later, is never saved, and stops when Conduit closes. The Virtual
Speaker itself can't be listened to: you already hear it.

How it works: like noise suppression, an enabled EQ is a small
`pipewire -c` helper the daemon runs (PipeWire's builtin biquad filters,
no extra packages). The hub's output is routed through it, so everything
the hub feeds -- speakers, apps recording the mic, noise suppression, a
conduit's mic tap -- gets the equalised signal. Dragging a handle is
pushed into the running filter live (`pw-cli set-param`); adding,
removing or retyping a band restarts just that helper (a brief moment of
un-equalised audio, no silence). On the mic the order is hub → EQ →
noise suppression.

The spectrum comes from a capture stream (`pw-record`, falling back to
`parec`) that exists only while the EQ window is open. If neither tool
can capture, the graph says so and everything else still works.

## Noise Suppression

Needs a one-time opt-in in your NixOS config before it's usable at
all:

```nix
services.conduit.noiseSuppression.enable = true;
```

Rebuild, and the "Noise Suppression" button on the Microphone box
(and on any Custom Conduit box with "As Microphone" ticked) becomes
functional. On the canvas, picking a method splits the hub in two: the
Virtual Mic on top, the processor below it, with a dashed connector
between them. The processor's ports are linkable like any other cell. Unlike the two main virtual devices, nothing is
statically declared beyond that one option — picking a method spawns
a small dedicated PipeWire helper process for exactly that one thing,
and switching back to None (or removing whatever was using it) kills
it again. Nothing extra sits in your graph the rest of the time.
Expect a brief (~1-2 second) delay the first time you pick a method
for something, since it's starting a fresh process rather than
grabbing a pre-warmed one.

- **RNNoise** — a dedicated neural-network denoiser (needs nixpkgs'
  `rnnoise-plugin` package, pulled in automatically once the option
  above is enabled). Light on CPU, good quality.
- **DeepFilterNet 3** — a newer neural denoiser (nixpkgs' `deepfilternet`
  LADSPA plugin, also pulled in by the option). Cleaner than RNNoise on
  keyboards, fans and other voices in the room, at more CPU. Its model
  only runs at 48 kHz: the filter is pinned to 48 kHz and PipeWire
  resamples around it. Two models (**DeepFilterNet Model** in the noise
  suppression menu, per device):
  - **Low latency** (`DeepFilterNet3_ll`, what nixpkgs builds) — less
    delay, very slightly less clean.
  - **Full** (`DeepFilterNet3`) — a bit cleaner, about 40 ms more delay.
    The model is compiled into the plugin, so this is a second build of
    it, made only when you ask for it (it isn't in the binary cache; the
    first rebuild compiles it, a few minutes).
- **DPDFNet** (experimental) — Ceva's 2025 models: DeepFilterNet2 with
  dual-path RNN blocks added. There's no PipeWire plugin for it, so a
  small helper (`conduit_dpdfnet.py`) runs the model between a
  `pw-record` input and a `pw-play` output; it looks and links like the
  others. The model is mono (both channels are mixed, denoised and
  sent to both). Models: **DPDFNet-2** (lighter) and **DPDFNet-8** (the
  best, about 3× the CPU), both the 48 kHz builds. The chosen model is
  downloaded once from HuggingFace (`Ceva-IP/DPDFNet`) into
  `~/.cache/conduit/dpdfnet` the first time it's used, and the audio
  passes through unprocessed until it's ready. Its latency is roughly
  the full DeepFilterNet's plus a little for the pipes.

**Strength** (DeepFilterNet and DPDFNet, in the noise suppression menu):
Light 6 dB, Medium 12, Strong 24, Very strong 48, Maximum 100 (default),
or Custom -- how far it may pull noise down; lower keeps some room tone
and sounds more natural. **Tune Strength While Listening…** opens a
slider with **Listen** (hear the denoised device on your speakers) and
**Original** (A/B against the device before noise suppression); the
daemon pushes each change into the running filter live, no restart.

The models' defaults are set in your NixOS config; picking one in the
app (**Model ▸ Low latency / Full / DPDFNet-2 / DPDFNet-8**) overrides
it for that device, and **Default** goes back to the config's:

```nix
services.conduit.noiseSuppression = {
  enable = true;
  deepFilterNet.model = "full";          # "low-latency" (default) | "full" -- builds the full plugin
  deepFilterNet.buildFullModel = true;   # build it (so it can be picked in the app) without making it the default
  dpdfnet.enable = true;                 # default; pulls in Python with numpy + onnxruntime
  dpdfnet.model = "dpdfnet8";            # "dpdfnet2" (default) | "dpdfnet8"
};
```

Methods or models that aren't installed show as "(not installed)" in
the menus (the daemon writes what it can run to
`~/.config/conduit/.capabilities.json` when it starts).

- **WebRTC** — PipeWire's built-in noise suppression, no extra package
  needed, but per real-world reports noticeably weaker than RNNoise.
  Included as a no-extra-dependency fallback. Each instance still
  costs 4 nodes rather than RNNoise's 2 (the underlying echo-cancel
  module requires an echo-reference sink/playback pair even though
  nothing feeds it in this standalone use, which is what shows up as
  "Echo Cancel" entries in qpwgraph) — but only while something is
  actually using it, not permanently.

Every consumer (the Virtual Mic, each Custom Conduit) gets its own
fully independent instance, even if two things pick the same method
at once — never shared, since sharing would mean their audio gets
mixed together *inside* the processor before either is denoised.

For the Microphone box specifically, turning this on moves every link
that read from the Virtual Mic over to the processor (and back when you
turn it off), and the processor's output becomes the default input
device -- so it doesn't matter which way an app reaches the mic.

## Headphone Level and Loudness Limit

Conduit's version of iOS's hearing features: a **Headphone Level** Plasma widget and a
**Loudness Limit** that keeps what you hear under a level you choose.

**The widget** (right-click the panel > Add Widgets > *Headphone Level*, or it shows up in
the system tray's Hardware section while headphones are connected). The panel icon has a live
level pill; the popup shows:

- the live level in dB with **OK** / **Loud** (above 80 dB), on a tall meter with the 80 dB mark
- **Last 7 Days**: the average while listening, listening time, a bar per day, and how much of
  the weekly allowance you've used (WHO / ITU-T H.870: 80 dB(A) for 40 hours a week; every
  +3 dB halves the time). Past 100% you get a notification, once a day
- **Reduce Loud Audio**: Conduit's Loudness Limit on/off and its level (below)
- **Devices and Calibration**: which outputs count as headphones and how loud each one is

**In Conduit's tray icon too.** When Conduit is closed to the tray, its icon gets the same
features: a level pill beside the logo while headphones play (green, yellow when loud;
*Show Level on Tray Icon* turns it off), the level and the 7-day summary in its tooltip, and a
*Headphone Level* section in its menu -- the level and week, Reduce Loud Audio, the limit's
level, each device's Auto / Headphones / Speakers and calibration, and **Headphone Level…**, a
window laid out like the widget's popup.

**How it's measured.** `conduit-hearing` (a user service, `services.conduit.hearing.enable`,
on by default) taps each headphone output passively -- Bluetooth, headsets, the analog jack
when its *Headphones* port is in use, or anything you mark -- and A-weights the audio like a
dB(A) meter, per ear. **The dB values are estimates**: iOS knows exactly how loud AirPods get;
Linux only knows the digital level and the volume, so each device has a **calibration** -- how
loud it plays a full-scale tone at 100% volume (100 dB by default; most headphones are
95-110 dB, see the "max SPL" or sensitivity spec). With nothing playing it does no work, and
after 30 s with nothing audible the meter shows "--" (until then a pause or quiet stretch shows the
level falling, down to 0, instead of flicking to "--"; muting an output shows "--" right away).
History is kept per hour for 8 days in `~/.local/state/conduit/hearing-history.json`. The
widget reads the live state ten times a second from the service at `127.0.0.1:47823/status`
(local only; `CONDUIT_HEARING_PORT` changes it), falling back to the status file. While a meter
is on screen (the widget's popup, its panel pill while something plays, or Conduit's Headphone
Level window) it also polls `/level` 60 times a second; asking is what makes the service measure
every chunk PipeWire hands it (a sliding 64 ms window, ~47 new readings a second) instead of
every 64 ms, and it drops back a second after the last ask.

```
conduit-hearing status                      # what the widget shows, as JSON
conduit-hearing set calibration <sink> 106  # node name, e.g. bluez_output.XX_XX.1
conduit-hearing set kind <sink> headphones  # auto | headphones | speakers
conduit-hearing set notify off
```

**Loudness Limit** (the **Limit** button in a box's header -- Graphical and List tabs -- or
right-click > *Loudness Limit*, or the widget's *Reduce Loud Audio*). The button opens a small
panel: drag the slider (it applies while you drag, so you can set it by ear), - / + for 1 dB
steps, or a preset; scroll on the button to nudge it 1 dB.

**On anything:** every box (Virtual Speaker, Virtual Mic, custom conduits) and every app or
device -- right-click it in the graph > *Loudness Limit*, or the **Lim** button on its row in
the List tab. On an app it limits what that app plays (just Discord, just a game); on an
output (your headphones) what goes into it. What you hear is set in estimated dB (the ceiling
follows the volume of whichever outputs the audio actually reaches, through the Virtual
Speaker and anything else); on the **mic side** it's a plain digital peak level in dBFS
(-1 to -20 presets), so shouting or a loud bang can't blow out the people you're talking to.

**Don't limit.** A limit on an output (or Reduce Loud Audio) can leave things out: the panel's
*Don't limit* list (and right-click > *Loudness Limit* > *Don't Limit*) has a checkbox for
everything feeding it -- apps playing straight into it, the Virtual Speaker or anything else
linked to it. Ticked ones skip the limiter and play straight in, at full volume (WirePlumber
is pointed back at the output so it stays that way); untick to put them back through. It also lists what's *inside* the conduits linked to the
output ("kopuz (in Headphones)", "Spotify (in Virtual Speaker)"): a conduit mixes everything
in it, so one of those is taken out of the mix -- it skips the conduit's mix but not its sound:
it gets its own copy of the conduit's EQ (following your edits live), the link and conduit
volumes multiplied, and the conduit's mute still silences it -- then straight to wherever the
conduit leads. An app in several boxes is excluded everywhere at once, and so is every stream it opens (a player that
reopens its output per track). If an app reaches an output by two ways at once, the daemon log
says so (`warning: ... by 2 ways`): two copies a few ms apart thin out the bass.

**Hard or elastic.** *Hard limit*: nothing goes above the level. *Elastic*: quieter audio is
untouched, and above the level sounds are squeezed instead of cut off -- every extra dB comes
out as 1/ratio of a dB, so louder stays louder, just much less so. At 85 dB, 2:1 (Medium)
gives 95 -> 90, 105 -> 95, 115 -> 100; Gentle 1.5:1, Firm 3:1, Strong 4:1, or any ratio
on the panel's slider (it shows your mapping as you drag). It's swh-plugins' SC4 compressor
measuring loudness (RMS) the way the Headphone Level widget does, so its level means the same
thing; the widget, the tray menu and `conduit-hearing set limiter-style elastic` /
`limiter-ratio 2` have it too.

What it does: a lookahead peak limiter (swh-plugins' Fast Lookahead
Limiter, 5 ms) spliced in after the device's equaliser, so **sudden loud sounds are caught
before they play**, not turned down after. You set the ceiling in the same estimated dB as
the widget (presets 75-100, or Custom); the daemon works out the matching digital level from
each output's volume and calibration and **follows the volume live** -- turn your headphones
up and the limit holds. Quieter audio passes untouched. Notes:

- it covers what plays through the Virtual Speaker (or that custom conduit); an app routed
  straight to a hardware output bypasses it
- soundboard sounds go *into* the limiter, so they can't get past it either
- it's a ceiling on peaks, so the measured average sits a little under it
- with no calibration set it assumes 100 dB; set yours for the number to mean much

## Troubleshooting

Check the daemon's logs:

```fish
journalctl --user -u conduit-daemon -f
```

Each time the daemon (re)starts it logs a one-time inventory of every
node PipeWire currently knows about, including port counts -- if a
device isn't showing up in Conduit's dropdowns, grep for it there:

```fish
journalctl --user -u conduit-daemon -n 300 --no-pager | grep -i vencord
```

`in_ports=0 out_ports=0` on a device means it genuinely has no usable
ports at that moment (e.g. queried before or after the app that owns
it finished setting it up) -- restart the daemon while the device is
actually active and check again.

If a Noise Suppression selection doesn't seem to be doing anything,
the daemon logs every spawn/stop of its helper processes:

```fish
journalctl --user -u conduit-daemon -n 100 --no-pager | grep -i "noise suppression\|ns_"
```

You should see a "started <method> noise suppression for ..." line
with a pid, and its stderr (if the spawned `pipewire` process itself
hit an error -- bad plugin path, missing library) shows up in this
same log, since it inherits the daemon's own stdout/stderr rather than
being silenced. No such line at all means `sync_noise_processors`
never tried -- check that `services.conduit.noiseSuppression.enable`
is actually set and rebuilt, and for RNNoise / DeepFilterNet / DPDFNet that
`CONDUIT_RNNOISE_LADSPA_PATH` / `CONDUIT_DEEPFILTER_LADSPA_PATH` reached the daemon's environment
(`systemctl --user show conduit-daemon -p Environment`).

If `nixos-rebuild` fails on a fresh clone with an error about
`environment.etc."pipewire<...>"` no longer being supported, you're on
an older copy of this repo from before that got fixed -- `git pull`
and rebuild again.

Check the virtual devices exist:

```fish
wpctl status
```

You should see `Conduit Virtual Speaker` and `Conduit Virtual Mic`
listed under Sinks/Sources. If they're missing, `nixos-rebuild switch`
didn't apply, or PipeWire needs a restart to pick up the new
`/etc/pipewire/pipewire.conf.d/` file:

```fish
systemctl --user restart pipewire pipewire-pulse wireplumber
```

Inspect the current graph directly:

```fish
pw-dump | less
```

Restart the daemon manually if needed (the GUI already does this on
every save):

```fish
systemctl --user restart conduit-daemon
```

### Pops when the sample rate changes / music sounds slightly lossy

Conduit's module keeps PipeWire's graph at one rate (`services.conduit.audio.lockRate`,
default 48000): if the graph follows the music instead, every track at a different rate
reopens the sound card and restarts each filter on the way -- a pop. Tracks at other rates
are resampled once, when they enter PipeWire, at `services.conduit.audio.resampleQuality`
(default 10, transparent; PipeWire's own default of 4 is slightly lossy-sounding). Both go in
before your own `services.pipewire.extraConfig` drop-ins, so a clock setting of yours (e.g.
`default.clock.allowed-rates` in a low-latency snippet) still wins -- check with
`pw-metadata -n settings`. Set either to `null` to leave PipeWire's setting alone. Apps
started before the rebuild keep the old resampler until they're restarted.

### Audio doubles for a moment / a new app takes a moment to connect

Both were the same thing: the daemon used to look at PipeWire only every
2 seconds. WirePlumber links every stream to the default device whenever
it rescans (any app starting, a notification sound, a new browser tab),
and until Conduit removed such a link the stream was heard twice -- once
direct, once through Conduit's own path -- for up to 2 s; a new stream
likewise waited up to 2 s for its links. The daemon now reacts to
PipeWire's change events (see **Polling** above), so both windows are a
few tens of milliseconds. Two related bugs are fixed with it: a link
with a volume other than 1.0 left WirePlumber's direct link in place
*permanently* (ungained audio next to the gained copy), and a master
volume set back to 1.0 never actually returned to 1.0.

If you still hear a blip: make sure Polling shows "instant", and check
`journalctl --user -u conduit-daemon -f` -- "can't start pw-dump
--monitor" means it fell back to the timer.

## Config format

`~/.config/conduit/state.json`, schema version 2 (the full description
is at the top of `conduit_core.py`):

```json
{
  "version": 2,
  "speaker": {"enabled": true, "volume": 1.0, "muted": false},
  "mic": {"enabled": true, "volume": 1.0, "muted": false, "noise_suppression": "rnnoise"},
  "daemon": {"instant": true, "poll_ms": 2000},
  "custom": {"next_id": 2, "conduits": [
    {"id": 1, "name": "Game Audio Mix", "enabled": true, "as_speaker": true,
     "as_microphone": true, "mic_noise_suppression": "webrtc", "volume": 1.0, "muted": false}
  ]},
  "cells": [
    {"id": "c1", "label": "spotify", "box": "speaker", "speaker": false, "volume": 1.0,
     "blocked": false, "color": null, "auto_detect": {"prefix": false, "keyword": false,
     "keyword_text": "", "same_app": false, "anti": false, "anti_keyword_text": ""},
     "events": [{"kind": "active", "outcomes": {"c2": "block"}}]},
    {"id": "c2", "label": "Analog Stereo Speakers", "box": "speaker", "speaker": true, "...": "..."}
  ],
  "links": [
    {"id": "l1", "src": "c1", "src_port": "FL", "dst": "c2", "dst_port": "FL",
     "volume": 1.5, "blocked": false, "color": null, "anti": false},
    {"id": "l3", "src": "c1", "src_port": "*", "dst": "hub:speaker", "dst_port": "*",
     "volume": 1.0, "blocked": true, "color": null, "anti": true}
  ],
  "next_cell_id": 3, "next_link_id": 4
}
```

- Hubs aren't cells; links name them as `hub:speaker`, `hub:mic`,
  `hub:custom.<id>`, `hub:custom.<id>.mic`, and the processors
  `ns:mic` / `ns:custom.<id>`.
- Ports are PipeWire channel names (`FL`, `FR`, `MONO`, ...). `*` means
  every port; it's what anti-links use.
- `daemon`: the polling settings. Every hub (`speaker`, `mic`, each
  conduit) may also carry `"eq": {"enabled": true, "preamp": -3.0,
  "bands": [{"type": "peaking", "freq": 1000, "q": 1.0, "gain": 4.0,
  "enabled": true}]}` -- types: peaking, lowshelf, highshelf, highpass,
  lowpass, notch.
- A blocked link is an anti-link: that pair is never linked, whoever
  makes it. A blocked cell is silent.

**Migration.** The first time the new daemon or GUI sees an old config,
it copies it to `state.v1.backup.json` and converts it: every list entry
becomes a cell with explicit L→L / R→R links (Mono entries: every port
to every port -- the Mono checkbox is gone, per-port links cover it);
`enabled: false` entries become blocked links; Bypass entries become
direct links to the Destination, which becomes a speaker cell, plus the
default anti-link; entry volumes move to their links. To go back, stop
the daemon and copy the backup over `state.json`.

`.link_cache.json` (what the daemon managed last cycle, so removing a
link undoes it once even across the restart) is unchanged and still safe
to delete.

## Repo layout

```
flake.nix              nixosModules.default + the conduit package / app
module.nix             services.conduit options, virtual devices, the daemon's user service
package.nix            the package (scripts, vendored qt_ui_kit, fonts, icons, wrapper)
conduit_core.py        state schema + migration, PipeWire parsing, the link plan (shared)
conduit_eq.py          equaliser: filter-chain config, live controls, response maths (shared)
conduit_daemon.py      the router: event-driven reconcile, helpers (NS / EQ), cell events
conduit_gui.py         window, editor switch, toolbar, theme switcher, tray, CLI flags
conduit_controller.py  the GUI's model: edits, auto-apply / save, live refresh
conduit_graph.py       the node canvas (interaction; all drawing is the skin's)
conduit_skin_base.py   what a theme is + the Studio look; shared cell geometry
conduit_skins.py       the ten themes
conduit_desk.py        the Mixing Desk editor
conduit_eqview.py      the equaliser window, spectrum analyser and smoothing
conduit_listen.py      "Listen to this Device" (pw-loopback to the real speakers)
conduit_meter.py       real levels for the themes' meters (passive pw-record taps)
conduit_dpdfnet.py     DPDFNet noise suppression helper (pw-record -> ONNX model -> pw-play)
conduit_hearing.py     headphone level / exposure service + CLI (the Plasma widget's backend)
conduit_hearingview.py Headphone Level in Conduit's tray icon and its window
conduit_limitview.py   the Loudness Limit panel
plasmoid/              the "Headphone Level" Plasma 6 widget (QML)
conduit_nstune.py      "Tune Strength While Listening…"
conduit_soundboard.py  the soundboard library, packs, playback and its command line
conduit_soundboard_view.py  the Soundboard window
conduit_list.py        the list editor
conduit_header.py      a box's header (shared by the editors)
conduit_dialogs.py     auto-detect, noise suppression, volume, colour, New Cell, events
conduit_layout.py      layout.json (positions, zoom, dividers, theme, remembered devices)
qt_ui_kit/             vendored theming / widget kit (read its UI_THEMING_GUIDE.md)
assets/                logo, fonts/ (SIL OFL, see fonts/LICENSE.txt)
tests/                 fake PipeWire + daemon, GUI, theme, menu and screenshot tests
```

## Tests

No real PipeWire needed -- `tests/fake_pw.py` emulates `pw-dump`,
`pw-link`, `pw-cli` and `wpctl`:

```fish
cd conduit
python3 tests/test_core_daemon.py                                   # model, migration, daemon
QT_QPA_PLATFORM=offscreen python3 tests/test_gui.py                 # real mouse events on the canvas / lists
QT_QPA_PLATFORM=offscreen python3 tests/test_menus.py               # every context-menu action
QT_QPA_PLATFORM=offscreen python3 tests/test_themes.py              # all themes, the EQ window, the desk
QT_QPA_PLATFORM=offscreen python3 tests/test_soundboard.py          # soundboard, the NS tuner / model menus
python3 tests/test_hearing.py                                       # headphone level math, devices, exposure (needs numpy)
python3 tests/test_dpdfnet.py                                       # DPDFNet's audio path (needs numpy, onnx, onnxruntime)
QT_QPA_PLATFORM=offscreen python3 tests/render_screens.py /tmp/shots  # screenshots
```

(They need Python 3.11+ with PySide6, e.g.
`nix shell --impure --expr 'with import <nixpkgs> {}; python3.withPackages (p: [p.pyside6 p.numpy])'`.)
