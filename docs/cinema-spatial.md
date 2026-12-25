# Virtual Cinema 7.1 (Linux native)

**Virtual Cinema 7.1** is the Linux immersive stage. It is a native PipeWire
filter-chain graph built and supervised by SonicFX; Python only designs the
graph, resolves the output mode, generates the room response and observes the
result. It is **not** Dolby Atmos, not an object decoder and not a licensed
Dolby implementation.

The stage has four genuinely different output strategies:

| Mode | Output | What exists physically |
|---|---|---|
| Headphones · binaural | 2 channels | HRTF-rendered virtual bed on stereo headphones |
| Stereo speakers · transaural | 2 channels | A two-channel transaural/ambience renderer |
| Multichannel · discrete | 6 or 8 channels | The real 5.1/7.1 channels of the selected device |
| Bass only · mono sub/LFE | 2 or 6/8 channels | Dual-mono bass on stereo, or the real LFE channel of a 6/8-channel device |

Only the discrete and bass-only modes can create more than two physical output
channels, and only when the selected PipeWire sink really reports 6 or 8
channels. A stereo device never claims eight physical channels, and a stereo
bass-only output is explicitly **not** LFE.

## Open it in the app

The **SONICFX VIRTUAL CINEMA 7.1** card is always present on Linux; selecting a
preset no longer hides or gates it. The **Headphones** preset still pins the
output mode to binaural, because device metadata cannot reliably identify
headphones plugged into an analogue or Bluetooth jack.

The card contains:

* **Virtual surround** — enable or disable the whole spatial stage. The
  equaliser keeps working when it is off.
* **Intensity** — 0–100 %, scales the surround/rear/height feeds and the
  speaker ambience.
* **Bass** — 0–100 %, adds a broad 100 Hz **punch** band plus a 40 Hz deep
  shelf and more LFE gain. This is deliberately audible on small devices:
  laptop speakers and Bluetooth/TWS earbuds get the 80–120 Hz punch they can
  actually reproduce, while a subwoofer gets the deep rumble as well.
* **Width** — 0–100 %, moves side/rear energy outward and changes the
  transaural crossfeed strength.
* **Output** — `Auto`, `Headphones · binaural`, `Stereo speakers ·
  transaural`, `Multichannel · discrete`, or `Bass only · mono sub/LFE`.
* **Crossover** — bass-only low-pass frequency, 40–160 Hz, default **80 Hz**.
* **Sub gain** — bass-only output gain, −24…+12 dB, default **0 dB**.
* **Phase** — bass-only delay at the crossover, 0–180°, default **0°**. This
  rotates the bass-only signal; it is not time alignment with an unknown
  subwoofer. Crossover, Sub gain and Phase are enabled only in bass-only mode.
* **Bed** — `7.1 · no height` (default) or `7.1.4 · height`. This selector
  applies only to the binaural HRTF renderer.
* **Cinema Theatre** — one-click scene button. Applies the **Cinema Theatre**
  EQ preset, the theatre hall room, the `7.1.4` bed, Auto output mode and
  90 % intensity / 85 % width / 70 % bass. It is a bundle of existing
  controls, not a new renderer: output mode stays Auto, so headphones still
  get binaural, stereo speakers transaural and a real 6/8-channel device
  discrete. Every part stays adjustable afterwards, and **Reset** restores
  the defaults.
* **Room** — small room, medium room, large cinema, or **Cinema theatre
  hall**. Binaural and stereo speaker modes use a synthetic room response;
  discrete and bass-only output use the real room and disable this selector
  (the theatre surround tuning below still applies to discrete).
* **Audio test** — plays a short, quiet probe on the active path.
* **Reset** — restores the defaults: enabled, Auto, medium room, 7.1 bed,
  75 % intensity, 65 % width, 50 % bass, 80 Hz crossover, 0 dB sub gain, 0°
  phase.
* **Device** — the same output selector used by the rest of the app, with each
  device's real channel count next to its name, plus **Refresh**.
  If Bluetooth switches to hands-free call audio, **Switch to music (A2DP)**
  requests the highest-priority available music profile on that headset. The
  switch requires an idle headset microphone; select the built-in mic for
  voice input. SonicFX does not change global Bluetooth auto-switch policy.
* **Play Black Meridian · 7.1.4** — present when the bundled score print is
  installed. Clicking it on a selected physical output that exposes all 12
  matching named input ports plays the authored 7.1.4 PCM directly on that
  device, bypassing the virtual stage and EasyEffects. On a selected physical
  **2-channel** output the button is labelled **Play Black Meridian · HRTF
  monitor**: the first click prepares a cached locally derived 2-channel HRTF
  headphone monitor (headphones recommended), clearly labelled as not
  7.1.4 loudspeaker output, then plays it directly. On any other output (5.1,
  7.1, malformed 12-channel or virtual) the button still responds and reports
  the missing channels or port labels instead of playing or downmixing.
* **Visualiser** — a top-down cinema plan with a listener, the eight bed
  indicators, a direction vector, level rings and per-channel activity. In
  bass-only mode it draws one non-directional bass source instead of pretending
  eight surround feeds exist.

## Auto and fallbacks

