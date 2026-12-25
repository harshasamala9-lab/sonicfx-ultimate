# SonicFX Ultimate

A free, local, open-source **system-wide audio enhancer for Linux and Windows**.
It applies real-time parametric EQ presets (all-in-one, cinema immersion, music,
night, peaceful, headphones, voice, gaming, bass) to live audio from browsers,
VLC, games and any desktop app.

* **Linux** uses PipeWire's native C `filter-chain` DSP. It can optionally become
  your default output so everything is processed, with the previous default
  saved and restored.
* **Windows 10/11** uses the free, open-source **Equalizer APO** native C++ APO
  as the real-time DSP backend. SonicFX is the controller: it writes a safe
  Equalizer APO include and never puts Python in the audio path.
* No subscriptions, accounts, ads, paid APIs or cloud processing.
* Explicit and honest limits — see `docs/feature-limitations.md`. It does not
  claim Dolby/Dolby Atmos compatibility and does not fake unavailable features.
* **Cinema Immersion** is available on both platforms: a stereo tonal curve with
  deep bass, focused dialogue and airy highs. It is not object audio and is not
  a Dolby Cinema/Atmos implementation.
* **Cinema Theatre** is the one-click large-hall scene: a theatre EQ preset
  (deep impact, anchored dialogue, open air), a synthetic theatre hall room
  (long predelay, long decay, enveloping surrounds), the 7.1.4 bed and
  stronger intensity/width/bass — with output mode still Auto per device.
  It is a bundle of the controls below, not a measured theatre or object
  audio.
* **Virtual Cinema 7.1** is the Linux native stage: a virtual 7.1.4-style HRTF
  ring or a height-free 7.1 bed on headphones, transaural width/room processing
  on stereo speakers, discrete 5.1/7.1 output only on devices that really
  expose 6 or 8 channels, and a manual **bass-only** mode with an adjustable
  40–160 Hz Linkwitz-Riley low-pass, gain, phase and limiter. Bass-only writes
  the identical mono extract to both stereo channels (explicitly not LFE) or
  to the real LFE channel of a 6/8-channel device. It is an upmix/extract
  effect, not Dolby Atmos, object audio, or decoding of a discrete surround
  source. See [`docs/cinema-spatial.md`](docs/cinema-spatial.md).
* **Black Meridian** is an original 2:08 score delivered as an **18-track ADM
  BWF master** (7.1.2 bed plus four static overhead and four moving objects)
  and a **discrete 12-channel 7.1.4 PCM print**. The Cinema card can play the
  print directly on a device exposing all 12 matching input ports, bypassing
  stereo and virtual processing. On a live physical 2-channel output it can
  instead prepare (once, cached in the app state directory) and play a clearly
  labelled **derived 2-channel HRTF headphone monitor** of the print, with a
  120 Hz LR4 mono bass bus; that monitor is not 7.1.4 loudspeaker playback and
  is never written into `soundtrack/`. No stereo/binaural master is shipped.
  See [`soundtrack/README.md`](soundtrack/README.md).
* **Optional EasyEffects bridge (Linux):** chain SonicFX into EasyEffects'
  `easyeffects_sink` so its Bass Enhancer and Bass Loudness run after SonicFX.
  The toggle snapshots EasyEffects' configuration first, removes `sonicfx_out`
  from its blocklist, enables both plugins with conservative settings, and
  reduces SonicFX bass in bass-only mode for headroom. Stereo bass-only uses an
  LFE-derived mono bus through EasyEffects; a real 6/8-channel bass-only
  device bypasses the stereo sink and receives the physical LFE channel.
  EasyEffects must already be installed and running; its sink is stereo, so
  discrete 5.1/7.1 is not carried through it. Restore commands and limits are
  documented in
  [`docs/cinema-spatial.md`](docs/cinema-spatial.md).
* **Headphones** uses the same measured-SOFA binaural HRTF stage on Linux, but
  pins the mode to binaural so it works on any stereo output even when device
  metadata does not identify headphones. On Windows it applies its tonal curve
  only, because Equalizer APO has no SOFA HRTF renderer.
* **Peaceful** is a gentle, low-fatigue EQ curve for quiet listening. It is
  device-independent and needs no spatial stage.
* **Wave Studio** is the new audio-reactive visualiser: six modes (Cinematic
  Wave, Particle Reactor, 3D Cinema Space, Spectrum Nebula, Spectrogram Flow and
  Light Wave) driven by real FFT/band/transient analysis of a passive monitor
  capture. It only *observes* a `*.monitor` source with a second read-only
  capture; it sits nowhere in the DSP path and never blocks the PipeWire audio
  thread. All visuals are decorative — the wavelength-inspired Light Wave mode
  is not an optical or spectroscopic measurement, and no mode is a certified
  level/history measurement tool.

![SonicFX Ultimate window](docs/ui-preview.png)

## Install

### Windows 10/11 x64

