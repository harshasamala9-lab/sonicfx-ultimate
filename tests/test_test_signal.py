"""Generated Virtual Cinema probes and their external-player plumbing."""
from __future__ import annotations

import io
import os
import subprocess
import threading

import numpy as np
import pytest
from scipy.io import wavfile

from sonicfx.audio import monitor as monitor_module
from sonicfx.audio import test_signal as test_signal_module
from sonicfx.audio.test_signal import (
    PHYSICAL_CHANNELS_51,
    PHYSICAL_CHANNELS_71,
    TestSignalError as ProbeError,
    TestSignalPlayer as SignalPlayer,
    bass_probe,
    channel_probe,
    stereo_probe,
    write_probe,
)
from sonicfx.pipewire import wiring
from tests.monitor_fixtures import fake_hrtfs, write_master


def test_stereo_probe_is_deterministic_and_peak_safe() -> None:
    first = stereo_probe(48_000)
    second = stereo_probe(48_000)
    assert first.shape == second.shape
    assert first.shape[1] == 2
    assert first.dtype == np.float32
    assert np.array_equal(first, second)
    assert float(np.max(np.abs(first))) == pytest.approx(
        10.0 ** (-12.0 / 20.0), abs=1e-5
    )
    assert len(first) > 4 * 48_000


def test_stereo_probe_has_real_directional_segments() -> None:
    samples = stereo_probe(48_000)
    # The left walk is much stronger on the left, the right walk on the right.
    left_walk = samples[: int(0.60 * 48_000)]
    right_walk = samples[int(0.85 * 48_000) : int(1.40 * 48_000)]
    assert abs(float(np.max(np.abs(left_walk[:, 0])))) > 5 * abs(
        float(np.max(np.abs(left_walk[:, 1])))
    )
    assert abs(float(np.max(np.abs(right_walk[:, 1])))) > 5 * abs(
        float(np.max(np.abs(right_walk[:, 0])))
    )
    # The side cue remains anti-phase, but no longer includes broadband hiss.
    side = samples[int(2.5 * 48_000) : int(3.2 * 48_000)]
    assert np.array_equal(side[:, 0], -side[:, 1])
    power = np.abs(np.fft.rfft(side[:, 0] * np.hanning(len(side)))) ** 2
    hz = np.fft.rfftfreq(len(side), 1 / 48_000)
    assert power[hz > 1200].sum() < 1e-7 * power.sum()


def test_bass_probe_starts_audibly_and_excludes_treble(tmp_path) -> None:
    samples = bass_probe()
    assert np.array_equal(samples[:, 0], samples[:, 1])
    assert np.max(np.abs(samples[:4800])) == pytest.approx(10 ** (-12 / 20), abs=1e-5)
    assert np.max(np.abs(samples[[0, -1]])) == 0.0
    power = np.abs(np.fft.rfft(samples[:, 0])) ** 2
    hz = np.fft.rfftfreq(len(samples), 1 / 48_000)
    assert power[hz > 160].sum() < 1e-4 * power.sum()
    player = SignalPlayer(tmp_path)
    old = tmp_path / "virtual-cinema-2ch-48000.wav"
    old.write_bytes(b"obsolete probe")
    assert len({old, player.probe(2).path, player.probe(2, bass_only=True).path}) == 3


@pytest.mark.parametrize("channels", [6, 8])
def test_channel_probe_uses_one_real_channel_at_a_time(channels) -> None:
    samples = channel_probe(48_000, channels=channels)
    assert samples.shape[1] == channels
    assert float(np.max(np.abs(samples))) == pytest.approx(
        10.0 ** (-12.0 / 20.0), abs=1e-5
    )
    order = PHYSICAL_CHANNELS_71 if channels == 8 else PHYSICAL_CHANNELS_51
    # After the initial gap each tone lives in exactly one physical channel.
    starts = 0.20
    for index in range(len(order)):
        start = int((starts + index * 0.56) * 48_000)
        stop = start + int(0.30 * 48_000)
        active = np.max(np.abs(samples[start:stop]), axis=0)
        assert active[index] > 0.0
        others = np.delete(active, index)
        # The LFE sweep can leak a little into neighbours; every other channel
        # must still be silent for the discrete mapping to be meaningful.
        assert float(np.max(others)) < 1e-6