`Auto` uses PipeWire/WirePlumber metadata plus the sink's channel count:

1. a sink reporting **6 or 8 channels** → **discrete**;
2. headphone/headset/earphone metadata → **binaural**;
3. HDMI/DisplayPort, speaker metadata or built-in analogue output →
   **speaker**;
4. an unknown stereo device → **binaural**, because that is the only stereo
   mode that can actually localise sound.

A manual choice is always available. When a requested mode cannot run, the app
keeps the request but renders the best truthful alternative and displays the
reason in the card:

* **Discrete on a stereo device** → binaural when a SOFA HRTF is installed,
  otherwise transaural stereo. The hint says how many channels the output
  really reports.
* **Binaural without a SOFA file** → transaural stereo. The hint says the HRTF
  is missing; no fake HRTF is substituted.
* **Headphones preset** → binaural on every stereo output. If no HRTF is
  installed, the same truthful transaural fallback applies.
* **Bass only** is a manual mode, not an Auto result. It never needs a SOFA
  file. On a stereo device it renders the summed mono bass identically to FL
  and FR; on a genuine 6/8-channel device it writes only the physical LFE
  channel and mutes the rest. It does not invent an LFE channel on stereo.

## What the native graph does

Both EQ and spatial chains request real-time scheduling for their PipeWire
data thread through the optional `libpipewire-module-rt` (RTKit/portal where
available). They can run without it. Flushing subnormal floats avoids CPU
spikes as long bass notes and reverberation decay. The synthetic room uses
256-frame head and 2048-frame tail partitions, retaining the direct tap at
sample zero. Bass rejoins after the synthetic room, before limiting.

### Headphones · binaural

* `7.1` bed: front L/R, centre, side L/R, rear L/R and LFE — eight virtual
  feeds. Seven are rendered by PipeWire's native SOFA `spatializer`. The bass
  is a **mono bus sent equally to both ears**: the front HRTFs are high-passed
  at 120 Hz and the bass bus is low-passed at 120 Hz, with complementary
  slopes through the crossover. Above 120 Hz the HRTFs localise the front image.
* `7.1.4` bed: the same bed plus four height feeds — eleven HRTF-rendered
  speakers plus LFE. The height feeds are virtual; they do not become physical
  height channels.
* Each feed uses the measured **MIT KEMAR** HRTF
  (`/usr/share/libmysofa/MIT_KEMAR_normal_pinna.sofa`) by default.
* A band-limited centre (120 Hz–7 kHz) is extracted from the mid signal and
  subtracted from front L/R before being sent to the centre virtual speaker.
  This avoids three copies of the same dialogue and the resulting comb filter.
* Bass is managed once. A 100 Hz punch band and a 40 Hz deep shelf
  are applied only to the bass bus, so the boost is heard on small earbuds
  instead of being lost in HRTF low-frequency rolloff.
* Side, rear and height feeds use different all-pass frequencies and delays
  instead of delayed clones, which reduces correlated "phasy" summation.
* The room convolver adds asymmetric lateral early reflections and a damped
  tail to the directional feeds. Normalising the tail by energy keeps longer
  decays from overwhelming the direct signal. At 48 kHz the theatre response
  beyond sample zero measures about −12 dB relative to the direct tap.

### Stereo speakers · transaural

* Mid/side ambience extraction with three decorrelated taps and a common
  high-frequency air tap.
* A synthetic room with a deliberately drier tail than headphone mode (the real
  room already provides reverb).
* Simplified transaural crosstalk cancellation: a delayed, band-limited
  negative copy of the opposite channel with 1.18× makeup gain and a high-pass
  to keep bass mono-safe.
* Best results in the near-field sweet spot, with the speakers toed in and the
  listener on the centre line. It cannot create reliable rear or height images.

### Multichannel · discrete

The capture side of the SonicFX virtual sink stays **stereo**, so ordinary
stereo applications work unchanged. The graph then upmixes that stereo input to
the device's physical channels:

* **7.1 order:** `FL FR FC LFE RL RR SL SR`.
* **5.1 order:** `FL FR FC LFE RL RR`.
* A band-limited centre is extracted from the mid signal. Front L/R use a
  4th-order Linkwitz-Riley high-pass at 80 Hz and the LFE uses the matching
  low-pass, so the sub and mains meet cleanly instead of cancelling. The LFE
  also gets the 100 Hz punch and 40 Hz deep boost from the Bass control.
* Side and rear feeds come from the stereo difference signal, with independent
  all-pass/delay decorrelation. On 5.1 the side pair is folded into the rear
  pair, so no channel is duplicated and no separate side pair is invented.
* The room convolver is skipped: the real loudspeakers and room provide the
  acoustics.
* Every physical channel passes through its **own** limiter instance. The SWH
  look-ahead limiter is a stereo plugin, so each mono channel feeds both
  limiter inputs and only `Output 1` is used. This keeps Centre and LFE
  independent (bass cannot duck dialogue) and preserves the rear/side image.

This is an **upmix of the stereo programme**, not decoding of a discrete 5.1/7.1
source. PipeWire has already folded any multichannel source to the stereo
virtual sink before SonicFX sees it.

