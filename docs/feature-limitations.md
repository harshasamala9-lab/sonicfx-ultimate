# Honest capability & limitation statement

SonicFX Ultimate is a free, local, open-source audio enhancement for Linux and
Windows. This page states exactly what it can and cannot do, so the UI/docs never
imply otherwise. (Requirement: no official-Dolby-equivalence claims, never fake
features.)

## Why there is no Dolby Atmos decoder

Dolby Atmos is not a format that can be added by storing more data or writing a
Python decoder. Object-audio playback needs a licensed Dolby decoder/renderer,
the original object metadata, and a suitable output layout; Linux/PipeWire does
not ship one, and a free local app cannot legally or technically substitute for
it. SonicFX therefore does **not** decode Atmos, does not claim Atmos
compatibility, and does not label any mode as Dolby.

Separately from the live DSP, the repository ships **Black Meridian**, an
original authored score and its offline reference render (see
[`soundtrack/README.md`](../soundtrack/README.md)). Its deliverables are an
18-track ADM BWF master and a 12-channel 7.1.4 PCM print. The app can play that
pre-rendered print directly on a physical output that exposes all 12 matching
PipeWire input ports, with remixing/fallback disabled. On a live physical
2-channel output it can instead prepare and play a clearly labelled local
**derived 2-channel HRTF headphone monitor** (cached in the app state
directory, never in `soundtrack/`); that headphone preview is not genuine 7.1.4
loudspeaker playback. Other multichannel or malformed outputs are refused with
the missing channels or ports. This is a file-playback path, not an Atmos
decoder, an object renderer or a feature of the EQ graph.

What SonicFX does provide on Linux is **Virtual Cinema 7.1**, a native PipeWire
stage with three real output strategies. On headphones it renders either the
original virtual 7.1.4-style ring (front, side, rear and four height feeds) or
a height-free virtual 7.1 bed (front, side, rear and LFE) through a measured
SOFA HRTF and a synthetic room response. On stereo speakers it uses transaural
width, decorrelated ambience, early reflections and a simplified
crosstalk-cancellation matrix. On a device that really exposes six or eight
channels it upmixes the stereo programme to discrete 5.1/7.1 and writes the
physical channels independently. It is an upmix/virtualisation effect, not an
object-audio decoder, and it cannot recover channels that were already folded
into a stereo mix.

## Backend split

| Platform | Native real-time engine | Controller role |
|---|---|---|
| Linux | PipeWire `filter-chain` biquad DSP | generates config, supervises the child daemon, routes explicitly |
| Windows 10/11 | Equalizer APO 1.4.x (native C++ APO) | generates `sonicfx.txt`, manages one safe `Include:` line, reads WASAPI loopback for the meter |

On Windows, Equalizer APO is a separate GPL-2.0 project. It is downloaded from
its official release by the installer; SonicFX does not bundle it and does not
put Python in the audio callback.

**Cinema Immersion** is the shared cinematic preset on both platforms. It is a
stereo tonal curve (bass shelf, dialogue presence, mud cut, high air). It is not
Dolby Cinema, Dolby Atmos, object audio, or a licensed Dolby implementation, and
it does not claim to recreate a Dolby cinema.

**Virtual Cinema 7.1** is the Linux-only native stage. It is honest about the
different output strategies:

| Mode | What it does | What it does not do |
|---|---|---|
| Headphones · binaural, 7.1.4 layout | 11 virtual speakers plus LFE convolved with a measured MIT KEMAR SOFA HRTF; band-limited centre extraction; bass management; decorrelated rear/height feeds; synthetic room | Personalised HRTF, head tracking, object rendering, physical height channels |
| Headphones · binaural, 7.1 layout | 7 virtual bed speakers plus LFE (no height) through the same SOFA HRTF, centre extraction, bass management and synthetic room | Height cues, personalised HRTF, object rendering, physical surround channels |
| Stereo speakers · transaural | A two-channel mid/side ambience and transaural renderer with lateral early reflections, synthetic room and a delayed band-limited negative crossfeed | An eight-virtual-feed bed, true rear/height speakers, a wide sweet spot, or object audio |
| Multichannel · discrete | Stereo-to-5.1/7.1 upmix written to a device that really reports 6 or 8 physical channels, with one independent limiter per channel | Decoding a discrete surround source, physical height channels, or eight channels on a stereo device |
| Bass only · mono sub/LFE | A summed mono bass extract: 20 Hz high-pass, adjustable 40–160 Hz 4th-order Linkwitz-Riley low-pass, 40 Hz shelf, output gain, phase rotation and limiter. Stereo receives the identical extract on FL/FR; a genuine 6/8-channel device receives it only on the physical LFE and every other channel is muted | Decoding an LFE/object track, creating a subwoofer channel on stereo, recovering bass that is not in the mix, dialogue/main channels, or time alignment with an unknown subwoofer |
| EasyEffects bridge (optional, Linux) | Serial path `apps → SonicFX → easyeffects_sink → EasyEffects Bass Enhancer + Bass Loudness → device` for stereo cinema/bass paths. Snapshots EasyEffects' config, removes `sonicfx_out` from its blocklist, enables both plugins with conservative values, pins EasyEffects' output to the selected physical device, and keeps a genuine 6/8-channel bass-only LFE path direct when the stereo bridge cannot carry it | Installing or configuring EasyEffects, controlling its other plugins, a discrete 5.1/7.1 path through the stereo sink, or acoustic validation of the plugin settings |
| Auto | Picks discrete for 6/8-channel sinks, binaural for headphone metadata, speaker mode for speakers/HDMI, and binaural for unknown stereo outputs | A guarantee when PipeWire metadata is wrong; manual override is always available; bass-only is never an Auto result |
| Cinema Theatre (scene) | One-click bundle: `cinema_theatre` EQ preset, theatre hall room (long predelay/decay), 7.1.4 bed, Auto mode, 90/85/70 intensity/width/bass, plus stronger/later surround feeds in every renderer | A measured theatre, object audio, physical height channels, or a new renderer — output mode still resolves per device, and bass-only ignores the room |

The 7.1.4 and 7.1 labels describe **virtual headphone layouts**, not twelve or
eight physical outputs and not an Atmos bed. The room response is synthetic, not
a measured venue. The 7.1 layout removes the height feeds; it does not add
physical height channels.

The discrete path is a separate graph: the capture side of the SonicFX virtual
sink stays stereo, and the graph upmixes it to the selected device's real
channels in PipeWire order (`FL FR FC LFE RL RR SL SR` for 7.1 and
`FL FR FC LFE RL RR` for 5.1). A 5.1 device has no separate side pair, so side
energy is folded into the rear pair. The visualiser marks SL/SR unmapped on
5.1 instead of inventing a side measurement.

## Legitimate claims (verified against live PipeWire 1.6.2 DSP)

* System-wide real-time EQ (parametric/graphic) via PipeWire's in-process
  filter-chain biquad operators.
* Stereo widening and mid-side processing (SWH `matrixSpatialiser`, solver-based
  widening in filter-chain graphs) with configurable width; mono-compatibility
  is provided by a mixed/mono-safety switch applied before/after the wide stage.
* Digital reverb / room-ambience modelling on live audio (Calf Reverb LV2 or
  convolver with program-generated IRs) — this is an *effect on stereo content*,
  not a measurement-based room replication.
* Look-ahead limiting and compression for loudness/speaker safety.
* Native SOFA HRTF binaural virtualisation with the freely licensed MIT KEMAR
  dataset (`libmysofa1`), selectable 11-feed 7.1.4-style or 8-feed height-free
  7.1 virtual beds, band-limited centre extraction, bass management and
  all-pass decorrelation.
* Convolver-based room/ambience processing using our own deterministic synthetic
  stereo IRs (explicit direct path, asymmetric early reflections, common-mid
  tail with controlled side spread).