Requires **8 GB RAM**, **4 GB free disk**, Administrator once, and a reboot after
the Equalizer APO driver install.

```powershell
# Elevated PowerShell, from a checkout:
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\install-windows.ps1
```

Over SSH as an administrator, without launching a GUI in the remote session:

```powershell
$url = 'https://raw.githubusercontent.com/harshasamala9-lab/sonicfx-ultimate/main/scripts/install-windows.ps1'
$dst = "$env:TEMP\sonicfx-install.ps1"
Invoke-WebRequest $url -OutFile $dst -UseBasicParsing
powershell -NoProfile -ExecutionPolicy Bypass -File $dst -NoLaunch
```

The installer checks the RAM/disk target, prefers **uv** with `uv.lock`
(falling back to Python 3.12 and `venv`), verifies and installs Equalizer APO 1.4.2,
grants write access to Equalizer APO's config folder, and adds shortcuts. It
does **not** change the Windows default output. After the first launch, click
**Open Equalizer APO** and tick your speakers/headphones once.

![SonicFX Ultimate on Windows](docs/ui-preview-windows.png)

Full details, troubleshooting and the physical validation checklist:
[`docs/windows.md`](docs/windows.md).

### Linux (Ubuntu / Linux Mint / Debian)

From a checkout:

```bash
bash scripts/install-linux.sh
```

Remote install over SSH:

```bash
ssh user@host 'bash -s' < scripts/install-linux.sh
```

The installer checks **8 GB RAM / 4 GB free disk**, installs the minimal
PipeWire/Qt runtime packages plus `libmysofa1` (MIT KEMAR HRTF) and
`swh-plugins` (look-ahead limiter), creates `.venv` with **uv** and `uv.lock`
when uv is installed (otherwise the distro Python tools), installs the app and adds
`~/.local/bin/sonicfx` plus a desktop entry. It does not install the large
optional LADSPA/LV2 plugin set and does not touch the default sink.

Low-resource details and flags: [`docs/install-low-spec.md`](docs/install-low-spec.md).

## Run it

### Linux

```bash
~/.local/bin/sonicfx
```

On first launch the window starts the engine, selects the current default
hardware output and — because this profile opted in — makes **SonicFX the
default output**. Apps keep playing normally; their audio is routed through
SonicFX and then to the chosen device. The **Songs / Music** preset is the first
choice, with **Best All In One** and **Cinema Immersion** one click away.

* Toggle **Use SonicFX for all system audio** at any time.
* **Stop engine** (or closing the window) restores the previous default device
  and stops the chain. If the previous device has disconnected, the selected
  output is used instead.
* To open the Black Meridian player without starting system-wide DSP, run
  `~/.local/bin/sonicfx --start-stopped` (or from an uninstalled checkout,
  `uv run --no-sync sonicfx --start-stopped`). This only affects that launch.
* **Launch SonicFX at login** is enabled on first run so default routing
  survives a reboot; untick it to opt out.
* On Wayland sessions the app starts through **XCB/XWayland** by default; the
  native Wayland Qt plugin crashed after a preset change on the test host.
  Set `QT_QPA_PLATFORM=wayland` to opt back in.
* DSP edits regenerate the chain and briefly restart it (debounced; ~150–260 ms).
  This is a PipeWire filter-chain limitation and is shown honestly in the UI.
* Everything is local. The app does not require an internet connection.

The default-routing preference and the previous device are stored in
`~/.local/state/sonicfx/routing.json`; window and audio preferences live in
`~/.config/SonicFX/`. See `docs/stage4-gui-routing.md` for the live verification
and safety rules.

### Windows

Launch **SonicFX Ultimate** from the Start Menu, desktop shortcut, or the
Startup entry. The app starts the Equalizer APO backend when it finds a valid
install. The **Meter output** selector only chooses which endpoint's peak level
is shown; it does not route audio. Equalizer APO applies to the endpoints ticked
in its own Device Selector — the app never switches the Windows default device.

DSP edits are written atomically to Equalizer APO's `config\sonicfx.txt`. The
user's own `config.txt` is preserved, and a one-time
`config.txt.sonicfx-backup` is made before the `Include: sonicfx.txt` line is
added. **Stop** removes the include, so the user's EQ is untouched.

## Windows validation status

The Windows config renderer, include safety, backups, disable path, autostart
helper and controller have automated tests. **Real Equalizer APO processing and
WASAPI loopback metering have not yet been validated on physical Windows audio
hardware in this repository's CI.** Use the checklist in `docs/windows.md` on a
real Windows 10/11 machine before calling the Windows build release-proven.

## Black Meridian soundtrack

`Black-Meridian-ADM.wav` (18-track, 48 kHz/24-bit ADM BWF) and
`Black-Meridian-7.1.4.wav` (12-channel, 48 kHz/24-bit 7.1.4 PCM) are original
renders of the 2:08 cue in [`soundtrack/`](soundtrack/README.md). The score
moves from low drones, storm, offstage calls and silence into full brass,
war drums, choir, strings and four travelling objects, with authored silence
before its major impacts.