### Bass only · mono sub/LFE

This is a deliberate bass-only monitoring mode, not normal playback. Everything
above the crossover is heavily attenuated (24 dB/octave), including dialogue
and vocals. The card says so before the mode is selected.

* The capture side stays **stereo**, so ordinary applications work unchanged.
  A `mixer` sums it 0.5/0.5 into **one mono bus**. A centred signal stays at
  unity gain; hard-panned content is attenuated instead of clipping the sum.
* A 20 Hz high-pass removes DC and inaudible rumble before the bass reaches a
  driver.
* **Crossover:** two cascaded 2nd-order low-passes at the selected frequency
  form a **4th-order Linkwitz-Riley low-pass** (24 dB/octave), adjustable
  40–160 Hz, default 80 Hz. This is what keeps vocals, dialogue and treble out
  of the output.
* **Bass:** a 40 Hz low shelf, up to +12 dB at 100 %. Bass-only uses the deep
  shelf only; the shared 100 Hz punch band is deliberately absent because there
  is no main-channel low end to blend with.
* **Sub gain:** a −24…+12 dB output trim applied after the shelf.
* **Phase:** 0–180° is implemented as a delay of
  `(degrees / 360) / crossover` seconds. At 80 Hz, 180° is 6.25 ms. It rotates
  the bass-only signal; it is **not** time alignment with an unknown subwoofer.
* **Limiter:** the same −1 dBFS look-ahead limiter as the other modes; without
  `swh-plugins` the path uses fixed 0.55× headroom.
* No HRTF, room convolver or synthetic room is used. There is nothing to
  spatialise in a single mono bass bus.

The output mapping is deliberately truthful:

* **Stereo device (2 channels):** the same mono bass feeds both limiter inputs,
  so FL and FR are **identical dual mono**. The card says *both stereo
  channels · not LFE*. This is bass management, not a discrete LFE channel.
* **Genuine 6/8-channel device:** the mono bass is written **only to the
  physical LFE port**, in the device's real channel order
  (`FL FR FC LFE RL RR SL SR` or `FL FR FC LFE RL RR`). Every other physical
  channel is fed the bass bus through a **zero-gain** node. The zero nodes are
  not decoration: PipeWire's filter-chain drops outputs that have no input, and
  an 8-channel playback node silently shrinks back to two ports. Feeding and
  muting them keeps all eight physical ports present.
* Even on a real LFE port this is a **mono bass extract of the stereo
  programme**, not the original LFE track and not decoded object audio. The
  main channels are muted by design, so bass-only is not a way to watch a film
  normally; switch back to another mode for dialogue.

The generated native graph is an ordinary PipeWire configuration file, one per
chain generation, under `~/.local/state/sonicfx/chains/`. To inspect the
bass-only nodes in the active generation:

```bash
grep -nE 'bassMono|bassRumbleHp|bassLp|bassBoostShelf|bassGain|bassPhase|bassLim|bassMute' \
  ~/.local/state/sonicfx/chains/chain-*.conf | tail -40
```

The key nodes are `bassMono` (0.5/0.5 mixer), `bassRumbleHp` (20 Hz),
`bassLp1Lp` and `bassLp2Lp` (the two cascaded low-passes), `bassBoostShelf`
(40 Hz), `bassGain` (linear trim), `bassPhaseDelay` (rotation), the stereo
`lim` or 6/8-channel `bassLim`/`bassSafety`, and `bassMute0…7` for the non-LFE
physical outputs. The file is regenerated and the chain restarted on every
control change; it is not edited at runtime.

### Automatic backup and restore

Selecting bass-only creates a timestamped snapshot **before** the choice is
persisted, under:

```
~/.local/state/sonicfx/backups/bass-only-YYYYMMDD-HHMMSS/
```

It contains the QSettings file, `routing.json`, the supervised chain
configurations, `chain.pid`, `manifest.json`, `environment.txt` (the audio
environment at snapshot time) and a `README.txt` with the exact restore
commands. Missing optional files, such as a routing file before routing was
ever enabled, are recorded as absent instead of failing the snapshot. A backup
failure is reported in the app but does not block bass-only audio.

Restore **while SonicFX is stopped**; QSettings writes its in-memory state on
exit and would overwrite a restored file:

```bash
cd /path/to/SonicFX
.venv/bin/python -m sonicfx.pipewire.backup --list
.venv/bin/python -m sonicfx.pipewire.backup --restore ~/.local/state/sonicfx/backups/bass-only-YYYYMMDD-HHMMSS
```

`--settings PATH` and `--routing PATH` override the destinations. The snapshot
is ordinary files, so it can also be restored without SonicFX:

```bash
cp 'bass-only-.../config/SonicFX Ultimate.conf' \
   ~/.config/SonicFX/'SonicFX Ultimate.conf'
cp 'bass-only-.../state/routing.json' \
   ~/.local/state/sonicfx/routing.json
pactl set-default-sink <previous-sink-from-manifest.json>
```

The manifest records the default sink that was active at snapshot time; the
restore command itself does **not** change the system default.

### EasyEffects serial bridge (optional)