* Speaker transaural virtualisation: two-channel mid/side ambience, lateral
  early reflections, synthetic room and a simplified crosstalk-cancellation
  matrix.
* Discrete 5.1/7.1 output on a device that really exposes six or eight
  channels: stereo-to-surround upmix, explicit physical channel wiring in
  PipeWire order, a 5.1 side-into-rear fold, and one independent look-ahead
  limiter per physical channel.
* Bass-only mono extraction: a 0.5/0.5 stereo sum, 20 Hz high-pass, cascaded
  4th-order Linkwitz-Riley low-pass at an adjustable 40–160 Hz crossover,
  a 40 Hz shelf up to +12 dB, output gain, phase rotation and limiter. On
  stereo the identical extract is written to FL/FR and explicitly labelled
  **not LFE**; on a genuine 6/8-channel sink it is written only to the physical
  LFE port with all other physical channels muted.
* Optional EasyEffects serial bridge on Linux: snapshots EasyEffects' config,
  removes `sonicfx_out` from its blocklist, enables Bass Enhancer + Bass
  Loudness with conservative values, and links `sonicfx_out` into
  `easyeffects_sink`. It is a bridge to a separately installed GPL-3.0 effect
  host, not a bundled effect; its sink is stereo.
* Device-independent **Cinema bass**: a broad 100 Hz punch band (up to +9 dB),
  a 40 Hz deep shelf (up to +8 dB) and managed LFE gain, applied to wired
  headphones, Bluetooth/TWS earbuds, laptop speakers and multichannel devices
  through the same selected output. Speaker/discrete bass uses an 80 Hz
  Linkwitz-Riley crossover; binaural uses a 120 Hz mono bass bus so the HRTF
  front feeds cannot cancel the punch band.
* Binaural headphone rendering: the Headphones preset pins the same native
  SOFA HRTF stage as Virtual Cinema on every Linux stereo output, regardless of
  device metadata. It is a measured dummy-head HRTF, not a personalised one.
* Loudness metering (K-weighted, EBU-style) with optional slow loudness matching.

## Explicit limits (stated in-app on the relevant screens)

1. **No Dolby Atmos compatibility or equivalence.** Spatial virtualisation is a
   stereo/binaural post-processing effect; it does **not** reconstruct intended
   positional sound objects or mix-down dedicated surround programmes. No
   "object audio"/object-metadata rendering exists in this free pipeline.
2. **Virtual surround ≠ source restoration.** 5.1/7.1 source downmix to
   stereo happens *before* SonicFX and is irrecoverable. Binaural/transaural
   modes restore the *cue pattern* (inter-aural level/time differences) as an
   estimate. Discrete mode writes real physical channels, but its content is
   an upmix of the stereo programme, not the original surround channels. No
   mode decodes object audio.
3. **HRTF note.** Binaural mode uses the **measured MIT KEMAR** SOFA dataset
   shipped by `libmysofa1` (or a user-supplied `.sofa` file / `SONICFX_SOFA`).
   It is a measured dummy-head HRTF, not a personalised measurement of the
   listener's ears. Fit varies by person; manual speaker mode is provided when
   binaural cues do not work for a listener. If no SOFA file is installed,
   binaural mode falls back to the stereo transaural renderer and the card
   states why; no fake HRTF is substituted.
4. **Loudness ≠ quality.** The Dynamics screen explains target-vs-reference
   loudness (e.g., "Internet standard ≈ −14 LUFS for streaming") and that
   "louder" isn't "better". The limiter default prevents pumping.
5. **Bluetooth output.** When routed to a Bluetooth sink, the ultimate codec
   latency and fidelity are bounded by the codec, not by SonicFX; reported
   latency excludes codec internals.
6. **RNNoise microphone cleanup** requires an optional third-party LADSPA build
   (no Ubuntu package on this release). Absence is shown as "Not installed",
   never silently dropped.
