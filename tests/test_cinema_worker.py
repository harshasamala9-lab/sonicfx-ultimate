"""CinemaWorker capture-loop tests with fake monitor taps (no parec)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402

from sonicfx.pipewire.tap import TapError  # noqa: E402
from sonicfx.ui.cinema import CinemaTap, CinemaWorker  # noqa: E402


class FakeTap:
    instances: list[FakeTap] = []

    def __init__(self, target: str, *, channels: int = 2) -> None:
        self.target = target
        self.channels = channels
        self.started = 0
        self.stopped = 0
        self.reads = 0
        FakeTap.instances.append(self)

    def start(self) -> None:
        self.started += 1

    def read_frames(self, timeout: float = 0.15):
        self.reads += 1
        if self.reads > 2:
            return None
        frames = np.zeros((2_048, self.channels), dtype=np.float64)
        if self.channels >= 8:
            frames[:, 6] = 0.5  # physical SL
        elif self.channels == 2:
            frames[:, 0] = 0.5
            frames[:, 1] = 0.5
        else:
            frames[:, 4] = 0.5
        return frames

    def stop(self) -> None:
        self.stopped += 1


def test_worker_analyzes_a_discrete_eight_channel_monitor(qtbot) -> None:
    FakeTap.instances = []
    spec = CinemaTap("alsa_output.receiver.monitor", 8)
    worker = CinemaWorker(lambda: spec, tap_factory=FakeTap)
    seen = []
    worker.snapshot.connect(seen.append)
    worker.start()
    try:
        qtbot.waitUntil(lambda: len(seen) >= 1, timeout=3_000)
    finally:
        worker.stop()
        assert worker.wait(3_000)
    assert seen[0].source == "discrete"
    assert seen[0].device_channels == 8
    assert seen[0].activities[4] > 0.0  # SL is measured at display index 4
    assert seen[0].mapped[4] is True
    assert FakeTap.instances[0].channels == 8
    assert FakeTap.instances[0].stopped >= 1


def test_worker_estimates_from_a_stereo_monitor(qtbot) -> None:
    FakeTap.instances = []
    spec = CinemaTap("alsa_output.headphones.monitor", 2)
    worker = CinemaWorker(lambda: spec, tap_factory=FakeTap)
    seen = []
    worker.snapshot.connect(seen.append)
    worker.start()
    try:
        qtbot.waitUntil(lambda: len(seen) >= 1, timeout=3_000)
    finally:
        worker.stop()
        assert worker.wait(3_000)
    assert seen[0].source == "stereo-estimate"
    assert seen[0].device_channels == 2
    assert max(seen[0].activities) > 0.0


def test_worker_reports_unavailable_taps_as_idle(qtbot) -> None:
    def fail(_target: str, *, channels: int = 2):
        raise TapError("no monitor source")

    spec = CinemaTap("alsa_output.gone.monitor", 2)
    worker = CinemaWorker(lambda: spec, tap_factory=fail)
    seen = []
    worker.snapshot.connect(seen.append)
    worker.start()
    try:
        qtbot.waitUntil(lambda: len(seen) >= 1, timeout=3_000)
    finally:
        worker.stop()
        assert worker.wait(3_000)
    assert seen[0].source == "idle"
    assert seen[0].device_channels == 2
    assert seen[0].silent is True


def test_worker_stops_when_no_target_is_available(qtbot) -> None:
    worker = CinemaWorker(lambda: None, tap_factory=FakeTap)
    seen = []
    worker.snapshot.connect(seen.append)
    worker.start()
    worker.stop()
    assert worker.wait(3_000)
    qtbot.waitUntil(lambda: len(seen) >= 1, timeout=3_000)
    assert seen[-1].source == "idle"