The **System routing** card has **Chain EasyEffects after SonicFX**. When it is
ticked, SonicFX's engine output is wired to EasyEffects' virtual sink instead of
the physical device:

```
apps → sonicfx_sink → SonicFX DSP → easyeffects_sink → EasyEffects → device
```

The bridge is off by default. Enabling it requires EasyEffects to be running so
that the `easyeffects_sink` node exists. It is a Linux/PipeWire feature.

What the toggle changes (all EasyEffects files are snapshotted first):

* removes `sonicfx_out` from `StreamOutputs/blocklist` in
  `~/.config/easyeffects/db/easyeffectsrc`;
* ensures `bass_enhancer#0` and `bass_loudness#0` are present in
  `StreamOutputs/plugins`;
* enables **Bass Enhancer** with `amount=3.0 dB`, `harmonics=2.0`,
  `scope=60.0 Hz`, `blend=0.0` and `floorActive=false`;
* enables **Bass Loudness** with its neutral reference `loudness=-3.1 dB` and a
  `-6.0 dB` output trim;
* restarts EasyEffects only if it was already running, because EasyEffects
  reads its configuration at startup.

The bridge does not change the system default sink itself. The existing **Use
SonicFX for all system audio** switch decides whether apps are routed into
SonicFX. EasyEffects' `StreamOutputs/outputDevice` is pinned to the physical
device chosen in SonicFX, and its live output ports (`ee_soe_output_level`)
are linked to that device with `pw-link`; they are removed from any SonicFX or
EasyEffects sink so EasyEffects can never feed back into its own input. The
SonicFX output selector only lists physical playback devices (virtual sinks are
rejected), remains the physical device the meter follows, and re-pins
EasyEffects when it changes. A runtime watchdog also repairs the EasyEffects
output link if PipeWire or EasyEffects follows the system default while SonicFX
is the default sink. If EasyEffects exits, SonicFX continues directly on the
selected device and reports that the bridge is unavailable; the preference is
kept for the next launch.

In bass-only mode the bridge reduces only the rendered signal, not the saved
controls: the bass shelf amount is multiplied by 0.5 and output gain is lowered
by 3 dB (clamped at −24 dB). This leaves headroom for the two EasyEffects
plugins. Other modes are not attenuated.

Backups are written under:

```
~/.local/state/sonicfx/backups/easyeffects-bridge-YYYYMMDD-HHMMSS/
```

The snapshot contains every EasyEffects `*rc` file, `manifest.json` and a
`README.txt`. Restore while EasyEffects is stopped:

```bash
.venv/bin/python -m sonicfx.pipewire.easyeffects --list
.venv/bin/python -m sonicfx.pipewire.easyeffects --restore \
  ~/.local/state/sonicfx/backups/easyeffects-bridge-YYYYMMDD-HHMMSS
```

`--enable` and `--disable` do the same work from a terminal; `--no-restart`
skips the EasyEffects restart. Disabling removes the bridge by re-adding
`sonicfx_out` to the blocklist and bypassing the two plugins; it does not
restore the snapshot, so later user tweaks to other EasyEffects settings are
preserved. Use `--restore` for a full rollback.

EasyEffects' sink is stereo. While the bridge is active, ordinary cinema
renderers use two channels even if the physical device behind EasyEffects
reports 6 or 8 channels; discrete 5.1/7.1 therefore falls back to binaural
(when a SOFA file is available) or stereo speaker mode. Bass-only is the
exception: on a genuine 6/8-channel device SonicFX bypasses the stereo
EasyEffects sink for that mode and writes the managed mono bass directly to
the physical LFE port. On a stereo device, the same bass bus is an
**LFE-derived stereo fold-down** sent through EasyEffects Bass Enhancer and
Bass Loudness before it reaches FL/FR. The bridge is not a multichannel
surround path.

Live verification (2026-12-03, EasyEffects 8.1.2, PipeWire 1.6.2): the bridge
created its snapshot, removed `sonicfx_out` from the blocklist, enabled both
plugins with the values above, restarted EasyEffects, and SonicFX linked
`sonicfx_out:output_FL/FR` to `easyeffects_sink:playback_FL/FR`. With SonicFX
running, the default sink was `sonicfx_sink`; stopping SonicFX restored the
previous default (`easyeffects_sink`). No acoustic measurement of the two
EasyEffects plugins was made; this verification covers configuration, process
restart and PipeWire routing.

### Cinema bass (all output modes, all devices)

The **Bass** control is not a preset-only or laptop-only tone control. It is a
single, device-independent bass law in the native graph:

* **Punch:** a broad peaking boost at **100 Hz**, up to **+9 dB** at 100 %.
  This is the band small laptop speakers, Bluetooth speakers and TWS earbuds
  can reproduce, so raising Bass is audible on them.
* **Depth:** a low shelf at **40 Hz**, up to **+8 dB**, plus LFE gain rising
  from 0.90× to 1.35×. This is the cinema rumble for headphones with good
  sub-bass and for real subwoofers.
* **Clean crossover:** speaker and discrete modes use a 4th-order
  Linkwitz-Riley split at 80 Hz. Binaural mode uses a 120 Hz mono bass bus and
  high-passes the HRTF front feeds at the same frequency. Both choices avoid
  the deep 55–100 Hz cancellation that a mismatched one-pole crossover creates.