7. **Multi-channel handling.** Discrete output is offered only for sinks that
   report 6 or 8 real channels, wired explicitly in PipeWire order with every
   requested channel verified. A 5.1 device receives a side-into-rear fold
   because it has no separate side pair; the visualiser marks those indicators
   unmapped. Stereo sinks never receive a fake eight-channel claim. LFE routing
   is explicit, and every physical channel has its own limiter.
8. **"Spatial effect strength" extremes** are supported by the design, but the
   screen states explicit safe-defaults guidance to avoid mono-collapse.
9. **DSP edits restart the chain.** PipeWire filter-chain graph controls are not
   externally writable, so parameter changes are applied by atomic config
   regeneration and a supervised restart (measured 145 ms; 255 ms including
   re-wiring). Edits are debounced 300 ms; a brief gap can be audible while
   fine-tuning. No live control is simulated.
10. **Default routing is per desktop session and opt-in.** The GUI switch is on
    for this profile, but the previous default is always recorded first and
    restored on Stop, exit, failure or the next launch after a crash. If that
    device has disappeared, the selected output device is used. Force-killing
    the GUI leaves the already-running chain (and default) in place until
    recovery; the app never overwrites system PipeWire configuration.
11. **Speaker mode has a sweet spot.** The negative crossfeed is a simplified
    transaural inverse, not a measured room/head cancellation filter. It widens
    the image near the centre line and can reduce bass in mono; it cannot put
    sound reliably behind or above a listener. Headphones are the only mode
    with deliberate rear/height HRTF cues.
12. **The room is synthetic.** The stereo room IR is generated deterministically
    from a seeded model (direct path, asymmetric early taps, damped tail). It is
    not a measured cinema or a convolution of the listener's actual room, and
    loudspeaker mode deliberately uses a drier tail to avoid double reverb.
13. **Limiter fallback.** `fastLookaheadLimiter` is provided by `swh-plugins`.
    When it is absent, every graph channel uses fixed headroom (0.55×) instead
    of silently clipping; the UI says so. The fallback is safe but cannot adapt
    to level. Discrete mode uses one limiter instance per physical channel, so
    centre/LFE and rear/side pairs do not share a gain envelope.
14. **CPU and latency.** Binaural mode runs up to 11 SOFA spatialisers, a
    stereo convolver and two limiter channels in the PipeWire audio thread.
    Measured on the development machine at about 10–25 % of one core (speaker
    mode about 6–8 %), but slower CPUs and Bluetooth codecs add their own
    load/latency. Discrete mode adds the upmix and one limiter instance per
    physical channel (8 on 7.1, 6 on 5.1); it was verified for routing and
    level safety, not benchmarked on real multichannel hardware. DSP edits
    restart the chain; there is no live control of the native graph.
15. **Discrete output verification is limited to null sinks on this machine.**
    No real 6/8-channel device was exposed by the available hardware. The
    graph, channel order, per-channel limiting, 5.1 side fold and monitor
    analysis were verified with 8-channel and 6-channel null sinks. Physical
    receiver/HDMI claims still need validation on real hardware.
16. **Bass-only is an extract, not decoded LFE.** It sums the stereo programme
    to mono, high-passes at 20 Hz and low-passes with a 4th-order
    Linkwitz-Riley filter at 40–160 Hz, then optionally shelves, gains,
    rotates and limits the result. It cannot recover an LFE track or object
    bass that was already folded into the stereo downmix, and it does not
    create bass that is absent. On stereo hardware both channels are identical
    and this is **not** an LFE channel; on a genuine 6/8-channel sink the
    extract is written only to the physical LFE while all other physical
    channels are muted, so bass-only is a monitoring mode rather than normal
    playback. Phase is a delay at the crossover (rotation), not measured time
    alignment with an unknown subwoofer. Built-in speakers may not reproduce
    the retained sub-bass even when the DSP path is correct. Routing and
    response were verified on stereo and 8-channel null sinks; no physical
    subwoofer, LFE input or 6/8-channel receiver was available for acoustic
    validation.
