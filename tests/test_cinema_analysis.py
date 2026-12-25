"""Virtual Cinema truth model and visualiser analysis tests (no audio I/O)."""
from __future__ import annotations

import numpy as np
import pytest

from sonicfx.dsp.cinema import (
    CHANNEL_ANGLES,
    CHANNEL_LABELS,
    CinemaAnalyzer,
    CinemaConfig,
    CinemaSnapshot,
    channel_index_map,
)
from sonicfx.dsp import cinema as cinema_module


def _block(frames: int = 2_048, channels: int = 8) -> np.ndarray:
    return np.zeros((frames, channels), dtype=np.float64)


def test_display_order_and_physical_maps() -> None:
    assert CHANNEL_LABELS == ("FL", "FR", "C", "LFE", "SL", "SR", "RL", "RR")
    assert len(CHANNEL_ANGLES) == 8
    assert channel_index_map(8) == (0, 1, 2, 3, 6, 7, 4, 5)
    # 5.1 has no separate side pair: SL/SR are honestly unmapped, RL/RR map
    # to the real physical rear channels.
    assert channel_index_map(6) == (0, 1, 2, 3, None, None, 4, 5)
    assert channel_index_map(2) == (None,) * 8


def test_idle_snapshot_is_bounded_and_honest() -> None:
    snapshot = CinemaSnapshot.idle(8)
    assert snapshot.source == "idle"
    assert snapshot.device_channels == 8
    assert len(snapshot.activities) == 8
    assert all(value == 0.0 for value in snapshot.activities)
    assert all(snapshot.mapped)
    assert snapshot.silent is True
    assert snapshot.estimated is False
    assert snapshot.spectrum.shape == (64,)
    assert snapshot.waveform.shape == (64,)

    # An idle 5.1 stage must not draw mapped side indicators.
    idle51 = CinemaSnapshot.idle(6)
    assert idle51.mapped == (True, True, True, True, False, False, True, True)
    assert all(CinemaSnapshot.idle(2).mapped)


def test_discrete_51_does_not_invent_side_activity() -> None:
    analyzer = CinemaAnalyzer(device_channels=6)
    block = _block(channels=6)
    block[:, 4] = 0.5  # physical RL
    block[:, 5] = 0.25  # physical RR

    snapshot = analyzer.process(block)

    assert snapshot.source == "discrete"
    assert snapshot.mapped == (True, True, True, True, False, False, True, True)
    assert snapshot.activities[4] == 0.0  # SL
    assert snapshot.activities[5] == 0.0  # SR
    assert snapshot.activities[6] > snapshot.activities[7] > 0.0  # RL/RR


def test_discrete_71_maps_side_and_rear_without_swapping() -> None:
    analyzer = CinemaAnalyzer(device_channels=8)
    block = _block(channels=8)
    block[:, 6] = 0.8  # physical SL
    block[:, 4] = 0.2  # physical RL
    block[:, 3] = 0.6  # physical LFE

    snapshot = analyzer.process(block)

    assert snapshot.source == "discrete"
    assert snapshot.activities[4] > snapshot.activities[6] > 0.0  # SL > RL
    assert snapshot.activities[3] > 0.0  # LFE
    assert snapshot.activities[0] == 0.0


def test_stereo_output_is_labelled_an_estimate() -> None:
    analyzer = CinemaAnalyzer(device_channels=2)
    frames = 4_096
    t = np.arange(frames, dtype=np.float64) / 48_000.0
    left = 0.5 * np.sin(2.0 * np.pi * 440.0 * t)
    right = 0.5 * np.sin(2.0 * np.pi * 660.0 * t)
    block = np.stack((left, right), axis=1)

    snapshot = analyzer.process(block)

    assert snapshot.estimated is True
    assert snapshot.source == "stereo-estimate"
    assert all(snapshot.mapped)
    assert max(snapshot.activities) > 0.0
    assert snapshot.activities[2] >= 0.0  # centre is a bounded estimate
    assert snapshot.direction[1] >= 0.0  # front-facing bias for correlated music


def test_direction_ignores_lfe_and_reports_spread() -> None:
    silent = (0.0,) * 8
    (x, y), spread = cinema_module._direction(silent)
    assert (x, y) == (0.0, 0.0)
    assert spread == 0.0

    # A hard-left side feed dominates the vector and leaves it close to 1.
    activities = list(silent)
    activities[4] = 1.0  # SL, -90°
    activities[3] = 1.0  # LFE must not pull the vector
    (x, y), spread = cinema_module._direction(tuple(activities))
    assert x < -0.9
    assert abs(y) < 0.3
    assert spread < 0.2


def test_silence_resets_activity_and_reports_silent() -> None:
    analyzer = CinemaAnalyzer(device_channels=8)
    loud = _block(channels=8)
    loud[:] = 0.5
    assert max(analyzer.process(loud).activities) > 0.0

    silent = None
    for _ in range(80):
        silent = analyzer.process(_block(channels=8))
    assert silent is not None
    assert silent.silent is True
    assert max(silent.activities) < 1e-5


def test_clipping_is_reported_without_boosting_the_estimate() -> None:
    analyzer = CinemaAnalyzer(device_channels=2)
    block = _block(channels=2)
    block[:] = 1.5
    snapshot = analyzer.process(block)
    assert snapshot.clipped is True
    assert max(snapshot.activities) <= 1.0


def test_zero_length_block_resets() -> None:
    analyzer = CinemaAnalyzer(device_channels=8)
    loud = _block(channels=8)
    loud[:] = 0.5
    analyzer.process(loud)
    snapshot = analyzer.process(np.empty((0, 8)))
    assert snapshot.silent is True
    assert max(snapshot.activities) == 0.0


def test_config_validation() -> None:
    with pytest.raises(ValueError, match="sample_rate"):
        CinemaConfig(sample_rate=1_000)
    with pytest.raises(ValueError, match="fft_size"):
        CinemaConfig(fft_size=64)
    with pytest.raises(ValueError, match="floor"):
        CinemaConfig(floor_db=-1.0)
    with pytest.raises(ValueError, match="LFE"):
        CinemaConfig(lfe_low_hz=100.0, lfe_high_hz=20.0)
