"""Live PipeWire integration test (opt-in).

Run explicitly on a real session::

    SONICFX_LIVE=1 uv run --no-sync pytest tests/test_pipewire_live.py -v

Proves the Stage 3 path end-to-end at the session level: node publication into
the main registry, generation-marked readiness, supervised restart and a clean
stop that leaves no process behind.
"""
from __future__ import annotations

import os

import pytest

from sonicfx.dsp.filters import BiquadBand, FilterKind
from sonicfx.pipewire.chain import ChainSpec
from sonicfx.pipewire.daemon import ChainDaemon
from sonicfx.pipewire.spatial import (
    RoomSize,
    SpatialLayout,
    SpatialSpec,
    find_sofa_file,
    limiter_available,
)
from sonicfx.profiles.presets import get_preset

pytestmark = pytest.mark.skipif(
    os.environ.get("SONICFX_LIVE") != "1",
    reason="live PipeWire test; set SONICFX_LIVE=1 to enable",
)


def _spec(gain_db: float) -> ChainSpec:
    return ChainSpec(
        bands=(BiquadBand(FilterKind.PEAKING, 1_000.0, gain_db, 1.0),),
        sink_name="sonicfx_live_sink",
        sink_description="SonicFX Live Test",
        playback_name="sonicfx_live_out",
        core_name="sonicfx-live-test",
    )


def test_publish_restart_and_stop(tmp_path) -> None:
    daemon = ChainDaemon(tmp_path, ready_timeout=6.0)
    try:
        first = daemon.start(_spec(3.0))
        assert first.running is True
        assert first.sink_name == "sonicfx_live_sink"
        assert first.pid is not None

        second, gap_ms = daemon.restart(_spec(6.0))
        assert second.running is True
        assert second.generation == first.generation + 1
        assert gap_ms < 6_000.0  # sanity bound; the real target is reported
    finally:
        daemon.stop()
    assert daemon.status().running is False


def test_full_theatre_height_graph_publishes_without_rejected_updates(tmp_path) -> None:
    if not find_sofa_file() or not limiter_available():
        pytest.skip("needs the SOFA and SWH plugins for the full theatre graph")
    daemon = ChainDaemon(tmp_path)
    spec = ChainSpec(
        bands=get_preset("cinema_theatre").bands,
        sink_name="sonicfx_theatre_test",
        playback_name="sonicfx_theatre_out",
        autoconnect=False,
        spatial=SpatialSpec(
            room=RoomSize.THEATRE, layout=SpatialLayout.HEIGHT_714,
            amount=0.9, width=0.85, bass_boost=0.7,
        ),
    )
    try:
        status = daemon.start(spec)
        assert status.running
        assert daemon._sink_present(spec.sink_name, status.generation)
        assert "invalid message" not in daemon.recent_log()
        assert "Invalid argument" not in daemon.recent_log()
    finally:
        daemon.stop()