17. **The EasyEffects bridge is optional, Linux-only and normally stereo-only.**
    It requires a separately installed and running EasyEffects with an
    `easyeffects_sink`. It snapshots and edits EasyEffects' blocklist, plugin
    list, Bass Enhancer and Bass Loudness settings, and pins its output device
    to the physical device selected in SonicFX. It does not install
    EasyEffects, control its other plugins, or allow selecting EasyEffects'
    virtual sink as an output. Because the EasyEffects sink is stereo, discrete
    5.1/7.1 falls back to a stereo mode. Bass-only on a genuine 6/8-channel
    device is handled separately: SonicFX bypasses the stereo bridge and
    writes the managed mono extract to the real physical LFE channel. Stereo
    devices receive an LFE-derived dual-mono fold-down through EasyEffects;
    they cannot gain a physical LFE channel or subwoofer output. Enabling
    restarts EasyEffects if it was running, which briefly interrupts its
    output. Configuration, restart and PipeWire routing were verified on
    EasyEffects 8.1.2; the acoustic effect of the two plugins was not measured.
18. **Black Meridian is an authored offline score, not a Dolby-certified
    deliverable or an in-app Atmos renderer.** `soundtrack/Black-Meridian-ADM.wav`
    is an 18-track ADM BWF (7.1.2 DirectSpeakers bed plus eight object tracks)
    and `soundtrack/Black-Meridian-7.1.4.wav` is its reference 12-channel
    7.1.4 PCM render. The ADM was checked with MediaInfo's file-conformance
    reader (profile recognised, no conformance messages) and with the EBU ADM
    Renderer 2.1.0 (`4+7+0`, strict, fail-on-overload); neither is a licensed
    Dolby Atmos Renderer, and no Dolby certification or compatibility test has
    been performed. No physical 12-channel 7.1.4 device or licensed Dolby
    decoder was available: routing and channel identity were verified against
    a 12-channel PipeWire null sink and a concurrent 12-channel capture, and
    the audio was analysed offline. The Cinema card's playback button sends the
    rendered 7.1.4 WAV directly with `pw-play` to a verified 12-port sink with
    remixing and fallback disabled; it bypasses the EQ, Virtual Cinema and
    EasyEffects. On a live physical 2-channel output the button instead
    prepares (once, cached in `$XDG_STATE_HOME/sonicfx/monitor/`) and
    plays a clearly labelled **derived 2-channel HRTF headphone monitor**:
    eleven MIT KEMAR SOFA HRIRs plus an LR4 120 Hz mono bass bus, calibrated
    against the print (~−18.6 LUFS integrated, ~−3.0 dBFS true peak), with
    strict no-remix/no-fallback playback. It requires verified FL/FR ports and
    refuses Bluetooth hands-free call mode. That monitor is a headphone preview,
    not 7.1.4 loudspeaker output and not a replacement master. On 5.1/7.1,
    malformed 12-channel or virtual outputs the button still responds and
    reports the missing channels or 7.1.4 port labels instead of playing or
    downmixing. No stereo or binaural master is shipped in `soundtrack/`, and
    the app does not decode the ADM master or render its objects. The score
    uses open-licensed sampled instruments
    (VSCO 2 CE CC0; Sonatina Symphonic Orchestra chorus CC Sampling Plus 1.0)
    plus original synthesis; credits and reproducibility steps are in
    `soundtrack/README.md`. Dynamic, LFE and channel-separation measurements
    describe this specific cue; they are not a guarantee of subjective
    sound-system performance on unverified hardware.

## Wave Studio (visualisation) limits

1. **Decorative, not metrology.** The six Wave Studio modes are audio-reactive
   artwork driven by FFT magnitude bins, RMS band energy and a transient
   indicator. They are *not* measurement instruments: no SPL/ISO compliance, no
   calibrated spectrum, no LUFS display, no RTA certification. The live stereo
   Peak meter remains the only level readout.
