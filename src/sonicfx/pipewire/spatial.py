"""Cinema Spatial design data and HRTF/room-response discovery (control plane).

The real-time processing lives in PipeWire's native filter-chain: SOFA HRTF
spatialisers, builtin biquads/mixers/delays/convolvers and the SWH look-ahead
limiter.  This module only describes the virtual layout, validates user
settings, finds a freely licensed SOFA file and generates the room response
used by the convolver stages.

No Dolby/Atmos branding or object-audio claim belongs here.  The binaural mode
renders a virtual loudspeaker bed with measured HRTFs; the speaker mode is a
transaural/ambience virtualiser for two loudspeakers; the discrete mode writes
the upmixed bed to a real 6/8-channel device.  The binaural bed can be the
existing 7.1.4-style layout or a height-free 7.1 layout.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

__all__ = [
    "BASS_ONLY_CROSSOVER_DEFAULT_HZ",
    "BASS_ONLY_CROSSOVER_MAX_HZ",
    "BASS_ONLY_CROSSOVER_MIN_HZ",
    "BASS_ONLY_GAIN_MAX_DB",
    "BASS_ONLY_GAIN_MIN_DB",
    "BASS_ONLY_PHASE_MAX_DEG",
    "DEFAULT_SOFA_CANDIDATES",
    "DISCRETE_POSITIONS_51",
    "DISCRETE_POSITIONS_71",
    "RoomSize",
    "SpatialLayout",
    "SpatialMode",
    "SpatialSpec",
    "ensure_room_ir",
    "find_sofa_file",
    "infer_spatial_mode",
    "limiter_available",
    "room_ir_path",
]

#: Bass-only design limits.  The crossover is deliberately kept in the
#: subwoofer range: above 160 Hz a 4th-order low-pass starts removing audible
#: male voices rather than just the cinema low end.
BASS_ONLY_CROSSOVER_MIN_HZ = 40.0
BASS_ONLY_CROSSOVER_MAX_HZ = 160.0
BASS_ONLY_CROSSOVER_DEFAULT_HZ = 80.0
BASS_ONLY_GAIN_MIN_DB = -24.0
BASS_ONLY_GAIN_MAX_DB = 12.0
BASS_ONLY_PHASE_MAX_DEG = 180.0

#: System locations shipped by libmysofa/Ubuntu.  Both files are freely usable;
#: see /usr/share/doc/libmysofa1/copyright (BSD-3-clause, with the MIT KEMAR
#: dataset citation).  An explicit SONICFX_SOFA path or a user SOFA in
#: ~/.local/share/sonicfx/hrtf takes priority.
DEFAULT_SOFA_CANDIDATES = (
    Path("/usr/share/libmysofa/MIT_KEMAR_normal_pinna.sofa"),
    Path("/usr/share/libmysofa/default.sofa"),
)

#: User-supplied HRTF directory (first .sofa file wins).
USER_SOFA_DIR = Path.home() / ".local" / "share" / "sonicfx" / "hrtf"

#: Room-IR recipe version, so a tuning change invalidates old files.
_ROOM_IR_VERSION = 3

_SOFA_EXTS = (".sofa",)


class SpatialMode(StrEnum):
    """Output strategy for the virtual cinema stage.

    ``BINAURAL`` renders the virtual bed to stereo with measured HRTFs;
    ``SPEAKER`` is a two-channel transaural virtualiser; ``DISCRETE`` routes
    the upmixed bed to a real 5.1/7.1 device; ``BASS_ONLY`` discards everything
    above its crossover and renders one summed mono bass bus.  ``AUTO`` is a
    user choice that the controller resolves before a graph is built.
    """

    AUTO = "auto"
    BINAURAL = "binaural"
    SPEAKER = "speaker"
    DISCRETE = "discrete"
    BASS_ONLY = "bass_only"

    @property
    def label(self) -> str:
        return {
            SpatialMode.AUTO: "Auto (from device)",
            SpatialMode.BINAURAL: "Headphones · binaural 7.1",
            SpatialMode.SPEAKER: "Stereo speakers · transaural",
            SpatialMode.DISCRETE: "Multichannel · discrete",
            SpatialMode.BASS_ONLY: "Bass only · cinema LFE bass",
        }[self]


class SpatialLayout(StrEnum):
    """Virtual loudspeaker bed used by the binaural renderer.

    ``HEIGHT_714`` keeps the original 7.1.4-style ring with four height feeds.
    ``SURROUND_71`` is the height-free 7.1 bed: front L/R/C, side L/R, rear
    L/R and LFE.  Neither value is a Dolby/Atmos bed or a discrete output
    format; both are rendered to the same stereo output.
    """

    HEIGHT_714 = "7.1.4"
    SURROUND_71 = "7.1"

    @property
    def label(self) -> str:
        return {
            SpatialLayout.HEIGHT_714: "7.1.4 · height",
            SpatialLayout.SURROUND_71: "7.1 · no height",
        }[self]

    @property
    def speaker_count(self) -> int:
        """Number of virtual feeds, including LFE."""
        return 8 if self is SpatialLayout.SURROUND_71 else 12


class RoomSize(StrEnum):
    """Preset room characters; values feed the synthetic room response.

    ``LARGE`` is a big living-room/cinema space.  ``THEATRE`` is the larger
    hall character: a longer predelay (screen-to-seat distance), a longer
    decay and more lateral spread, plus the enveloping-surround tuning in
    ``spatial_graph``.  It is a synthetic hall, not a measured theatre.
    """

    SMALL = "small"
    MEDIUM = "medium"
    LARGE = "large"
    THEATRE = "theatre"

    @property
    def label(self) -> str:
        return {
            RoomSize.SMALL: "Small room",
            RoomSize.MEDIUM: "Medium room",
            RoomSize.LARGE: "Large cinema",
            RoomSize.THEATRE: "Cinema theatre hall",
        }[self]


#: PipeWire channel order for the discrete playback side.  ``RL/RR`` precede
#: ``SL/SR`` here because that is the standard 7.1 position order used by
#: PipeWire/PulseAudio; the UI still names the eight feeds FL, FR, C, LFE,
#: SL, SR, RL, RR.
DISCRETE_POSITIONS_71: tuple[str, ...] = (
    "FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR",
)
DISCRETE_POSITIONS_51: tuple[str, ...] = ("FL", "FR", "FC", "LFE", "RL", "RR")


@dataclass(frozen=True)
class SpatialSpec:
    """Immutable description of one virtual cinema stage.

    ``mode`` must be resolved before rendering: AUTO is a controller/UI choice,
    not a graph choice.  ``sofa_path`` is required for BINAURAL; speaker and
    discrete modes do not use HRTFs.  ``layout`` selects the virtual bed used
    by binaural mode; speaker mode ignores it because that renderer is a
    two-channel transaural effect.  ``output_channels`` is 2 for binaural and
    speaker mode, or 6/8 for a discrete 5.1/7.1 device.  ``room_ir`` is filled
    by the supervised daemon after it has generated/cached the stereo room WAV.

    ``amount`` is the surround intensity, ``width`` controls side/rear
    separation, and ``bass_boost`` raises the 100 Hz punch band, the 40 Hz
    deep shelf and the managed LFE gain.  That makes it audible on small
    laptop/TWS drivers as well as subwoofers.  All three are continuous
    controls, so changes are smooth gain changes in the native graph rather
    than hard channel switches.

    ``crossover_hz``, ``gain_db`` and ``phase_deg`` are the dedicated
    bass-only controls.  They are ignored by the other modes.  A stereo
    bass-only device receives the same summed mono bass on FL and FR (it has no
    LFE channel); a real 6/8-channel device receives it on LFE and the other
    physical channels are muted.
    """

    mode: SpatialMode = SpatialMode.BINAURAL
    room: RoomSize = RoomSize.MEDIUM
    amount: float = 0.75
    width: float = 0.65
    bass_boost: float = 0.50
    sofa_path: str | None = None
    room_ir: str | None = None
    limiter: bool = True
    layout: SpatialLayout = SpatialLayout.SURROUND_71
    output_channels: int = 2
    crossover_hz: float = BASS_ONLY_CROSSOVER_DEFAULT_HZ
    gain_db: float = 0.0
    phase_deg: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", SpatialMode(self.mode))
        object.__setattr__(self, "room", RoomSize(self.room))
        object.__setattr__(self, "layout", SpatialLayout(self.layout))
        if self.mode is SpatialMode.AUTO:
            raise ValueError(
                "SpatialSpec.mode must be resolved to binaural, speaker, "
                "discrete or bass-only"
            )
        for name in ("amount", "width", "bass_boost"):
            value = getattr(self, name)
            if not math.isfinite(value) or not 0.0 <= value <= 1.0:
                raise ValueError(f"spatial {name} must be a finite value in [0, 1]")
            object.__setattr__(self, name, float(value))
        for name, low, high in (
            ("crossover_hz", BASS_ONLY_CROSSOVER_MIN_HZ, BASS_ONLY_CROSSOVER_MAX_HZ),
            ("gain_db", BASS_ONLY_GAIN_MIN_DB, BASS_ONLY_GAIN_MAX_DB),
            ("phase_deg", 0.0, BASS_ONLY_PHASE_MAX_DEG),
        ):
            raw = getattr(self, name)
            if not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
                raise ValueError(f"spatial {name} must be a finite number")
            value = float(raw)
            if not low <= value <= high:
                raise ValueError(
                    f"spatial {name} must be between {low:g} and {high:g}"
                )
            object.__setattr__(self, name, value)
        try:
            channels = int(self.output_channels)
        except (TypeError, ValueError) as exc:
            raise ValueError("spatial output_channels must be an integer") from exc
        if self.mode is SpatialMode.DISCRETE:
            if channels not in (6, 8):
                raise ValueError(
                    "discrete spatial output needs 6 (5.1) or 8 (7.1) channels"
                )
        elif self.mode is SpatialMode.BASS_ONLY:
            if channels not in (2, 6, 8):
                raise ValueError(
                    "bass-only spatial output needs 2 (dual mono), 6 or 8 "
                    "(physical LFE) channels"
                )
        elif channels != 2:
            raise ValueError(
                "binaural and speaker spatial modes render to exactly 2 channels"
            )
        object.__setattr__(self, "output_channels", channels)
        object.__setattr__(self, "sofa_path", str(self.sofa_path) if self.sofa_path else None)
        object.__setattr__(self, "room_ir", str(self.room_ir) if self.room_ir else None)
        object.__setattr__(self, "limiter", bool(self.limiter))

    # -- output geometry ---------------------------------------------------
    @property
    def theatre(self) -> bool:
        """True for the Cinema Theatre hall character (any output mode)."""
        return self.room is RoomSize.THEATRE

    @property
    def discrete(self) -> bool:
        return self.mode is SpatialMode.DISCRETE

    @property
    def bass_only(self) -> bool:
        return self.mode is SpatialMode.BASS_ONLY

    @property
    def output_positions(self) -> tuple[str, ...]:
        """PipeWire channel positions for the playback side, in port order."""
        if self.mode is SpatialMode.BASS_ONLY:
            if self.output_channels == 8:
                return DISCRETE_POSITIONS_71
            if self.output_channels == 6:
                return DISCRETE_POSITIONS_51
            return ("FL", "FR")
        if not self.discrete:
            return ("FL", "FR")
        return DISCRETE_POSITIONS_71 if self.output_channels == 8 else DISCRETE_POSITIONS_51

    @property
    def virtual_channels(self) -> int:
        """Number of virtual feeds the renderer actually creates.

        Binaural uses the selected bed (8 or 12 feeds including LFE); discrete
        uses the same eight-feed 7.1 bed; speaker mode is a two-channel
        transaural effect; bass-only is one summed mono bass bus.
        """
        if self.mode is SpatialMode.BINAURAL:
            return self.layout.speaker_count
        if self.mode is SpatialMode.DISCRETE:
            return 8
        if self.mode is SpatialMode.BASS_ONLY:
            return 1
        return 2

    # -- design data -------------------------------------------------------
    def room_params(self) -> dict[str, float]:
        """Synthetic room-response parameters for :mod:`sonicfx.dsp.irs`."""
        if self.room is RoomSize.SMALL:
            rt60, size, predelay, wet = 0.55, 0.24, 10.0, 0.085
        elif self.room is RoomSize.THEATRE:
            # Cinema hall: screen several metres ahead (long predelay), a
            # long diffuse decay and more side spread.  The graph adds the
            # matching enveloping surround gains/delays; the centre/dialogue
            # extraction is deliberately unchanged so speech stays anchored.
            rt60, size, predelay, wet = 1.65, 1.0, 34.0, 0.19
        elif self.room is RoomSize.LARGE:
            rt60, size, predelay, wet = 1.25, 0.82, 24.0, 0.135
        else:
            rt60, size, predelay, wet = 0.85, 0.52, 16.0, 0.105
        # A loudspeaker already excites the real room; a lighter synthetic
        # tail avoids a church-like double reverb.  Headphones get the full
        # virtual room because they have no acoustic space of their own.
        # Discrete output skips the room convolver entirely, but keep the
        # design values dry and consistent for fingerprinting/caching.
        if self.mode is not SpatialMode.BINAURAL:
            wet *= 0.55
        if self.room is RoomSize.THEATRE:
            spread = 0.55 if self.mode is SpatialMode.BINAURAL else 0.45
            damping = 0.40
        else:
            spread = 0.35 if self.mode is SpatialMode.BINAURAL else 0.25
            damping = 0.48
        return {
            "rt60_s": rt60,
            "size_norm": size,
            "damping_norm": damping,
            "predelay_ms": predelay,
            "wet_gain": wet,
            "spread_norm": spread,
            "seed": 17.0,
        }

    def fingerprint_payload(self) -> dict[str, object]:
        """Values that change the rendered graph or its design."""
        payload: dict[str, object] = {
            "mode": self.mode.value,
            "layout": self.layout.value,
            "room": self.room.value,
            "amount": round(self.amount, 6),
            "width": round(self.width, 6),
            "bass_boost": round(self.bass_boost, 6),
            "sofa_path": self.sofa_path,
            "limiter": self.limiter,
            "output_channels": self.output_channels,
        }
        if self.bass_only:
            # Keep existing mode fingerprints unchanged; these values only
            # exist in the bass-only graph.
            payload.update(
                {
                    "crossover_hz": round(self.crossover_hz, 6),
                    "gain_db": round(self.gain_db, 6),
                    "phase_deg": round(self.phase_deg, 6),
                }
            )
        return payload

    def resolved_sofa(self) -> str | None:
        """Return the explicit SOFA path or the first installed candidate."""
        if self.sofa_path:
            path = Path(self.sofa_path)
            return str(path) if path.is_file() else None
        found = find_sofa_file()
        return str(found) if found is not None else None


def find_sofa_file() -> Path | None:
    """Locate a usable SOFA HRTF, preferring an explicit user override.

    ``SONICFX_SOFA`` may name a file or a directory.  A directory is searched
    for ``*.sofa``.  This function never downloads anything.
    """
    override = os.environ.get("SONICFX_SOFA", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file() and candidate.suffix.lower() in _SOFA_EXTS:
            return candidate
        if candidate.is_dir():
            for path in sorted(candidate.glob("*.sofa")):
                return path
    if USER_SOFA_DIR.is_dir():
        for path in sorted(USER_SOFA_DIR.glob("*.sofa")):
            return path
    for path in DEFAULT_SOFA_CANDIDATES:
        if path.is_file():
            return path
    return None


def infer_spatial_mode(
    *,
    icon_name: str = "",
    form_factor: str = "",
    node_name: str = "",
    channels: int = 2,
) -> SpatialMode:
    """Best-effort Auto mode from PipeWire/PulseAudio device metadata.

    A genuine 6/8-channel sink gets the discrete path: the eight virtual feeds
    are mapped to real physical channels instead of being collapsed to stereo.
    Headphone/headset metadata then wins for stereo devices; HDMI, speaker
    metadata and the analog laptop output use the speaker virtualiser.  Unknown
    stereo devices default to binaural because that is the only mode that can
    actually localise sound; the UI always exposes an override.
    """
    if channels >= 6:
        return SpatialMode.DISCRETE
    haystack = " ".join((icon_name, form_factor, node_name)).casefold()
    if any(word in haystack for word in ("headphone", "headset", "head-mounted", "earphone")):
        return SpatialMode.BINAURAL
    if "hdmi" in haystack or "displayport" in haystack:
        return SpatialMode.SPEAKER
    if any(word in haystack for word in ("speaker", "audio-card-analog", "builtin")):
        return SpatialMode.SPEAKER
    if channels >= 4:
        return SpatialMode.SPEAKER
    return SpatialMode.BINAURAL


def limiter_available(roots: tuple[Path, ...] | None = None) -> bool:
    """Whether the SWH look-ahead limiter is installed (never guesses).

    ``roots`` is injectable for tests; production uses the standard LADSPA
    search locations.
    """
    search = roots or (
        Path("/usr/lib/ladspa"),
        Path("/usr/local/lib/ladspa"),
        Path("/usr/lib/x86_64-linux-gnu/ladspa"),
    )
    return any(
        (root / "fast_lookahead_limiter_1913.so").is_file() for root in search
    )


def room_ir_path(state_dir: Path | str, spatial: SpatialSpec, sample_rate: int) -> Path:
    """Stable cache path for the room response (does not create it)."""
    payload = {
        "version": _ROOM_IR_VERSION,
        "room": spatial.room.value,
        "params": spatial.room_params(),
        "sample_rate": int(sample_rate),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(blob).hexdigest()[:12]
    safe_room = re.sub(r"[^a-z0-9]+", "-", spatial.room.value.lower()).strip("-")
    return Path(state_dir) / "irs" / f"room-{safe_room}-{digest}.wav"


def ensure_room_ir(
    state_dir: Path | str, spatial: SpatialSpec, sample_rate: int
) -> Path:
    """Generate (once) and return the stereo room response file."""
    if spatial.room_ir:
        path = Path(spatial.room_ir)
        if path.is_file():
            return path
    path = room_ir_path(state_dir, spatial, sample_rate)
    if path.is_file():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    params = spatial.room_params()
    from sonicfx.dsp.irs import write_room_ir

    # scipy's WAV writer infers the container from the extension; keep a
    # .wav suffix on the temporary file so the atomic replace is valid.
    tmp = path.with_name(path.name + ".tmp.wav")
    try:
        write_room_ir(
            tmp,
            sample_rate,
            rt60_s=float(params["rt60_s"]),
            size_norm=float(params["size_norm"]),
            damping_norm=float(params["damping_norm"]),
            predelay_ms=float(params["predelay_ms"]),
            wet_gain=float(params["wet_gain"]),
            spread_norm=float(params["spread_norm"]),
            seed=int(params["seed"]),
        )
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path