* **Any sink:** the law runs before device routing. Wired headphones, the
  pTron TWS and any other Bluetooth headset, USB DACs, laptop speakers and
  HDMI receivers all get it through the same selected output. Auto still
  chooses binaural/speaker for stereo devices and discrete only for real 6/8
  channel sinks.
* The default is 50 %; Reset restores 50 %. At that setting the measured
  headphone response is about +3–6.5 dB from 25–100 Hz instead of a flat or
  notched low end.

The bass stage is protected by the same look-ahead limiter as the rest of the
graph. On an isolated 48 kHz sink at 100 % bass, the theatre EQ/7.1.4 virtual
bed peaked at 0.54 with the direction and bass probes. Bass-only with the
Bass EQ and an 87 Hz crossover reached the −1 dBFS limiter ceiling. Keep
desktop output at or below 100 %: software boost after limiting can clip.

### Cinema Theatre hall

The **Cinema theatre hall** room is a larger venue than "large cinema":

* **Room response:** ~1.65 s RT60, the maximum hall size, a **34 ms**
  predelay (screen-to-seat distance), more lateral spread and a higher wet
  level than large cinema. The IR file is generated and cached like the
  other rooms; changing to theatre never reuses a large-cinema file.
* **Surround tuning (all renderers):** side feeds gain ×1.30, rear feeds
  ×1.45 and (binaural 7.1.4) height feeds ×1.35, with longer decorrelation
  delays — side 20/28 ms and rear 40/48 ms instead of 12/18 ms and
  25/32 ms. On headphones the surround HRTF radius moves from 1.55 to 2.1,
  while the screen (front/centre) stays at 1.15. Transaural speaker mode
  gets stronger, later ambience taps for the same reason. Discrete mode
  uses the same theatre gains/delays on its physical side/rear channels.
* **Dialogue anchor:** the band-limited centre extraction and its gain are
  deliberately *not* scaled. The hall wraps around the listener; speech
  stays on the screen.
* **Scene button:** **Cinema Theatre** additionally selects the
  `cinema_theatre` EQ preset (deep 60 Hz shelf, 300 Hz mud cut, dialogue
  and clarity lifts), the 7.1.4 bed, Auto mode, and 90/85/70
  intensity/width/bass. On Windows the preset is tonal only.

The hall is still synthetic: no measured theatre IR, no object audio, no
physical height channels, and bass-only mode ignores the room (it has no
surround feeds to envelop).

### Limiting, headroom and transitions

* The SWH `fastLookaheadLimiter` is limited to −1 dBFS. Without
  `swh-plugins`, each channel gets fixed 0.55× headroom instead; the card says
  so.
* The default probes peak at −12 dBFS, leaving room for the EQ and upmix.
* Dragging EQ and Cinema sliders previews the value immediately but submits
  it on release. A committed change can still briefly restart the supervised
  filter chain. The playback transport also matters: a Bluetooth codec can
  add substantial delay independently of the processing time.

## Visualiser truthfulness

The stage is not decorative-only, but it does not pretend to measure what it
cannot see:

* **Discrete** output is captured from the **physical device monitor**. The
  eight indicators are true per-channel RMS measurements of the 6/8 physical
  channels. A 5.1 device has no separate side pair, so **SL/SR are marked
  unmapped** and the caption says the side pair is folded into the rear. The
  rear indicators show the real RL/RR channels. Caption: *measured*.
* **Binaural** and **transaural** output are captured from the stereo device
  monitor. The eight virtual feeds have already been collapsed to two channels,
  so their indicators are a bounded **estimate** derived from mid/side energy,
  correlation and an LFE band measurement. Caption: *estimated from stereo
  output*. The card never calls these measured channel meters.
* LFE is always drawn as non-directional and is excluded from the dominant
  direction vector.
* The worker opens one read-only `parec` capture on the selected output's
  `*.monitor` source. It never links, moves or adds nodes in the audio graph.
  It restarts on target/channel changes and goes idle when capture is
  unavailable instead of inventing activity.

## Requirements

| Item | Why |
|---|---|
| PipeWire 1.6.x with `filter-chain`, `sofa`, `convolver`, `delay`, `biquad`, `mixer`, `linear` | native real-time DSP |
| `libmysofa1` | SOFA reader and the MIT KEMAR dataset |
| `swh-plugins` | `fastLookaheadLimiter`; without it the graph uses fixed 0.55× headroom |
| A stereo output | binaural, transaural and stereo bass-only output |
| A real 6/8-channel sink | discrete 5.1/7.1 output, or bass-only on the physical LFE; otherwise the stage falls back to a stereo mode |
| A physical sink with all 12 named ports (`FL FR FC LFE RL RR SL SR TFL TFR TRL TRR`) and `pw-play` | direct playback of the optional **Black Meridian** 7.1.4 print; no stereo/remix fallback |
| A live physical 2-channel sink and `libmysofa1` | cached, explicitly labelled **derived HRTF headphone monitor** of Black Meridian (2-channel / 48 kHz / 24-bit, 120 Hz LR4 mono bass); not 7.1.4 loudspeaker output and never written into `soundtrack/` |
| EasyEffects 8.x (optional) | serial bridge only; its virtual sink is stereo, so it cannot carry discrete 5.1/7.1 |