With the render present, **Play Black Meridian · 7.1.4** appears in the Cinema
card. On a physical PipeWire sink that exposes the exact 12-port map
`FL FR FC LFE RL RR SL SR TFL TFR TRL TRR`, it launches `pw-play` against that
sink's serial with remixing and fallback disabled. On a live physical 2-channel
output with verified FL/FR ports the button becomes **Play Black Meridian ·
HRTF monitor**: it prepares (once, cached under `$XDG_STATE_HOME/sonicfx/monitor/`) and plays a
clearly labelled local HRTF headphone monitor derived from the 7.1.4 print
using MIT KEMAR HRIRs and a 120 Hz LR4 mono bass bus. That monitor is not
genuine 7.1.4 loudspeaker playback and never replaces the masters. On a
5.1/7.1, malformed 12-channel or virtual output the button still responds and
reports which channels or ports are missing; it never substitutes a concealed
stereo/binaural downmix or virtual processing. The app plays only the rendered
7.1.4 print; it does not decode the ADM master.

For Bluetooth headphones use the built-in microphone and select **Switch to
music (A2DP)** if the Cinema card reports call mode. A hands-free profile can switch the
transport to narrow-band mono even when the desktop shows two channels.
The monitor stops if that happens. For a quick bass check, choose **Bass only**
and press **Audio test** for two clean low-frequency sweeps.

The cue rebuilds offline with pinned sample sources and optionally the EBU ADM
Renderer. Full cue map, channel order, rebuild commands, sample credits and
validation are in [`soundtrack/README.md`](soundtrack/README.md).

## Status

| Stage | Scope | State |
|---|---|---|
| 1 | Environment audit, dependency scripts | ✅ done (`docs/stage1-environment-audit.md`) |
| 2 | Offline DSP foundations (design plane) | ✅ done — 71 tests (`docs/stage2-dsp-results.md`) |
| 3 | Real PipeWire filter-chain path | ✅ verified — real DSP measured, 144.6 ms restart (`docs/stage3-results.md`) |
| 4 | PySide6 GUI + explicit routing + default sink | ✅ working live (`docs/stage4-gui-routing.md`); live peak meter ✅, LUFS meter, reconciler and soak still open |
| 5–7 | Spatial/dynamics depth, profiles/diagnostics, packaging | pending |
| Windows | Equalizer APO backend + installer + shared presets | ✅ code/tests; ⏳ physical Windows audio validation pending |

## Quick start (developer)

Install [uv](https://docs.astral.sh/uv/getting-started/installation/).
On Linux, install the system audio dependencies once with
`bash scripts/install-deps.sh`. Then, from the project root on Linux or Windows:

```bash
uv sync --locked --extra dev --inexact
uv run --no-sync pytest
uv run --no-sync ruff check src tests soundtrack
uv run --no-sync sonicfx
```

On Linux, `bash scripts/setup-venv.sh` runs the dev sync plus `sonicfx-check`
and saves the audit in `$XDG_STATE_HOME/sonicfx/environment.json` (by default
`~/.local/state/sonicfx/environment.json`). The Windows backend loads only on
`sys.platform == "win32"`, and its config tests run on any OS.

## Free 4K movie companion (Linux)

A separate, fully free playback stack for watching 4K movies and listening to
music on the same laptop:

```bash
sudo scripts/install-media-4k.sh
```

It installs Intel iHD VA-API hardware decoding, mpv + Celluloid, `yt-dlp` for
YouTube/URL playback, GStreamer VA-API plugins and Firefox VA-API preferences.
Details, verification commands and troubleshooting: `docs/media-4k-setup.md`.
It does not change your default audio devices or SonicFX routing.

## Repository layout

```
src/sonicfx/
  app.py          # Qt bootstrap + platform backend dispatch + error funnel
  autostart.py    # XDG login autostart entry (Linux)
  ui/             # PySide6 window, theme, widgets, Linux controller, Wave Studio
  audio/          # Linux EngineAPI facade + explicit output routing
  pipewire/       # chain generator, supervised daemon, wiring, default-sink routing
  windows/        # Equalizer APO backend, Windows controller, WASAPI meter, autostart
  dsp/            # offline design math (coefficients, response curves, IRs, analysis)
  profiles/       # built-in enhancement presets + custom profiles
  database/       # SQLite persistence
  diagnostics/    # environment audit, logs, recovery
docs/             # architecture, stage results, limitations, Windows guide, licenses
tests/            # pytest suites (live PipeWire suite opt-in)
scripts/          # install / setup / probe / preview / packaging
```

## License

MIT for SonicFX itself. Runtime dependencies each carry their own licenses —
notably Equalizer APO (GPL-2.0), which is installed separately, and PySide6
(LGPL-3.0). See `docs/licenses.md`.