def test_channel_probe_rejects_unsupported_counts() -> None:
    with pytest.raises(ValueError, match="6 or 8"):
        channel_probe(channels=4)


def test_write_probe_is_16_bit_pcm(tmp_path) -> None:
    path = write_probe(tmp_path / "probe.wav", stereo_probe(22_050), 22_050)
    rate, data = wavfile.read(path)
    assert rate == 22_050
    assert data.dtype == np.int16
    assert data.ndim == 2 and data.shape[1] == 2
    assert not (tmp_path / "probe.tmp.wav").exists()
    assert not list(tmp_path.glob("*.tmp*"))


def test_probe_is_cached_and_named_by_channel_count(tmp_path) -> None:
    player = SignalPlayer(tmp_path, sample_rate=22_050)
    first = player.probe(8)
    second = player.probe(8)
    assert first.path == second.path
    assert first.path.is_file()
    assert first.channels == 8
    assert first.order == PHYSICAL_CHANNELS_71
    assert player.probe(6).channels == 6
    # A stereo device never receives an eight-channel file.
    assert player.probe(3).channels == 2


class FakeProcess:
    def __init__(self, args) -> None:
        self.args = args
        self.returncode = None
        self.stderr = io.BytesIO()
        self.terminated = 0
        self.killed = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode or 0

    def terminate(self) -> None:
        self.terminated += 1
        self.returncode = 0

    def kill(self) -> None:
        self.killed += 1
        self.returncode = -9


