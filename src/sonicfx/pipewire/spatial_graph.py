"""Native PipeWire graph rendering for Cinema Spatial (control plane only).

The rendered graph is executed by the supervised child ``pipewire`` daemon.
Python never runs inside the audio callback.  Three topologies are supported:

* **binaural** — a virtual 7.1.4-style or height-free 7.1 loudspeaker bed
  rendered with the SOFA HRTF spatialiser, a stereo room convolver and a
  look-ahead limiter.  This is the mode for headphones.
* **speaker** — a transaural/ambience virtualiser for two loudspeakers:
  mid/side ambience extraction, early-reflection/room convolution, a simplified
  crosstalk-cancellation matrix and the same limiter.
* **discrete** — a stereo-to-5.1/7.1 upmix written to a real 6/8-channel
  device, with one independent limiter per physical channel.  The capture side
  stays stereo; no room convolver is used.
* **bass-only** — stereo is summed to one mono bus, low-passed with an
  adjustable 4th-order Linkwitz-Riley crossover, and written to both stereo
  channels or to the real LFE channel of a 6/8-channel device.  All other
  physical channels are muted.

Audio is stereo in and stereo out for binaural/speaker/bass-only-on-stereo, and
stereo in with 6/8 channels out for discrete and bass-only-on-multichannel.
Virtual channels exist only inside the native graph.  No object metadata is
decoded; see docs/feature-limitations.md.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from sonicfx.dsp.filters import BiquadBand
from sonicfx.pipewire.chain import (
    ChainSpecError,
    _chain_context,
    _clean_description,
    _escape,
    _fmt,
)
from sonicfx.pipewire.spatial import RoomSize, SpatialLayout, SpatialMode, SpatialSpec

if TYPE_CHECKING:
    from sonicfx.pipewire.chain import ChainSpec

#: Shared bass-management tuning for every output mode.  A Linkwitz-Riley
#: 4th-order split at 80 Hz keeps the main/sub sum flat instead of producing
#: the deep 55 Hz cancellation a one-pole-per-side crossover creates.  The
#: punch band is what small drivers (laptop speakers, TWS earbuds) can actually
#: reproduce; the deep shelf is the cinema rumble for real subwoofers.
_BASS_CROSSOVER_HZ = 80.0
#: Binaural bass is a mono bus sent equally to both ears.  The HRTF
#: spatialisers roll off heavily below 120 Hz, and summing their low end with
#: a separately filtered LFE comb-filters the punch band.  A 120 Hz LR4 split
#: keeps the whole bass range on one direct path; above it the HRTFs localise
#: the front image normally.
_BINAURAL_CROSSOVER_HZ = 120.0
_BINAURAL_TRIM = 0.5
_SPEAKER_TRIM = 0.60
_SPEAKER_MAKEUP = 1.18
_BASS_PUNCH_HZ = 100.0
_BASS_DEEP_HZ = 40.0
_BASS_PUNCH_DB = 9.0
_BASS_DEEP_DB = 8.0
_BASS_LFE_GAIN = 0.90
_BASS_LFE_GAIN_RANGE = 0.45

#: Dedicated bass-only tuning.  A 20 Hz high-pass removes DC/rumble without
#: touching the useful sub range.  The boost is a low shelf rather than the
#: shared 100 Hz punch: in a bass-only path there is no main-channel overlap to
#: mask, and 40 Hz is the deep-cinema region a real subwoofer is bought for.
_BASS_ONLY_HIGHPASS_HZ = 20.0
_BASS_ONLY_BOOST_HZ = 40.0
_BASS_ONLY_BOOST_DB = 12.0

#: Cinema Theatre hall character.  A hall puts the listener metres from the
#: screen, so the side/rear feeds arrive later and quieter-per-feed but more
#: enveloping overall.  The centre extraction is deliberately *not* scaled:
#: dialogue stays anchored to the screen while the hall wraps around it.
#: These multipliers/delays apply in every renderer (binaural, speaker and
#: discrete); bass-only has no surround feeds to tune.
_THEATRE_SIDE_GAIN = 1.30
_THEATRE_REAR_GAIN = 1.45
_THEATRE_HEIGHT_GAIN = 1.35
_THEATRE_SIDE_RADIUS = 2.1


def _is_theatre(spatial: SpatialSpec) -> bool:
    return spatial.room is RoomSize.THEATRE

#: Per-speaker azimuths/elevations (degrees).  PipeWire's SOFA convention:
#: 0° front, 90° left, 180° behind, 270° right; elevation −90…90°.
#:
#: The 7.1 bed is the height-free subset used by ``SpatialLayout.SURROUND_71``;
#: the 7.1.4 ring adds four height feeds for the original Cinema Spatial
#: behaviour.  Neither is a physical output layout in this renderer.
_BINAURAL_SPEAKERS_71: tuple[tuple[str, float, float], ...] = (
    ("FL", 30.0, 0.0),
    ("FR", 330.0, 0.0),
    ("FC", 0.0, 0.0),
    ("SL", 90.0, 0.0),
    ("SR", 270.0, 0.0),
    ("BL", 150.0, 0.0),
    ("BR", 210.0, 0.0),
)

_BINAURAL_SPEAKERS_714: tuple[tuple[str, float, float], ...] = (
    *_BINAURAL_SPEAKERS_71,
    ("TFL", 30.0, 45.0),
    ("TFR", 330.0, 45.0),
    ("TBL", 150.0, 45.0),
    ("TBR", 210.0, 45.0),
)


class _Graph:
    """Small SPA-JSON graph writer; all names are generated, never user text."""

    def __init__(self) -> None:
        self.nodes: list[str] = []
        self.links: list[str] = []

    # -- primitives --------------------------------------------------------
    @staticmethod
    def _value(value: object) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str):
            return f'"{_escape(value)}"'
        if isinstance(value, (int, float)):
            return _fmt(float(value))
        raise ChainSpecError(f"unsupported graph value: {value!r}")

    @classmethod
    def _config_key(cls, key: str) -> str:
        if all(ch.isalnum() or ch in "_." for ch in key):
            return key
        return f'"{_escape(key)}"'

    def add(
        self,
        name: str,
        label: str,
        *,
        kind: str = "builtin",
        plugin: str | None = None,
        config: dict[str, object] | None = None,
        control: dict[str, object] | None = None,
    ) -> None:
        head = f"            {{ type = {kind} name = {name}"
        if plugin is not None:
            head += f" plugin = {plugin}"
        head += f" label = {label}"
        lines = [head]
        if config:
            body = " ".join(
                f"{self._config_key(key)} = {self._value(value)}"
                for key, value in config.items()
            )
            lines.append(f"              config = {{ {body} }}")
        if control:
            body = " ".join(
                f'"{_escape(key)}" = {self._value(value)}'
                for key, value in control.items()
            )
            lines.append(f"              control = {{ {body} }}")
        lines[-1] += " }"
        self.nodes.append("\n".join(lines))

    def link(self, output: str, input_: str) -> None:
        self.links.append(
            f'            {{ output = "{output}" input = "{input_}" }}'
        )

    # -- helpers -----------------------------------------------------------
    def mixer(self, name: str, sources: list[tuple[str, float]]) -> str:
        if not sources:
            raise ChainSpecError(f"mixer {name} needs at least one input")
        if len(sources) > 8:
            raise ChainSpecError(f"mixer {name} has more than 8 inputs")
        self.add(
            name,
            "mixer",
            control={f"Gain {index + 1}": gain for index, (_src, gain) in enumerate(sources)},
        )
        for index, (source, _gain) in enumerate(sources):
            self.link(source, f"{name}:In {index + 1}")
        return f"{name}:Out"

    def linear(self, name: str, multiplier: float) -> str:
        self.add(name, "linear", control={"Mult": multiplier, "Add": 0.0})
        return f"{name}:Out"

    def spatial(
        self,
        name: str,
        azimuth: float,
        elevation: float,
        sofa_path: str,
        radius: float = 1.2,
    ) -> tuple[str, str]:
        self.add(
            name,
            "spatializer",
            kind="sofa",
            config={
                "filename": sofa_path,
                "blocksize": 128,
                "tailsize": 256,
                "gain": 1.0,
            },
            control={"Azimuth": azimuth, "Elevation": elevation, "Radius": radius},
        )
        return f"{name}:Out L", f"{name}:Out R"

    def convolver(self, name: str, filename: str, channel: int) -> str:
        # The hall impulse is nearly two seconds long. Larger partitions for
        # the late tail save hundreds of FFT multiplies per callback without
        # delaying the direct tap. Short SOFA filters use their own settings.
        self.add(
            name,
            "convolver",
            config={
                "filename": filename,
                "blocksize": 256,
                "tailsize": 2048,
                "gain": 1.0,
                "channel": channel,
            },
        )
        return f"{name}:Out"

    def limiter(self, name: str) -> tuple[str, str]:
        self.add(
            name,
            "fastLookaheadLimiter",
            kind="ladspa",
            plugin="fast_lookahead_limiter_1913",
            control={
                "Input gain (dB)": 0.0,
                "Limit (dB)": -1.0,
                "Release time (s)": 0.12,
            },
        )
        return f"{name}:Output 1", f"{name}:Output 2"


def _filtered_chain(
    graph: _Graph,
    name: str,
    source: str,
    *,
    highpass: float | None = None,
    lowpass: float | None = None,
    shelf: tuple[float, float] | None = None,
    allpass: float | None = None,
    allpass_q: float = 0.9,
    delay_s: float | None = None,
    gain: float = 1.0,
) -> str:
    """Build a mono high-pass/low-pass/shelf/all-pass/delay/gain chain."""
    current = source
    if highpass is not None:
        node = f"{name}Hp"
        graph.add(node, "bq_highpass", control={"Freq": highpass, "Q": 0.707})
        graph.link(current, f"{node}:In")
        current = f"{node}:Out"
    if lowpass is not None:
        node = f"{name}Lp"
        graph.add(node, "bq_lowpass", control={"Freq": lowpass, "Q": 0.707})
        graph.link(current, f"{node}:In")
        current = f"{node}:Out"
    if shelf is not None:
        shelf_freq, shelf_gain = shelf
        if abs(shelf_gain) >= 0.01:
            node = f"{name}Shelf"
            graph.add(
                node,
                "bq_lowshelf",
                control={"Freq": shelf_freq, "Gain": shelf_gain, "Q": 0.707},
            )
            graph.link(current, f"{node}:In")
            current = f"{node}:Out"
    if allpass is not None:
        node = f"{name}Ap"
        graph.add(node, "bq_allpass", control={"Freq": allpass, "Q": allpass_q})
        graph.link(current, f"{node}:In")
        current = f"{node}:Out"
    if delay_s is not None:
        node = f"{name}Delay"
        graph.add(
            node,
            "delay",
            config={"max-delay": max(0.05, delay_s * 2.0), "latency": 0.0},
            control={"Delay (s)": delay_s, "Feedback": 0.0, "Feedforward": 0.0},
        )
        graph.link(current, f"{node}:In")
        current = f"{node}:Out"
    if gain != 1.0:
        node = f"{name}Gain"
        graph.add(node, "linear", control={"Mult": gain, "Add": 0.0})
        graph.link(current, f"{node}:In")
        current = f"{node}:Out"
    return current


def _bass_punch(
    graph: _Graph, name: str, source: str, spatial: SpatialSpec
) -> str:
    """Broad 100 Hz boost that is audible on small speakers and earbuds.

    The node is always present (0 dB at ``bass_boost == 0``) so the final
    playback port name never depends on a control value.
    """
    node = f"{name}Punch"
    graph.add(
        node,
        "bq_peaking",
        control={
            "Freq": _BASS_PUNCH_HZ,
            "Q": 0.75,
            "Gain": _BASS_PUNCH_DB * spatial.bass_boost,
        },
    )
    graph.link(source, f"{node}:In")
    return f"{node}:Out"


def _lr4_highpass(
    graph: _Graph, name: str, source: str, *, freq: float = _BASS_CROSSOVER_HZ
) -> str:
    """Two cascaded 2nd-order high-passes = 4th-order Linkwitz-Riley."""
    first = _filtered_chain(graph, name, source, highpass=freq)
    return _filtered_chain(graph, f"{name}2", first, highpass=freq)


def _lfe_chain(
    graph: _Graph,
    mid: str,
    spatial: SpatialSpec,
    *,
    crossover: float = _BASS_CROSSOVER_HZ,
) -> str:
    """Managed LFE: LR4 low-pass, deep shelf and the shared boost law."""
    lfe = _filtered_chain(
        graph, "lfe1", mid, highpass=20.0, lowpass=crossover
    )
    return _filtered_chain(
        graph,
        "lfe2",
        lfe,
        lowpass=crossover,
        shelf=(_BASS_DEEP_HZ, _BASS_DEEP_DB * spatial.bass_boost),
        gain=_BASS_LFE_GAIN + _BASS_LFE_GAIN_RANGE * spatial.bass_boost,
    )


def _bass_only_layout(
    graph: _Graph, left: str, right: str, spatial: SpatialSpec
) -> str:
    """Render one summed mono bass bus for ``SpatialMode.BASS_ONLY``.

    The 0.5/0.5 sum preserves a centred mono signal at unity gain and avoids
    clipping an uncorrelated stereo sum.  The 20 Hz high-pass protects the
    driver from DC/rumble; two cascaded 2nd-order low-passes form a 4th-order
    Linkwitz-Riley low-pass at the user's crossover.  A 24 dB/octave slope is
    what keeps dialogue and treble out of the bass-only output.

    Bass boost is a low shelf at 40 Hz, not the shared 100 Hz punch band: the
    bass-only path has no main-channel low end to sum with, so the deep shelf
    is the useful control.  Output gain is always present, and phase is a real
    delay at the crossover frequency: 0–180° corresponds to 0–half a period.
    The limiter is applied later by :func:`_bass_only_outputs`.
    """
    mono = graph.mixer("bassMono", [(left, 0.5), (right, 0.5)])
    bass = _filtered_chain(
        graph, "bassRumble", mono, highpass=_BASS_ONLY_HIGHPASS_HZ
    )
    bass = _filtered_chain(graph, "bassLp1", bass, lowpass=spatial.crossover_hz)
    bass = _filtered_chain(graph, "bassLp2", bass, lowpass=spatial.crossover_hz)
    bass = _filtered_chain(
        graph,
        "bassBoost",
        bass,
        shelf=(_BASS_ONLY_BOOST_HZ, _BASS_ONLY_BOOST_DB * spatial.bass_boost),
    )
    gain = 10.0 ** (spatial.gain_db / 20.0)
    gain_out = graph.linear("bassGain", gain)
    graph.link(bass, "bassGain:In")
    delay_s = (spatial.phase_deg / 360.0) / spatial.crossover_hz
    return _filtered_chain(graph, "bassPhase", gain_out, delay_s=delay_s)


def _bass_only_outputs(
    graph: _Graph, bass: str, spatial: SpatialSpec
) -> list[str]:
    """Map the mono bass bus to the physical playback channels.

    On stereo there is no LFE channel: the same bass is sent identically to FL
    and FR through one stereo limiter instance, so both ears receive the same
    summed mono signal.  On a genuine 6/8-channel device the bass goes to the
    physical LFE port only; every other physical channel is fed a zero node so
    no dialogue or treble can leak out and the channel order stays exact.
    """
    if spatial.output_channels == 2:
        left, right = _finish(graph, bass, bass, spatial.limiter)
        return [left, right]

    if spatial.limiter:
        lfe, _unused = graph.limiter("bassLim")
        graph.link(bass, "bassLim:Input 1")
        graph.link(bass, "bassLim:Input 2")
    else:
        safety = graph.linear("bassSafety", 0.55)
        graph.link(bass, "bassSafety:In")
        lfe = safety

    outputs: list[str] = []
    for index, position in enumerate(spatial.output_positions):
        if position == "LFE":
            outputs.append(lfe)
        else:
            # The mute node must still be part of the processing graph.  A
            # completely unlinked linear node is discarded by PipeWire's
            # filter-chain, which silently shrinks an 8-channel playback node
            # back to two ports.  Feeding it the bass and multiplying by zero
            # keeps the physical port while guaranteeing silence.
            mute = graph.linear(f"bassMute{index}", 0.0)
            graph.link(bass, f"bassMute{index}:In")
            outputs.append(mute)
    return outputs


def _tone_stage(
    graph: _Graph, bands: tuple[BiquadBand, ...]
) -> tuple[str, str, str, str]:
    """Input EQ; returns (left_out, right_out, left_in, right_in).

    PipeWire 1.6.2 takes pointers to the controls before appending EnumFormat
    in setup_streams(). The 8-band height graph straddles a 4 KiB allocation
    boundary there. A single param_eq runs the same ordered biquads with
    independent channel histories and no per-band control pods.
    """
    filters = []
    for band in bands:
        if band.enabled:
            params = " ".join(
                f"{key.lower()} = {_fmt(value)}" for key, value in band.control_params().items()
            )
            filters.append(f"{{ type = {band.kind.pipewire_label} {params} }}")
    if not filters:
        graph.add("hubL", "copy")
        graph.add("hubR", "copy")
        return "hubL:Out", "hubR:Out", "hubL:In", "hubR:In"
    graph.nodes.append(
        "            { type = builtin name = tone label = param_eq\n"
        "              config = { filters = [\n                "
        + "\n                ".join(filters)
        + "\n              ] } }"
    )
    return "tone:Out 1", "tone:Out 2", "tone:In 1", "tone:In 2"


def _bus(graph: _Graph, prefix: str, sources: list[str]) -> str:
    """Mix many mono sources with ≤8-input mixers, then apply headroom."""
    groups = [sources[index : index + 6] for index in range(0, len(sources), 6)]
    group_outputs: list[str] = []
    for index, group in enumerate(groups):
        name = f"{prefix}Grp{index}"
        group_outputs.append(
            graph.mixer(name, [(source, 1.0) for source in group])
        )
    mix_name = f"{prefix}Mix"
    mixed = graph.mixer(mix_name, [(source, 1.0) for source in group_outputs])
    trim_name = f"{prefix}Trim"
    graph.add(trim_name, "linear", control={"Mult": _BINAURAL_TRIM, "Add": 0.0})
    graph.link(mixed, f"{trim_name}:In")
    return f"{trim_name}:Out"


def _add_room(graph: _Graph, left: str, right: str, ir_path: str | None) -> tuple[str, str]:
    if not ir_path:
        return left, right
    conv_l = graph.convolver("convL", ir_path, 0)
    conv_r = graph.convolver("convR", ir_path, 1)
    graph.link(left, "convL:In")
    graph.link(right, "convR:In")
    return conv_l, conv_r


def _finish(graph: _Graph, left: str, right: str, limiter: bool) -> tuple[str, str]:
    if limiter:
        out_l, out_r = graph.limiter("lim")
        graph.link(left, "lim:Input 1")
        graph.link(right, "lim:Input 2")
        return out_l, out_r
    # No limiter installed: conservative fixed headroom instead of a graph
    # that silently clips.  The UI states that the limiter is unavailable.
    safety_l = graph.linear("safetyL", 0.55)
    safety_r = graph.linear("safetyR", 0.55)
    graph.link(left, "safetyL:In")
    graph.link(right, "safetyR:In")
    return safety_l, safety_r


def _binaural_layout(
    graph: _Graph, left: str, right: str, spatial: SpatialSpec, sofa_path: str
) -> tuple[list[tuple[str, str]], str]:
    """Return the directional ear pairs and the separate managed bass bus.

    The front stage is a real three-channel extraction rather than three
    copies of the mid signal: a band-limited centre (120 Hz–7 kHz) is removed
    from the front L/R feeds, which prevents the classic comb-filtered,
    triple-centre phantom image.  Bass is managed separately so the LFE is the
    only deep-bass path, and each surround feed gets its own all-pass
    decorrelator instead of being a delayed clone of the same side signal.
    The 7.1 layout stops at the bed; the 7.1.4 layout adds four height feeds.
    """
    amount = spatial.amount
    width = spatial.width
    # Intensity scales the whole virtual bed; width moves energy from the
    # front half towards the sides and rear.  Both are continuous gain laws,
    # so a control change never switches a channel on or off.
    side_gain = 0.68 * amount * (0.45 + 0.55 * width)
    rear_gain = 0.52 * amount * (0.25 + 0.75 * width)
    height_gain = 0.38 * amount * width
    theatre = _is_theatre(spatial)
    if theatre:
        side_gain *= _THEATRE_SIDE_GAIN
        rear_gain *= _THEATRE_REAR_GAIN
        height_gain *= _THEATRE_HEIGHT_GAIN
    # Hall depth: the surrounds sit further back than the screen, so their
    # decorrelation delays stretch.  The centre path keeps its short delays.
    side_delay_l, side_delay_r = (0.020, 0.028) if theatre else (0.012, 0.018)
    rear_delay_l, rear_delay_r = (0.040, 0.048) if theatre else (0.025, 0.032)

    mid = graph.mixer("mid", [(left, 0.5), (right, 0.5)])
    side = graph.mixer("side", [(left, 0.5), (right, -0.5)])
    right_side = graph.mixer("rside", [(left, -0.5), (right, 0.5)])

    # Band-limited centre extraction.  The same filtered centre is subtracted
    # from L/R and sent to the centre speaker, so the sum remains flat while
    # the correlated dialogue stops arriving from three directions at once.
    centre_band = _filtered_chain(
        graph, "centreBand", mid, highpass=120.0, lowpass=7000.0
    )
    centre = _filtered_chain(graph, "centre", centre_band, gain=0.92)
    front_l = graph.mixer("frontL", [(left, 1.0), (centre_band, -0.5)])
    front_r = graph.mixer("frontR", [(right, 1.0), (centre_band, -0.5)])
    front_l = _lr4_highpass(
        graph, "frontLhp", front_l, freq=_BINAURAL_CROSSOVER_HZ
    )
    front_r = _lr4_highpass(
        graph, "frontRhp", front_r, freq=_BINAURAL_CROSSOVER_HZ
    )
    front_l = _filtered_chain(graph, "frontLlevel", front_l, gain=0.90)
    front_r = _filtered_chain(graph, "frontRlevel", front_r, gain=0.90)

    # One mono bass bus, sent equally to both ears. The HRTF front feeds
    # roll off at the same 120 Hz. Keep the punch on the direct path.
    lfe = _lfe_chain(
        graph, mid, spatial, crossover=_BINAURAL_CROSSOVER_HZ
    )
    lfe = _bass_punch(graph, "lfe", lfe, spatial)

    feeds: dict[str, str] = {
        "FL": front_l,
        "FR": front_r,
        "FC": centre,
    }
    feeds["SL"] = _filtered_chain(
        graph, "sl", side, highpass=150.0, allpass=430.0, delay_s=side_delay_l,
        gain=side_gain,
    )
    feeds["SR"] = _filtered_chain(
        graph, "sr", right_side, highpass=150.0, allpass=570.0, delay_s=side_delay_r,
        gain=side_gain,
    )
    feeds["BL"] = _filtered_chain(
        graph, "bl", side, highpass=200.0, allpass=820.0, delay_s=rear_delay_l,
        gain=rear_gain,
    )
    feeds["BR"] = _filtered_chain(
        graph, "br", right_side, highpass=200.0, allpass=1080.0, delay_s=rear_delay_r,
        gain=rear_gain,
    )
    if spatial.layout is SpatialLayout.HEIGHT_714:
        height_specs = (
            ("TFL", side, 0.008, 2100.0),
            ("TFR", right_side, 0.014, 2700.0),
            ("TBL", side, 0.021, 3300.0),
            ("TBR", right_side, 0.027, 3900.0),
        )
        if theatre:
            # Hall height reflections arrive later too, without approaching
            # the rear-feed phrase so the decorrelators stay distinct.
            height_specs = tuple(
                (name, src, delay_s + 0.006, freq)
                for name, src, delay_s, freq in height_specs
            )
        for name, source, delay_s, allpass in height_specs:
            feeds[name] = _filtered_chain(
                graph, name.lower(), source, highpass=2200.0, allpass=allpass,
                delay_s=delay_s, gain=height_gain,
            )

    speakers = (
        _BINAURAL_SPEAKERS_71
        if spatial.layout is SpatialLayout.SURROUND_71
        else _BINAURAL_SPEAKERS_714
    )
    outputs: list[tuple[str, str]] = []
    for name, azimuth, elevation in speakers:
        # A small distance spread adds front-to-back depth without turning the
        # rear into a different loudness.  The SOFA HRTF itself supplies the
        # elevation and interaural cues.  In a theatre hall the surrounds are
        # seated further away than the screen, hence the larger radius.
        if name in {"FL", "FR", "FC"}:
            radius = 1.15
        elif theatre:
            radius = _THEATRE_SIDE_RADIUS
        else:
            radius = 1.55
        speaker = graph.spatial(f"spk{name}", azimuth, elevation, sofa_path, radius)
        graph.link(feeds[name], f"spk{name}:In")
        outputs.append(speaker)
    return outputs, lfe


def _speaker_layout(
    graph: _Graph, left: str, right: str, spatial: SpatialSpec
) -> tuple[str, str]:
    """Transaural/ambience virtualiser for two loudspeakers.

    Three decorrelated side-signal taps create a wide, enveloping field; a
    common high-frequency air tap adds height without hard phase cancellation;
    the room convolver supplies lateral early reflections; and the final
    matrix is a simplified transaural inverse (negative, delayed, band-limited
    crossfeed with makeup gain) rather than a plain stereo widener.
    """
    amount = spatial.amount
    width = spatial.width
    mid = graph.mixer("mid", [(left, 0.5), (right, 0.5)])
    side = graph.mixer("side", [(left, 0.5), (right, -0.5)])
    lfe = _lfe_chain(graph, mid, spatial)
    # LR4 bass management keeps the direct path and the added LFE in phase.
    left_main = _lr4_highpass(graph, "leftMain", left)
    right_main = _lr4_highpass(graph, "rightMain", right)
    left_main = _filtered_chain(graph, "leftMainLevel", left_main, gain=0.95)
    right_main = _filtered_chain(graph, "rightMainLevel", right_main, gain=0.95)
    left_main = _bass_punch(graph, "leftMain", left_main, spatial)
    right_main = _bass_punch(graph, "rightMain", right_main, spatial)
    theatre = _is_theatre(spatial)
    amb1_gain = 0.68 * amount * (0.40 + 0.60 * width)
    amb2_gain = 0.46 * amount * (0.20 + 0.80 * width)
    amb3_gain = 0.28 * amount * width
    if theatre:
        # A hall heard on two loudspeakers needs more, later ambience: the
        # real room is smaller than the virtual hall is pretending to be.
        amb1_gain *= 1.25
        amb2_gain *= 1.40
        amb3_gain *= 1.25
    amb1 = _filtered_chain(
        graph, "amb1", side, highpass=250.0, allpass=670.0,
        delay_s=0.020 if theatre else 0.012, gain=amb1_gain,
    )
    amb2 = _filtered_chain(
        graph, "amb2", side, highpass=500.0, allpass=1300.0,
        delay_s=0.038 if theatre else 0.023, gain=amb2_gain,
    )
    amb3 = _filtered_chain(
        graph, "amb3", side, highpass=3000.0, allpass=3100.0,
        delay_s=0.016 if theatre else 0.009, gain=amb3_gain,
    )
    air = _filtered_chain(
        graph, "air", side, highpass=5000.0, allpass=4200.0, delay_s=0.006,
        gain=0.16 * amount * width,
    )
    left_pre = graph.mixer(
        "leftPre",
        [(left_main, 1.0), (amb1, 1.0), (amb2, 1.0), (amb3, 1.0), (air, 1.0)],
    )
    right_pre = graph.mixer(
        "rightPre",
        [(right_main, 1.0), (amb1, -1.0), (amb2, 1.0), (amb3, -1.0), (air, 1.0)],
    )
    left_pre = _filtered_chain(graph, "leftTrim", left_pre, gain=_SPEAKER_TRIM)
    right_pre = _filtered_chain(graph, "rightTrim", right_pre, gain=_SPEAKER_TRIM)

    room_l, room_r = _add_room(graph, left_pre, right_pre, spatial.room_ir)
    # Approximate transaural crosstalk cancellation: a delayed, band-limited
    # negative copy of the opposite speaker.  The 1.18 make-up gain restores
    # the level lost to the negative cross term; the high-pass keeps bass
    # mono-safe.  This is most effective in a near-field sweet spot.
    cross_gain = -(0.30 + 0.20 * width)
    cross_l = _filtered_chain(
        graph, "crossL", room_r, highpass=150.0, lowpass=4200.0,
        allpass=900.0, delay_s=0.00028, gain=cross_gain,
    )
    cross_r = _filtered_chain(
        graph, "crossR", room_l, highpass=150.0, lowpass=4200.0,
        allpass=900.0, delay_s=0.00028, gain=cross_gain,
    )
    # Keep the bass centred and dry, with the same direct gain as before.
    bass = (lfe, _SPEAKER_TRIM * _SPEAKER_MAKEUP)
    left_out = graph.mixer("leftCtc", [(room_l, _SPEAKER_MAKEUP), (cross_l, 1.0), bass])
    right_out = graph.mixer("rightCtc", [(room_r, _SPEAKER_MAKEUP), (cross_r, 1.0), bass])
    return left_out, right_out


def _finish_discrete(
    graph: _Graph, channels: list[str], limiter: bool
) -> list[str]:
    """Limit or trim each physical channel independently, in output order.

    The only LADSPA limiter available here is the SWH stereo look-ahead
    limiter, so every physical channel gets its own instance: the mono source
    is fed to both inputs and only ``Output 1`` is used.  Linking channels into
    arbitrary stereo pairs would couple Centre with LFE (bass ducks dialogue)
    or couple the rear/side pairs and shift the image.  One instance per
    channel has a defined, independent gain envelope and keeps the physical
    order exact.

    When the plugin is missing, fixed 0.55× headroom is applied instead.
    """
    outputs: list[str] = []
    if limiter:
        for index, source in enumerate(channels):
            name = f"lim{index}"
            out, _unused = graph.limiter(name)
            graph.link(source, f"{name}:Input 1")
            graph.link(source, f"{name}:Input 2")
            outputs.append(out)
        return outputs
    for index, source in enumerate(channels):
        name = f"safety{index}"
        graph.add(name, "linear", control={"Mult": 0.55, "Add": 0.0})
        graph.link(source, f"{name}:In")
        outputs.append(f"{name}:Out")
    return outputs


def _discrete_layout(
    graph: _Graph, left: str, right: str, spatial: SpatialSpec
) -> list[str]:
    """Upmix stereo to a real 5.1/7.1 playback bed.

    The capture side stays stereo so ordinary stereo applications work
    unchanged.  The graph extracts a band-limited centre, a side difference, a
    decorrelated rear pair and a managed LFE, then writes them to the physical
    channel positions in ``SpatialSpec.output_positions``.  A 5.1 device gets
    the side feeds folded into its rear pair; no channel is duplicated.
    """
    amount = spatial.amount
    width = spatial.width
    side_gain = 0.55 * amount * (0.50 + 0.50 * width)
    rear_gain = 0.50 * amount * (0.30 + 0.70 * width)
    theatre = _is_theatre(spatial)
    if theatre:
        side_gain *= _THEATRE_SIDE_GAIN
        rear_gain *= _THEATRE_REAR_GAIN
    side_delay_l, side_delay_r = (0.020, 0.028) if theatre else (0.012, 0.018)
    rear_delay_l, rear_delay_r = (0.040, 0.048) if theatre else (0.025, 0.032)

    mid = graph.mixer("mid", [(left, 0.5), (right, 0.5)])
    side = graph.mixer("side", [(left, 0.5), (right, -0.5)])
    right_side = graph.mixer("rside", [(left, -0.5), (right, 0.5)])

    centre_band = _filtered_chain(
        graph, "centreBand", mid, highpass=120.0, lowpass=7000.0
    )
    centre = _filtered_chain(graph, "centre", centre_band, gain=0.92)
    front_l = graph.mixer("frontL", [(left, 1.0), (centre_band, -0.5)])
    front_r = graph.mixer("frontR", [(right, 1.0), (centre_band, -0.5)])
    front_l = _lr4_highpass(graph, "frontLhp", front_l)
    front_r = _lr4_highpass(graph, "frontRhp", front_r)
    front_l = _filtered_chain(graph, "frontLlevel", front_l, gain=0.90)
    front_r = _filtered_chain(graph, "frontRlevel", front_r, gain=0.90)
    front_l = _bass_punch(graph, "frontL", front_l, spatial)
    front_r = _bass_punch(graph, "frontR", front_r, spatial)

    lfe = _lfe_chain(graph, mid, spatial)

    side_l = _filtered_chain(
        graph, "sl", side, highpass=150.0, allpass=430.0, delay_s=side_delay_l,
        gain=side_gain,
    )
    side_r = _filtered_chain(
        graph, "sr", right_side, highpass=150.0, allpass=570.0, delay_s=side_delay_r,
        gain=side_gain,
    )
    rear_l = _filtered_chain(
        graph, "rl", side, highpass=200.0, allpass=820.0, delay_s=rear_delay_l,
        gain=rear_gain,
    )
    rear_r = _filtered_chain(
        graph, "rr", right_side, highpass=200.0, allpass=1080.0, delay_s=rear_delay_r,
        gain=rear_gain,
    )

    if spatial.output_channels == 8:
        channels = [
            front_l,
            front_r,
            centre,
            lfe,
            rear_l,
            rear_r,
            side_l,
            side_r,
        ]
    else:
        # 5.1 has one surround pair.  Fold the side image into the rear pair
        # and trim the sum so the correlated centre of the two decorrelators
        # does not add extra level.
        surround_l = graph.mixer("surL", [(rear_l, 1.0), (side_l, 0.65)])
        surround_r = graph.mixer("surR", [(rear_r, 1.0), (side_r, 0.65)])
        surround_l = _filtered_chain(graph, "surLTrim", surround_l, gain=0.80)
        surround_r = _filtered_chain(graph, "surRTrim", surround_r, gain=0.80)
        channels = [front_l, front_r, centre, lfe, surround_l, surround_r]
    return _finish_discrete(graph, channels, spatial.limiter)


def _render_filter_graph(spec: ChainSpec) -> tuple[list[str], list[str], list[str], list[str]]:
    spatial = spec.spatial
    if spatial is None:  # pragma: no cover - guarded by render_chain_conf
        raise ChainSpecError("spatial graph requested without a SpatialSpec")
    graph = _Graph()
    left, right, left_in, right_in = _tone_stage(graph, spec.bands)
    if spatial.mode is SpatialMode.BINAURAL:
        sofa_path = spatial.resolved_sofa()
        if not sofa_path:
            raise ChainSpecError(
                "binaural Cinema Spatial needs a SOFA HRTF file; "
                "install libmysofa1 or set SONICFX_SOFA"
            )
        speakers, bass = _binaural_layout(graph, left, right, spatial, sofa_path)
        left_sources = [pair[0] for pair in speakers]
        right_sources = [pair[1] for pair in speakers]
        left = _bus(graph, "L", left_sources)
        right = _bus(graph, "R", right_sources)
        left, right = _add_room(graph, left, right, spatial.room_ir)
        # Rejoin the dry bass before the limiter. PipeWire 1.6's SOFA plugin
        # reports the entire HRIR length as latency, not the impulse's arrival.
        # Delaying bass by that length would shift the crossover by >1 cycle.
        left = graph.mixer("earL", [(left, 1.0), (bass, _BINAURAL_TRIM)])
        right = graph.mixer("earR", [(right, 1.0), (bass, _BINAURAL_TRIM)])
    elif spatial.mode is SpatialMode.BASS_ONLY:
        bass = _bass_only_layout(graph, left, right, spatial)
        outputs = _bass_only_outputs(graph, bass, spatial)
        if not graph.nodes:  # pragma: no cover - impossible for valid specs
            raise ChainSpecError("empty bass-only spatial graph")
        return graph.nodes, graph.links, [left_in, right_in], outputs
    elif spatial.mode is SpatialMode.DISCRETE:
        outputs = _discrete_layout(graph, left, right, spatial)
        if not graph.nodes:  # pragma: no cover - impossible for valid specs
            raise ChainSpecError("empty discrete spatial graph")
        return graph.nodes, graph.links, [left_in, right_in], outputs
    else:
        left, right = _speaker_layout(graph, left, right, spatial)
        # _speaker_layout already applies the room; it does not include the
        # limiter yet so the shared finish stage can do so once.
    left, right = _finish(graph, left, right, spatial.limiter)
    if not graph.nodes:  # pragma: no cover - impossible for valid specs
        raise ChainSpecError("empty spatial graph")
    return graph.nodes, graph.links, [left_in, right_in], [left, right]


def render_spatial_conf(spec: ChainSpec, *, generation: int = 0) -> str:
    """Render the complete child-daemon config for a Cinema Spatial chain."""
    if generation < 0:
        raise ChainSpecError("generation must be >= 0")
    spatial = spec.spatial
    if spatial is None:
        raise ChainSpecError("spatial graph requested without a SpatialSpec")
    nodes, links, inputs, outputs = _render_filter_graph(spec)
    description = _escape(_clean_description(spec.sink_description))
    positions = " ".join(spatial.output_positions)
    if spec.target_sink is None:
        target_line = ""
    elif isinstance(spec.target_sink, int):
        target_line = f"\n                node.target = {spec.target_sink}"
    else:
        target_line = f'\n                node.target = "{_escape(spec.target_sink)}"'
    node_block = "\n".join(nodes)
    link_block = "\n".join(links)
    input_block = " ".join(f'"{port}"' for port in inputs)
    output_block = " ".join(f'"{port}"' for port in outputs)
    return f"""# Generated by SonicFX Ultimate — Virtual Cinema — do not edit by hand.
# Native PipeWire graph: {spatial.mode.value} mode, {spatial.layout.value} layout,
# {spatial.room.value} room, {spatial.output_channels}-channel playback.
{_chain_context(spec)}
    {{   name = libpipewire-module-filter-chain
        args = {{
            node.description = "{description}"
            media.name       = "{description}"
            filter.graph = {{
                nodes = [
{node_block}
                ]
                links = [
{link_block}
                ]
                inputs = [ {input_block} ]
                outputs = [ {output_block} ]
            }}
            capture.props = {{
                node.name        = "{spec.sink_name}"
                node.description = "{description}"
                media.class      = "Audio/Sink"
                sonicfx.generation = "{generation}"
                audio.channels   = 2
                audio.position   = [ FL FR ]
            }}
            playback.props = {{
                node.name        = "{spec.playback_name}"
                node.passive     = true
                node.autoconnect = {"true" if spec.autoconnect else "false"}{target_line}
                audio.channels   = {spatial.output_channels}
                audio.position   = [ {positions} ]
            }}
        }}
    }}
]
"""