Install on Ubuntu/Mint/Debian:

```bash
sudo apt-get install libmysofa1 swh-plugins
```

The main Linux installer (`scripts/install-linux.sh`) includes both packages.
Nothing is downloaded at runtime.

### Custom HRTF

The search order is:

1. `SONICFX_SOFA` (a `.sofa` file or a directory containing one),
2. the first `*.sofa` in `~/.local/share/sonicfx/hrtf/`,
3. `/usr/share/libmysofa/MIT_KEMAR_normal_pinna.sofa`,
4. `/usr/share/libmysofa/default.sofa`.

A missing SOFA file does **not** silently fall back to a fake HRTF: binaural
mode falls back to the stereo transaural renderer and the card states why.
Discrete mode never needs a SOFA file.

## Audio test

The test is generated locally, cached in the SonicFX state directory, peaks at
−12 dBFS and is played by `pw-play` (or `paplay`), never inside the audio
thread:

* **Discrete mode** plays a physical channel-map probe **directly** on the
  selected device: one tone per channel in `FL FR FC LFE RL RR SL SR` order
  (`FL FR FC LFE RL RR` for 5.1), followed by a quiet chord. This verifies the
  real device map; the virtual upmixer is bypassed on purpose.
* **Binaural, transaural or disabled spatial stage** plays a stereo direction
  probe through the SonicFX virtual sink so the active graph processes it:
  left, right, centre, a smooth out-of-phase side glide, then a bass sweep.
  The direction probe uses a new cache key so old noise bursts are not replayed.
* **Bass only** starts immediately with two centred sweeps, 32–95 Hz and
  95–32 Hz, through the selected crossover. The source stays stereo entering the
  graph even on a 6/8-channel device, where the extract is written to the
  physical LFE. This is a signal-path check, not proof that the connected
  speakers reproduce deep bass.

The engine must be running. The card shows what is being played and on which
device.

## Black Meridian: authored 7.1.4 score

The **Play Black Meridian · 7.1.4** button is separate from the upmix stage and
from the probe. It plays the original 128 s cue described in
[`soundtrack/README.md`](../soundtrack/README.md), whose deliverables are an
18-track ADM BWF master and a discrete 12-channel 7.1.4 PCM print.

The player has two explicit paths:

* **Genuine 7.1.4 direct.** The selected physical sink must have
  `object.serial > 0`, a non-error state, and exactly the 12 PipeWire input
  ports `FL FR FC LFE RL RR SL SR TFL TFR TRL TRR` (one of each). A
  12-channel device with any other or missing port label is rejected. It runs
  `pw-play --target <serial> --channels 12 --channel-map
  FL,FR,FC,LFE,RL,RR,SL,SR,TFL,TFR,TRL,TRR` with
  `stream.dont-remix = true`, `channelmix.disable = true`,
  `node.dont-fallback = true` and `node.dont-reconnect = true`. If the sink's
  serial or 12-port layout changes, or the device disappears, playback stops
  and the card reports it. It never downmixes to stereo or reroutes through
  SonicFX/EasyEffects.
* **Derived 2-channel HRTF headphone monitor.** On a live physical 2-channel
  output (AirPods, Bluetooth/wired headphones or built-in speakers), the
  controller derives a local 2-channel HRTF monitor from the 7.1.4 print using
  the installed MIT KEMAR SOFA HRIRs via `libmysofa` and a 4th-order
  Linkwitz-Riley 120 Hz crossover that sends the mono bass bus (including LFE)
  to both ears. The render reads the 12 channels in blocks off the UI thread
  and writes the result atomically to
  `$XDG_STATE_HOME/sonicfx/monitor/` (default
  `~/.local/state/sonicfx/monitor/`), never into `soundtrack/`. The button
  changes to **Preparing headphone monitor…**; repeated clicks keep waiting,
  while changing output or starting the audio test cancels preparation. Once
  ready it plays through `pw-play --target <serial> --channels 2 --channel-map
  FL,FR` with the same strict no-remix/no-fallback properties. It is labelled
  **HRTF monitor** / **derived 2-channel HRTF monitor, not 7.1.4 loudspeaker
  output** in the button, card, tooltip and message; the cached file measured
  about **−18.6 LUFS integrated** and **−3.0 dBFS true peak**. It is a
  headphone preview, not 7.1.4 loudspeaker playback, not an Atmos decode and
  not a replacement master. Playback requires a verified FL/FR pair and stops
  if the output disappears, changes serial, loses its ports or enters Bluetooth
  call mode. At launch the player trims its own stream for detected software
  amplification above unity. It does not adjust the device volume or balance.
* While either path is playing, the ordinary level meter and Wave Studio
  capture targets and the Virtual Cinema speaker-map painting are paused
  because their 2/6/8-channel assumptions do not describe the file. The button
  changes to **Stop Black Meridian**.