def test_player_uses_pw_play_target(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        test_signal_module.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    proc = FakeProcess(None)
    calls = []

    def fake_popen(args, **kwargs):
        calls.append((args, kwargs))
        return proc

    monkeypatch.setattr(test_signal_module.subprocess, "Popen", fake_popen)
    player = SignalPlayer(tmp_path, sample_rate=8_000)
    probe = player.play("alsa_output.test", channels=2)

    assert calls[0][0][:3] == ["pw-play", "--target", "alsa_output.test"]
    assert calls[0][0][-1] == str(probe.path)
    assert calls[0][1]["stdout"] is subprocess.DEVNULL
    assert player.running is True

    proc.returncode = 0
    assert player.poll() == 0
    assert player.running is False


def test_player_uses_paplay_device(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        test_signal_module.shutil,
        "which",
        lambda name: "/usr/bin/paplay" if name == "paplay" else None,
    )
    calls = []

    def fake_popen(args, **kwargs):
        calls.append(args)
        return FakeProcess(args)

    monkeypatch.setattr(test_signal_module.subprocess, "Popen", fake_popen)
    player = SignalPlayer(tmp_path, sample_rate=8_000, player="paplay")
    probe = player.play("alsa_output.test", channels=6)
    assert calls[0] == ["paplay", "--device=alsa_output.test", str(probe.path)]
    player.stop()


def test_player_requires_a_sink_and_an_installed_player(
    monkeypatch, tmp_path
) -> None:
    player = SignalPlayer(tmp_path)
    with pytest.raises(ProbeError, match="no output device"):
        player.play("", channels=2)

    monkeypatch.setattr(test_signal_module.shutil, "which", lambda _name: None)
    with pytest.raises(ProbeError, match="neither pw-play nor paplay"):
        player.play("alsa_output.test", channels=2)


def test_player_stop_is_safe_and_terminates() -> None:
    player = SignalPlayer()
    player.stop()  # no process: never raises
    proc = FakeProcess([])
    player._proc = proc
    player.stop()
    assert proc.terminated == 1
    assert player.running is False


@pytest.mark.parametrize(("device_gain", "stream_gain"), [(0.4, 1.0), (1.0, 1.0), (1.6, 0.625)])
def test_play_monitor_pins_cached_derived_monitor_to_stereo_output(
    monkeypatch, tmp_path, device_gain, stream_gain
) -> None:
    master = write_master(
        tmp_path / "master.wav",
        frames=2048,
        signals={"FL": np.sin(np.arange(2048) * 2.0 * np.pi * 1000.0 / 48_000) * 0.2},
    )
    cached = tmp_path / "monitor.wav"
    monitor_module.render_monitor(master, cached, hrtfs=fake_hrtfs())
    sink = wiring.SinkInfo(
        "bluez_output.headphones", 11, "AirPods", stereo_pair=True, output_gain=device_gain
    )

    player = SignalPlayer(tmp_path / "probes")
    launched = []
    monkeypatch.setattr(
        player, "_start", lambda cmd, args, **kw: launched.append((cmd, args))
    )
    monkeypatch.setattr(test_signal_module, "soundtrack_path", lambda: master)
    monkeypatch.setattr(monitor_module, "monitor_path", lambda: cached)
    monkeypatch.setattr(wiring, "list_sinks", lambda: [sink])

    assert player.play_monitor(sink.name, sink.serial) == cached
    [(cmd, args)] = launched
    assert cmd == "pw-play"
    assert args[args.index("--target") + 1] == "11"
    assert args[args.index("--channels") + 1] == "2"
    assert args[args.index("--channel-map") + 1] == "FL,FR"
    assert float(args[args.index("--volume") + 1]) == pytest.approx(stream_gain)
    assert args[-1] == str(cached)
    props = args[args.index("--properties") + 1]
    for key in (
        "stream.dont-remix",
        "channelmix.disable",
        "node.dont-fallback",
        "node.dont-reconnect",
    ):
        assert key + " = true" in props


def test_play_monitor_refuses_missing_stale_and_incompatible_outputs(
    monkeypatch, tmp_path
) -> None:
    master = write_master(tmp_path / "master.wav", frames=1024)
    cached = tmp_path / "monitor.wav"
    monitor_module.render_monitor(master, cached, hrtfs=fake_hrtfs())
    stereo = wiring.SinkInfo("bluez_output.headphones", 11, "AirPods", stereo_pair=True)

    player = SignalPlayer(tmp_path / "probes")
    launched = []
    monkeypatch.setattr(
        player, "_start", lambda cmd, args, **kw: launched.append((cmd, args))
    )
    monkeypatch.setattr(test_signal_module, "soundtrack_path", lambda: master)
    monkeypatch.setattr(monitor_module, "monitor_path", lambda: cached)
    monkeypatch.setattr(wiring, "list_sinks", lambda: [stereo])

    # Missing monitor render: the controller prepares it asynchronously first.
    monkeypatch.setattr(monitor_module, "monitor_path", lambda: tmp_path / "none.wav")
    with pytest.raises(ProbeError, match="not prepared"):
        player.play_monitor(stereo.name, stereo.serial)
    monkeypatch.setattr(monitor_module, "monitor_path", lambda: cached)

    # Stale monitor (master newer than render).
    stale = tmp_path / "stale.wav"
    stale.write_bytes(cached.read_bytes())
    monitor_now = master.stat().st_mtime_ns - 10_000_000_000
    os.utime(stale, ns=(monitor_now, monitor_now))
    monkeypatch.setattr(monitor_module, "monitor_path", lambda: stale)
    with pytest.raises(ProbeError, match="not prepared"):
        player.play_monitor(stereo.name, stereo.serial)
    monkeypatch.setattr(monitor_module, "monitor_path", lambda: cached)

    # Wrong serial, non-2-channel, 12-port print and virtual sinks are refused.
    wrong_serial = wiring.SinkInfo(
        "alsa_output.avr", 12, "AVR", channels=12, discrete_714=True
    )
    wrong_channels = wiring.SinkInfo("alsa_output.avr", 11, "AVR", channels=6)
    for item, serial in (
        (stereo, 999),
        (wrong_serial, wrong_serial.serial),
        (wrong_channels, wrong_channels.serial),
        (wiring.SinkInfo("alsa_output.unmapped", 11, "Unmapped", channels=2), 11),
        (wiring.SinkInfo("easyeffects_sink", 11, "EasyEffects", channels=2), 11),
    ):
        monkeypatch.setattr(wiring, "list_sinks", lambda item=item: [item])
        with pytest.raises(ProbeError, match="two-channel physical output"):
            player.play_monitor(item.name, serial)

    # Invalid or missing master prints are rejected before touching the output.
    monkeypatch.setattr(wiring, "list_sinks", lambda: [stereo])
    monkeypatch.setattr(test_signal_module, "soundtrack_path", lambda: None)
    with pytest.raises(ProbeError, match="not installed"):
        player.play_monitor(stereo.name, stereo.serial)
    bad_master = tmp_path / "bad.wav"
    wavfile.write(bad_master, 48_000, np.zeros((20, 2), dtype=np.int16))
    monkeypatch.setattr(test_signal_module, "soundtrack_path", lambda: bad_master)
    with pytest.raises(ProbeError, match="12-channel 7.1.4"):
        player.play_monitor(stereo.name, stereo.serial)
    assert not launched


class _CountingPath:
    """Delegate to a real Path while counting read-ahead block reads."""

    def __init__(self, path) -> None:
        self._path = path
        self.reads = 0
        self.bytes_read = 0

    def open(self, *args, **kwargs):
        owner = self
        handle = self._path.open(*args, **kwargs)

        class _Reader:
            def __enter__(self):
                return self

            def __exit__(self, *_exc) -> None:
                handle.close()

            def readinto(self, buffer):
                count = handle.readinto(buffer)
                if count:
                    owner.reads += 1
                    owner.bytes_read += count
                return count

            def tell(self) -> int:
                return handle.tell()

        return _Reader()


class _CancelAfterPacing:
    def __init__(self) -> None:
        self.waits: list[float] = []
        self.cancelled = False

    def is_set(self) -> bool:
        return self.cancelled

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        self.cancelled = True
        return True


def test_read_ahead_paces_after_lead_and_stops_on_cancel(
    tmp_path, monkeypatch
) -> None:
    block = 256 * 1024
    source = tmp_path / "cold.wav"
    source.write_bytes(b"\0" * (block * 9))
    path = _CountingPath(source)
    cancel = _CancelAfterPacing()
    monkeypatch.setattr(test_signal_module.time, "monotonic", lambda: 0.0)

    test_signal_module._read_ahead(path, 2, cancel)

    rate = monitor_module.MONITOR_RATE * 2 * 3
    lead_after_seven_blocks = 7 * block / rate
    assert lead_after_seven_blocks > 6.0
    assert cancel.waits == [pytest.approx(lead_after_seven_blocks - 5.0)]
    assert path.reads == 7
    assert path.bytes_read == 7 * block


def test_read_ahead_skips_reads_when_cancelled_or_unreadable(tmp_path) -> None:
    source = tmp_path / "cold.wav"
    source.write_bytes(b"\0" * (256 * 1024))
    cancelled = threading.Event()
    cancelled.set()
    path = _CountingPath(source)
    test_signal_module._read_ahead(path, 12, cancelled)
    assert path.reads == 0

    # An unreadable cache file is an optimisation miss, never a playback error.
    test_signal_module._read_ahead(
        tmp_path / "missing.wav", 12, threading.Event()
    )


def test_start_runs_daemon_read_ahead_and_stop_cancels_it(
    monkeypatch, tmp_path
) -> None:
    threads = []

    class FakeThread:
        def __init__(self, *, target, args, name, daemon) -> None:
            self.target = target
            self.args = args
            self.name = name
            self.daemon = daemon
            self.started = False
            threads.append(self)

        def start(self) -> None:
            self.started = True

    monkeypatch.setattr(test_signal_module.threading, "Thread", FakeThread)
    monkeypatch.setattr(
        test_signal_module.subprocess,
        "Popen",
        lambda args, **kwargs: FakeProcess(args),
    )
    player = SignalPlayer(tmp_path / "probes")
    first = tmp_path / "first.wav"
    player._start("pw-play", ["--target", "1", str(first)], read_ahead=(first, 12))

    assert len(threads) == 1
    first_cancel = player._read_cancel
    assert threads[0].started is True
    assert threads[0].daemon is True
    assert threads[0].name == "sonicfx-read-ahead"
    assert threads[0].args == (first, 12, first_cancel)
    assert not first_cancel.is_set()

    second = tmp_path / "second.wav"
    player._start("pw-play", ["--target", "1", str(second)], read_ahead=(second, 2))
    assert first_cancel.is_set()
    assert len(threads) == 2
    second_cancel = player._read_cancel
    assert threads[1].args == (second, 2, second_cancel)
    assert not second_cancel.is_set()

    player.stop()
    assert second_cancel.is_set()
    assert player._read_cancel is None