2. **Light Wave is wavelength-*inspired*.** Colours interpolate across the
   visible-spectrum hue range for aesthetics. Light Wave performs no optical
   measurement whatsoever; hue and frequency are only visually paired.
3. **"3D Cinema Space" is a perspective drawing.** Depth-layered waveform lines
   are rendered with a 2-D painter; they are not spatial audio positions,
   measured HRTF geometry, or room acoustics measurements.
4. **Additional passive captures.** On Linux the Peak meter, Wave Studio and
   the Virtual Cinema visualiser each open a *separate* read-only `parec`
   stream on the selected output's `*.monitor` source. With all three active
   that is three monitor taps; the Virtual Cinema worker only runs while the
   engine is running and virtual surround is enabled. Each tap costs a small
   amount of extra CPU/IO. They are plain `--raw` float32 reads; the realtime
   audio thread is never blocked by Python analysis, which runs in `QThread`s
   on bounded snapshots. Spectrogram history is capped (160 columns) and every
   emitted array is fixed-size. These paths need `pipewire-pulse` (installed by
   the Linux installer); without it the meter, Wave Studio and Virtual Cinema
   visualiser stay idle rather than falling back to the microphone.
5. **Audio reactivity is Linux-only for now.** On Windows the same window
   shows the Wave Studio card, but the analysis worker has no capture target
   there (monitor taps are PulseAudio-compatible `*.monitor` sources exposed by
   `pipewire-pulse`, which does not exist on Windows); the card renders its
   slow idle-motion only. Wiring the analyser to the existing WASAPI loopback
   meter would be the follow-up work. Every control still functions; the mode
   captions never imply live data that is not being read.
6. **Silence is animated gently.** When playback is silent the visualiser keeps
   a slow idle motion by design so the studio does not look frozen; it is not
   pretending to audio in that state.
7. **Frame-rate target, not guarantee.** 60/30/15 FPS and reduced-motion are
   user settings. Smooth 60 FPS depends on the GPU/compositor; reduced
   resource usage (FPS Off, reduced motion) is the supported low-spec path.

## Windows-specific limits (Equalizer APO backend)

1. **No default-sink switching.** Windows audio is processed by Equalizer APO on
   the endpoints enabled in its Device Selector. SonicFX has no routing toggle
   there and never changes the Windows default output. This is intentional.
2. **Device Selector is manual.** Equalizer APO does not expose a stable
   command-line endpoint selector. After installing/rebooting, open
   **Open Equalizer APO** and tick the desired headphones/speakers/Bluetooth
   endpoint once.
3. **Reboot is normally required.** APO drivers are loaded by the Windows audio
   service. A config can exist before the reboot but remain silent.
4. **Equalizer APO config writes need ACLs.** The installer grants the current
   user Modify on the APO `config` folder. If the app is installed another way,
   Apply may require an elevated run.
5. **WASAPI loopback meter is best-effort.** The meter reads a loopback monitor
   stream via the optional `soundcard` package. Some exclusive-mode, unusual USB
   or Bluetooth drivers may not expose it. When unavailable the UI shows no
   invented level; DSP processing is independent of the meter.
6. **Windows physical validation is not in CI.** Config rendering, include
   add/remove safety, backups and the controller surface have automated tests.
   Actual Equalizer APO processing and loopback metering still need a Windows
   10/11 machine with real audio hardware. See `docs/windows.md` for the
   validation checklist; do not present the Windows build as "perfect" until
   that checklist is completed.
7. **Windows backend is EQ-focused.** Per-app routing, PipeWire virtual sinks,
   SOFA HRTF spatialisers, room convolvers, discrete multichannel routing and
   Linux LADSPA/LV2 modules are not available on Windows. The shared presets and
   fine-tune EQ are available; **Virtual Cinema 7.1 and the Headphones HRTF
   stage are Linux-only**, and on Windows both presets apply their tonal curves
   only (the `spatial` flag is ignored by the APO renderer). Advanced spatial
   features remain Linux-only until implemented against APO/VST or a native
   Windows DSP.