* The play button is independent of engine state. Starting the score does not
  start, restart or rewire the equaliser or virtual stage. On a 6/8-channel
  5.1/7.1 receiver or a malformed 12-channel device, clicking it reports the
  channel count or missing 7.1.4 port labels in the card and error banner and
  does not play anything or downmix.

This path verifies and plays the **rendered** 7.1.4 PCM file. SonicFX has no
ADM/Atmos object decoder and does not play the `.wav` ADM master. The offline
ADM master is an authored deliverable for object-aware tools; MediaInfo
identifies it as Dolby Atmos Master profile v1 with no conformance messages,
but it has not been certified by Dolby or tested in a licensed Dolby Atmos
Renderer. EBU ADM Renderer and a 12-channel null sink were used for reference
rendering and routing verification.

## What it does not do

* No Dolby Atmos/object metadata decoding; no height or rear objects are
  recovered from a stereo mix.
* No discrete 5.1/7.1 **input** handling: PipeWire/source content reaches
  SonicFX as stereo. Discrete mode is an upmix, not a surround passthrough.
* No decoded LFE or object-audio LFE: bass-only is a mono low-pass extract of
  the stereo programme. It cannot recover an LFE track that was already folded
  into the stereo downmix.
* No Atmos/ADM decoding or object rendering in the app. The bundled ADM score
  is a separate authored deliverable; the app plays its pre-rendered
  12-channel print directly to matching 12-port hardware, or plays the
  explicitly labelled local 2-channel HRTF monitor on a 2-channel output. It
  never performs a concealed stereo downmix or claims that monitor is 7.1.4
  loudspeaker playback.
* No LFE channel on stereo hardware, and no subwoofer creation. Stereo
  bass-only is identical dual mono and is labelled **not LFE**; it cannot make
  a laptop speaker reproduce 30 Hz.
* No bass from nothing: the extract only keeps low frequencies that are
  present. A thin source stays thin apart from the optional shelf and gain.
* No dialogue, vocals or main channels in bass-only output. On a 6/8-channel
  device every non-LFE physical channel is muted by design.
* No time alignment with an unknown subwoofer: Phase rotates the bass-only
  signal at the crossover. It is not a measured delay/alignment to another
  speaker.
* No physical height channels: the 7.1.4 bed is a virtual headphone layout.
* No personalised HRTF, head tracking, or measured room correction.
* No claim that a virtual bed equals physical speakers.
* No cloud, account, telemetry or runtime download.

See [`feature-limitations.md`](feature-limitations.md) for the full statement.

## Live verification (development machine)

These are engineering checks, not a listening panel. Measurements used PipeWire
1.6.2 at 48 kHz on the development machine.

### Discrete routing (null sinks)

A real 6/8-channel sink was not exposed by the hardware available for this
test, so discrete routing was verified with 8-channel and 6-channel null sinks
whose channel maps exactly match the PipeWire order. They are test devices, not
loudspeakers; physical claims remain limited to what was measured.

* 8-channel sink: all eight playback ports were linked in order
  `FL FR FC LFE RL RR SL SR`; all eight monitor channels carried signal; the
  centre segment was strongest on FC; the bass sweep was strongest on LFE; the
  left/right segments stayed lateralised; no channel clipped (peak 0.206).
* 6-channel sink: six links in order `FL FR FC LFE RL RR`; the side energy was
  folded into RL/RR; the visualiser marked SL/SR unmapped and measured RL/RR;
  no channel clipped.
* A direct physical channel probe confirmed the null-sink monitor order: each
  tone appeared in exactly its declared channel and no other.

### Cinema bass response (null sinks)

A −12 dBFS sine sequence was played through the supervised chain and captured
from the output monitor. The old single-pole 55/90 Hz split produced a −18 dB
notch at 55 Hz at maximum Bass; the new crossover is smooth:

| Mode | Bass | 25–80 Hz | 100 Hz | Peak |
|---|---:|---:|---:|---:|
| Binaural | 50 % | +4.8…+6.7 dB | +4.2 dB | 0.207 |
| Binaural | 100 % | +9.6…+11.8 dB | +10.0 dB | 0.382 |
| Speaker | 50 % | +4.3…+6.4 dB | +5.8 dB | 0.266 |
| Speaker | 100 % | +4.6…+9.9 dB | +8.4 dB | 0.447 |

A continuous near-0 dBFS 60 Hz + 95 Hz stress signal hit the limiter ceiling at
0.8913 (−1 dBFS) in binaural, speaker and discrete 7.1 modes. No mode clipped
(no sample ≥ 1.0). This is the same stereo path used for Bluetooth/TWS output;
the TWS transport itself does not change the DSP.

### Bass-only response and routing (null sinks)

A stereo null sink and an 8-channel null sink with the exact PipeWire 7.1
channel map were used as test devices. They are not loudspeakers, so these
numbers verify the DSP and port mapping, not acoustic output.

* **Stereo, 80 Hz crossover:** a probe with 50 Hz, 200 Hz, 1 kHz and 6 kHz
  components was captured from the monitor. 50 Hz measured **−22.5 dB**,
  200 Hz **−55.0 dB**, 1 kHz **−109.9 dB** and 6 kHz **−174.1 dB**. The L/R
  difference was **exactly 0.0** (signal RMS 5.49 × 10⁻²): both channels carry
  the identical mono extract.
