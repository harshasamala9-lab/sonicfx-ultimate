"""Audio-reactive analysis for the Virtual Cinema 7.1 visualiser.

This module is **observation only**.  It consumes the read-only monitor copy of
the active output produced by :mod:`sonicfx.pipewire.tap`; it never runs inside
the PipeWire audio thread and never changes the rendered graph.

Two truthfulness levels are reported explicitly:

``discrete``
    The physical device exposes 6 or 8 channels.  Each visualised channel is a
    real RMS measurement of that physical channel from the monitor.  A 5.1
    device has no separate side pair, so the two side indicators are marked
    unmapped instead of inventing activity.

``stereo-estimate``
    The device is stereo, so the eight virtual feeds have already been collapsed
    by the HRTF/transaural renderer.  Their individual levels cannot be measured
    from the two output channels.  The values are a bounded *estimate* derived
    from mid/side energy, stereo correlation and side-signal coherence.  They
    drive the visualiser honestly, but they are not channel meters.

The eight visualised feeds are always in display order
``FL, FR, C, LFE, SL, SR, RL, RR``.  LFE is non-directional and is excluded
from the dominant-direction vector.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.signal import butter, sosfilt

from sonicfx.dsp.analysis import AnalysisConfig, AudioAnalyzer, AnalysisSnapshot

__all__ = [
    "CHANNEL_ANGLES",
    "CHANNEL_LABELS",
    "CinemaAnalyzer",
    "CinemaConfig",
    "CinemaSnapshot",
    "channel_index_map",
]

#: Display order used by the visualiser and the UI channel indicators.
CHANNEL_LABELS: tuple[str, ...] = (
    "FL", "FR", "C", "LFE", "SL", "SR", "RL", "RR",
)

#: Speaker azimuths in degrees for the dominant-direction vector (front = 0,
#: positive = right).  LFE is non-directional; its angle is unused.
CHANNEL_ANGLES: tuple[float, ...] = (
    -30.0, 30.0, 0.0, 0.0, -90.0, 90.0, -150.0, 150.0,
)

_LFE_INDEX = 3
_DIRECTIONAL = (0, 1, 2, 4, 5, 6, 7)

#: PipeWire's standard physical order → display indices.
_MAP_71 = (0, 1, 2, 3, 6, 7, 4, 5)
# 5.1 has no separate side pair: the upmixer folds side into rear, so the
# side indicators stay unmapped and the rear pair maps to physical RL/RR.
_MAP_51 = (0, 1, 2, 3, None, None, 4, 5)


def channel_index_map(device_channels: int) -> tuple[int | None, ...]:
    """Map display channels to physical monitor indices for a device.

    ``None`` means the physical device has no such channel (5.1 has no
    separate side pair).  Unknown counts fall back to a stereo estimate by the
    caller, never to a fabricated mapping.
    """
    if device_channels >= 8:
        return _MAP_71
    if device_channels == 6:
        return _MAP_51
    return (None,) * len(CHANNEL_LABELS)


@dataclass(frozen=True)
class CinemaConfig:
    """Analysis tuning; all buffers are fixed at construction."""

    sample_rate: int = 48_000
    fft_size: int = 1024
    bins: int = 64
    envelope: int = 64
    attack: float = 0.45
    release: float = 0.16
    floor_db: float = -60.0
    lfe_low_hz: float = 25.0
    lfe_high_hz: float = 90.0

    def __post_init__(self) -> None:
        if self.sample_rate < 8_000:
            raise ValueError("sample_rate is too low for cinema analysis")
        if not (256 <= self.fft_size <= 8192):
            raise ValueError("fft_size must be between 256 and 8192")
        if not (8 <= self.bins <= 256):
            raise ValueError("bins must be between 8 and 256")
        if not (8 <= self.envelope <= 256):
            raise ValueError("envelope must be between 8 and 256")
        for name in ("attack", "release"):
            value = getattr(self, name)
            if not 0.01 <= value <= 1.0:
                raise ValueError(f"{name} must be in [0.01, 1]")
        if not (-90.0 <= self.floor_db <= -3.0):
            raise ValueError("floor_db must be in [-90, -3]")
        if not (0.0 < self.lfe_low_hz < self.lfe_high_hz < self.sample_rate / 2):
            raise ValueError("invalid LFE band")


@dataclass(frozen=True)
class CinemaSnapshot:
    """One bounded, immutable visualiser frame.

    ``activities``, ``direction`` and ``spread`` are always derived from the
    current output.  ``source`` says how: ``"discrete"`` values are true channel
    measurements, ``"stereo-estimate"`` values are inferred from the processed
    stereo render.
    """

    seq: int
    source: str
    activities: tuple[float, ...]
    mapped: tuple[bool, ...]
    direction: tuple[float, float]
    spread: float
    level: tuple[float, float]
    bands: tuple[float, float, float]
    spectrum: np.ndarray
    waveform: np.ndarray
    transient: float
    correlation: float
    silent: bool
    clipped: bool
    device_channels: int

    @staticmethod
    def idle(device_channels: int = 2) -> CinemaSnapshot:
        zeros = np.zeros(64, dtype=np.float32)
        channels = int(device_channels)
        if channels >= 6:
            # No capture yet, but the physical layout is still known: a 5.1
            # device genuinely has no separate side pair.
            mapped = tuple(
                index is not None for index in channel_index_map(channels)
            )
        else:
            # Virtual feeds on a stereo renderer are all displayed, even while
            # the tap is unavailable; their activity is zero, not invented.
            mapped = (True,) * len(CHANNEL_LABELS)
        return CinemaSnapshot(
            seq=0,
            source="idle",
            activities=(0.0,) * len(CHANNEL_LABELS),
            mapped=mapped,
            direction=(0.0, 0.0),
            spread=0.0,
            level=(0.0, 0.0),
            bands=(0.0, 0.0, 0.0),
            spectrum=zeros.copy(),
            waveform=zeros.copy(),
            transient=0.0,
            correlation=0.0,
            silent=True,
            clipped=False,
            device_channels=int(device_channels),
        )

    @property
    def estimated(self) -> bool:
        return self.source == "stereo-estimate"


class CinemaAnalyzer:
    """Bounded visual analysis for the Virtual Cinema stage.

    ``device_channels`` is the channel count of the *monitor being captured*.
    Pass 6/8 only when the graph really produced that many physical channels;
    pass 2 for binaural/speaker output.
    """

    def __init__(
        self,
        config: CinemaConfig | None = None,
        *,
        device_channels: int = 2,
    ) -> None:
        cfg = config or CinemaConfig()
        self.cfg = cfg
        self.device_channels = int(device_channels)
        self._analyzer = AudioAnalyzer(
            AnalysisConfig(
                fft_size=cfg.fft_size,
                sample_rate=cfg.sample_rate,
                bins=cfg.bins,
                envelope=cfg.envelope,
            )
        )
        self._index_map = channel_index_map(self.device_channels)
        self._mapped = tuple(index is not None for index in self._index_map)
        self._activity = np.zeros(len(CHANNEL_LABELS), dtype=np.float64)
        self._seq = 0
        sos = butter(
            2,
            [cfg.lfe_low_hz, cfg.lfe_high_hz],
            btype="bandpass",
            fs=cfg.sample_rate,
            output="sos",
        )
        self._lfe_sos = sos
        self._lfe_zi = np.zeros((sos.shape[0], 2), dtype=np.float64)

    # -- public ------------------------------------------------------------
    def reset(self) -> None:
        self._analyzer.reset()
        self._activity.fill(0.0)
        self._lfe_zi.fill(0.0)
        self._seq = 0

    def process(self, samples: np.ndarray) -> CinemaSnapshot:
        """Analyze one interleaved ``(frames, channels)`` monitor block."""
        if samples.ndim != 2 or samples.shape[0] == 0 or samples.shape[1] < 1:
            self.reset()
            return self._snapshot()
        block = samples.astype(np.float64, copy=False)
        if block.shape[1] == 1:
            block = np.repeat(block, 2, axis=1)
        if self._index_map[0] is not None and block.shape[1] >= 6:
            target = self._discrete_activities(block)
            analysis_block = _downmix(block)
            source = "discrete"
        else:
            target, analysis_block = self._estimate_stereo(block)
            source = "stereo-estimate"

        self._smooth(target)
        self._seq += 1
        analysis = self._analyzer.process(analysis_block)
        return self._snapshot(source=source, analysis=analysis, block=block)

    # -- per-device measurement -------------------------------------------
    def _discrete_activities(self, block: np.ndarray) -> np.ndarray:
        target = np.zeros(len(CHANNEL_LABELS), dtype=np.float64)
        for display, physical in enumerate(self._index_map):
            if physical is None or physical >= block.shape[1]:
                continue
            target[display] = _activity_from_rms(
                _rms(block[:, physical]), self.cfg.floor_db
            )
        return target

    # -- stereo estimate ---------------------------------------------------
    def _estimate_stereo(
        self, block: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        left = block[:, 0]
        right = block[:, 1] if block.shape[1] > 1 else block[:, 0]
        analysis_block = np.stack((left, right), axis=1)
        mid = 0.5 * (left + right)
        side = 0.5 * (left - right)

        rms_l = _rms(left)
        rms_r = _rms(right)
        rms_mid = _rms(mid)
        correlation = _correlation(left, right)

        # A correlated mid signal is the centre/dialogue cue.  The exponent
        # keeps uncorrelated stereo from being reported as a hard centre.
        centre = rms_mid * max(0.0, correlation) ** 1.25 * 1.45
        front_l = max(0.0, rms_l - 0.70 * centre)
        front_r = max(0.0, rms_r - 0.70 * centre)

        # Side energy is antisymmetric: positive side is left-dominant.
        side_l = _rms(np.maximum(side, 0.0))
        side_r = _rms(np.maximum(-side, 0.0))
        coherence = _side_coherence(side)
        rear_share = float(np.clip(0.15 + 0.55 * (1.0 - coherence), 0.15, 0.70))
        side_share = 1.0 - rear_share

        lfe = self._lfe_rms(mid)

        activity = np.zeros(len(CHANNEL_LABELS), dtype=np.float64)
        activity[0] = _activity_from_rms(front_l, self.cfg.floor_db)
        activity[1] = _activity_from_rms(front_r, self.cfg.floor_db)
        activity[2] = _activity_from_rms(centre * 1.15, self.cfg.floor_db)
        activity[_LFE_INDEX] = _activity_from_rms(lfe * 1.20, self.cfg.floor_db)
        # The side signal is half the difference, so compensate before mapping
        # it back to a display level.  This is still an estimate, not a meter.
        side_gain = 2.0
        activity[4] = _activity_from_rms(side_l * side_gain * side_share, self.cfg.floor_db)
        activity[5] = _activity_from_rms(side_r * side_gain * side_share, self.cfg.floor_db)
        activity[6] = _activity_from_rms(side_l * side_gain * rear_share, self.cfg.floor_db)
        activity[7] = _activity_from_rms(side_r * side_gain * rear_share, self.cfg.floor_db)
        return activity, analysis_block

    def _lfe_rms(self, mid: np.ndarray) -> float:
        filtered, self._lfe_zi = sosfilt(
            self._lfe_sos, mid, zi=self._lfe_zi
        )
        return _rms(filtered)

    # -- smoothing / snapshot ---------------------------------------------
    def _smooth(self, target: np.ndarray) -> None:
        rising = target > self._activity
        factor = np.where(rising, self.cfg.attack, self.cfg.release)
        self._activity += factor * (target - self._activity)
        self._activity = np.clip(self._activity, 0.0, 1.0)

    def _snapshot(
        self,
        *,
        source: str = "idle",
        analysis: AnalysisSnapshot | None = None,
        block: np.ndarray | None = None,
    ) -> CinemaSnapshot:
        analysis = analysis or self._analyzer.process(
            np.zeros((1, 2), dtype=np.float32)
        )
        activities = tuple(float(value) for value in self._activity)
        direction, spread = _direction(activities)
        # A stereo monitor has no per-feed channels to map: all eight values
        # are bounded estimates of what the HRTF/transaural renderer did.  Only
        # a discrete monitor may mark indicators unmapped.
        mapped = self._mapped if source == "discrete" else (True,) * len(CHANNEL_LABELS)
        if block is not None and block.size:
            peak = float(np.max(np.abs(block)))
            clipped = peak >= 0.999
        else:
            clipped = analysis.clipped
        return CinemaSnapshot(
            seq=self._seq,
            source=source,
            activities=activities,
            mapped=mapped,
            direction=direction,
            spread=spread,
            level=analysis.level,
            bands=analysis.bands,
            spectrum=analysis.bins.copy(),
            waveform=analysis.waveform.copy(),
            transient=analysis.transient,
            correlation=analysis.correlation,
            silent=analysis.silent and max(activities, default=0.0) < 0.01,
            clipped=bool(clipped),
            device_channels=self.device_channels,
        )


# -- pure helpers ------------------------------------------------------------
def _rms(values: np.ndarray) -> float:
    if values.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(values))))


def _activity_from_rms(rms: float, floor_db: float) -> float:
    if rms <= 0.0:
        return 0.0
    db = 20.0 * math.log10(rms)
    return float(np.clip((db - floor_db) / (-floor_db), 0.0, 1.0))


def _correlation(left: np.ndarray, right: np.ndarray) -> float:
    if left.size < 2:
        return 0.0
    a = left - float(np.mean(left))
    b = right - float(np.mean(right))
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom <= 1e-12:
        return 0.0
    return float(np.clip(np.dot(a, b) / denom, -1.0, 1.0))


def _side_coherence(side: np.ndarray) -> float:
    """Coherence of the side signal with itself one sample later.

    Smooth/low-frequency lateral content stays coherent (side image); noisy or
    decorrelated content is treated as rear/ambient energy.  This is a
    deliberately simple, bounded cue for the estimate.
    """
    if side.size < 4:
        return 0.0
    if _rms(side) <= 1e-9:
        return 0.0
    coherence = _correlation(side[:-1], side[1:])
    return float(np.clip(coherence, 0.0, 1.0))


def _direction(activities: tuple[float, ...]) -> tuple[tuple[float, float], float]:
    weights = np.array(
        [activities[index] ** 2 for index in _DIRECTIONAL], dtype=np.float64
    )
    total = float(weights.sum())
    if total <= 1e-9:
        return (0.0, 0.0), 0.0
    x = 0.0
    y = 0.0
    for weight, display in zip(weights, _DIRECTIONAL, strict=True):
        angle = math.radians(CHANNEL_ANGLES[display])
        x += weight * math.sin(angle)
        y += weight * math.cos(angle)
    x /= total
    y /= total
    magnitude = math.hypot(x, y)
    if magnitude > 1.0:
        x /= magnitude
        y /= magnitude
        magnitude = 1.0
    return (x, y), float(np.clip(1.0 - magnitude, 0.0, 1.0))


def _downmix(block: np.ndarray) -> np.ndarray:
    """Bounded stereo fold of a 5.1/7.1 monitor block for the shared analyser."""
    channels = block.shape[1]
    left = block[:, 0].copy()
    right = block[:, 1].copy()
    if channels >= 3:
        left += 0.707 * block[:, 2]
        right += 0.707 * block[:, 2]
    if channels >= 6:
        left += 0.500 * block[:, 4]
        right += 0.500 * block[:, 5]
    if channels >= 8:
        left += 0.500 * block[:, 6]
        right += 0.500 * block[:, 7]
    out = np.stack((left, right), axis=1) * 0.5
    return np.clip(out, -4.0, 4.0)