* **8-channel mapping:** all eight physical ports appeared only when
  `node.autoconnect = false` and the ports were linked explicitly. Measured
  through a known-good stereo null sink, the LFE port carried the bass
  (50 Hz −22.7 dB, 200 Hz −55.0 dB) while the FL mute port measured
  **−240 dB**, i.e. digital silence at the float32 measurement floor. SR was
  also checked and was identical silence.
* **Controls:** at 120 Hz crossover, −6 dB gain and 90° phase, 200 Hz measured
  **−47.7 dB** and 1 kHz **−101.7 dB**, with L/R again identical. This confirms
  that the crossover, gain and phase controls are live, not cosmetic.

Operational note: with `autoconnect = true`, PipeWire linked the playback node
to the default sink and exposed only its first two ports, even though the node
declared eight channels. Production routing already uses `autoconnect = false`
plus explicit `pw-link`, so this does not affect the app; it matters for manual
tests and scripts. The 8-channel null-sink **monitor** itself returned
inconsistent channel mapping on this PipeWire build, which is why LFE and mute
ports were measured one at a time through the stereo monitor instead.

No physical subwoofer, LFE input or 6/8-channel receiver was available. The
stereo result proves the extract; the 8-channel result proves the port map.
Neither proves that built-in laptop speakers can reproduce the measured
sub-bass.

### Stereo renderers

Measured with a stereo test signal through the supervised child daemon, PipeWire
1.6.2, 48 kHz, MIT KEMAR SOFA. CPU is one core:

| Mode | CPU | Centred signal L/R correlation | Centred side/mid | Out-of-phase side/mid |
|---|---:|---:|---:|---:|
| Binaural, no room | ~19–25 % | 0.735 | 0.391 | 4.42 |
| Binaural, tuned room | ~10–25 % | 0.639 | 0.470 | 2.73 |
| Speaker, tuned room | ~6–8 % | 0.839 | 0.296 | 3.30 |

The room deliberately widens the centred image a little; the centre extraction
and common-mid room tail keep it from collapsing into a diffuse cloud.
Discrete mode adds the upmix and one limiter instance per physical channel; its
CPU cost was not benchmarked against real 6/8-channel hardware.

## Troubleshooting

| Symptom | Check |
|---|---|
| Discrete unavailable | the selected sink must really report 6 or 8 channels; check the device's PipeWire profile and the channel count shown in the device list |
| Binaural falls back | `libmysofa1` installed? `ls /usr/share/libmysofa/*.sofa`; or set `SONICFX_SOFA` |
| Limiter warning | install `swh-plugins`; fixed headroom is still safe but less consistent |
| No rear/height on speakers | expected — use headphones for deliberate binaural cues |
| Thin bass on a TWS/Bluetooth headset | raise **Bass** first; the 100 Hz punch band is designed for small drivers. Check that the headset's own app/EQ is not cutting bass, and that the selected output is the headset, not the laptop |
| Too wide/phasey | lower **Intensity** or **Width**, use a smaller room, or choose another output mode |
| Bass-only is silent or very quiet on laptop speakers | the DSP path may be correct while the speakers cannot reproduce 30–80 Hz. Raise **Bass** and **Sub gain**, or verify with headphones/a subwoofer; the audio test only proves the signal path |
| Bass-only has no dialogue or vocals | by design: everything above the crossover is removed. Switch to another output mode for normal listening |
| Bass-only on a 6/8-channel device has no sound outside LFE | by design: every non-LFE physical channel is muted so only the bass extract is heard |
| Bass-only device shows only FL/FR, no LFE | the selected sink must really report 6 or 8 channels; check `pactl list short sinks` and the device's Channel Map. SonicFX wires explicit ports only after `autoconnect = false` |
| Phase control does not align an external subwoofer | expected: Phase is a delay at the crossover frequency (a rotation), not a measured alignment delay to another speaker |
| Bass-only backup is missing | list `~/.local/state/sonicfx/backups/` and run `.venv/bin/python -m sonicfx.pipewire.backup --list`; a failed snapshot is reported in the app but does not block the mode |
| Restored settings do not stick | restore while SonicFX is stopped; on exit QSettings writes its in-memory state over the restored file |
| Clicking Play Black Meridian reports missing channels or ports | Direct 7.1.4 requires all 12 named input ports (`FL FR FC LFE RL RR SL SR TFL TFR TRL TRR`). The derived HRTF headphone monitor requires a physical 2-channel output with FL/FR ports. Other maps are refused. |
| Headphones suddenly sound thin or gritty | Check for **Bluetooth call mode**. With the headset mic idle, choose **Switch to music (A2DP)**. For a listening check without the score's storm effects, choose **Bass only** and **Audio test**. |
| Auto picks the wrong mode | select binaural, transaural or discrete manually, or use the **Headphones** preset, which pins binaural; metadata is best-effort |
| Visualiser shows estimated values | expected on stereo output; only discrete mode has per-channel measurements |
| Visualiser shows dashes for SL/SR | expected on a 5.1 device: there is no separate side pair |
