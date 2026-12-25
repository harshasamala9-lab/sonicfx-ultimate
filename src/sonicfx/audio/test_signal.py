"""External playback for the Virtual Cinema probes and optional 7.1.4 score.

The probes are generated locally and played with the system's PipeWire/Pulse
player:

* a **stereo probe** that walks left, right, centre, out-of-phase side energy
  and a bass sweep.  It is played into the SonicFX virtual sink so the active
  HRTF/transaural graph processes it exactly like normal audio;
* a **bass-only probe** that goes straight to the low-frequency sweep, so
  a low-pass graph doesn't start with several seconds of apparent silence;
* a **physical channel probe** for a 6/8-channel device.  It plays one short
  tone per physical channel in the standard PipeWire order
  ``FL FR FC LFE RL RR SL SR`` and is sent directly to that device.  That is
  the honest way to verify the device's channel map; the SonicFX upmixer has a
  stereo capture side and therefore cannot carry eight independent feeds into
  the graph.

The probes are deterministic, peak-normalised to -12 dBFS and cached in the
application state directory.  Playback is a normal external process, never
inside the Qt or PipeWire real-time thread.
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.io import wavfile

from sonicfx.audio import monitor as monitor_module
from sonicfx.pipewire import wiring
from sonicfx.pipewire.easyeffects import is_physical_output

__all__ = [
    "PHYSICAL_CHANNELS_51",
    "PHYSICAL_CHANNELS_71",
    "TestSignalError",
    "TestSignalPlayer",
    "bass_probe",
    "channel_probe",
    "soundtrack_path",
    "stereo_probe",
    "write_probe",
]

PHYSICAL_CHANNELS_71: tuple[str, ...] = (
    "FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR",
)
PHYSICAL_CHANNELS_51: tuple[str, ...] = ("FL", "FR", "FC", "LFE", "RL", "RR")

_PEAK = 10.0 ** (-12.0 / 20.0)
_FADE_S = 0.015
_PLAYBACK_LATENCY = "1024"  # one normal 48 kHz graph period, not pw-play's 100 ms


class TestSignalError(RuntimeError):
    """The probe could not be generated or played."""


def soundtrack_path() -> Path | None:
    """Locate the separate, large render in a checkout or Linux installer tree."""
    for root in (Path(__file__).resolve().parents[3], Path(sys.prefix).parent):
        path = root / "soundtrack" / "Black-Meridian-7.1.4.wav"
        if path.is_file():
            return path
    return None


@dataclass(frozen=True)
class Probe:
    """A generated probe file and the target it belongs to."""

    path: Path
    channels: int
    sample_rate: int

    @property
    def order(self) -> tuple[str, ...]:
        if self.channels >= 8:
            return PHYSICAL_CHANNELS_71
        if self.channels == 6:
            return PHYSICAL_CHANNELS_51
        return ("L", "R")


def _envelope(count: int, rate: int) -> np.ndarray:
    fade = max(1, int(rate * _FADE_S))
    env = np.ones(count, dtype=np.float64)
    edge = min(fade, count // 2)
    if edge:
        ramp = np.linspace(0.0, 1.0, edge, endpoint=False)
        env[:edge] = ramp
        env[-edge:] = ramp[::-1]
    return env


def _tone(freq: float, seconds: float, rate: int, amplitude: float = 1.0) -> np.ndarray:
    count = max(1, int(round(seconds * rate)))
    t = np.arange(count, dtype=np.float64) / rate
    return amplitude * np.sin(2.0 * math.pi * freq * t) * _envelope(count, rate)


def _sweep(start: float, stop: float, seconds: float, rate: int) -> np.ndarray:
    count = max(1, int(round(seconds * rate)))
    t = np.arange(count, dtype=np.float64) / rate
    duration = count / rate
    freq = start + (stop - start) * (t / max(duration, 1e-9))
    phase = 2.0 * math.pi * np.cumsum(freq) / rate
    return np.sin(phase) * _envelope(count, rate)


def _silence(seconds: float, rate: int, channels: int = 1) -> np.ndarray:
    return np.zeros(
        (max(1, int(round(seconds * rate))), int(channels)), dtype=np.float64
    )


def stereo_probe(sample_rate: int = 48_000) -> np.ndarray:
    """Deterministic stereo walk: L, R, centre, side, bass.

    The signal is intentionally conservative: every segment peaks at -12 dBFS
    before the graph's own headroom, so the test never manufactures clipping.
    """
    rate = int(sample_rate)
    if rate < 8_000:
        raise TestSignalError("sample rate is too low for a test signal")
    parts: list[np.ndarray] = []

    def add(mono: np.ndarray, left_gain: float, right_gain: float) -> None:
        stereo = np.zeros((len(mono), 2), dtype=np.float64)
        stereo[:, 0] = mono * left_gain
        stereo[:, 1] = mono * right_gain
        parts.append(stereo)
        parts.append(_silence(0.18, rate, 2))

    add(_tone(440.0, 0.65, rate), 1.0, 0.05)   # left
    add(_tone(660.0, 0.65, rate), 0.05, 1.0)   # right
    add(_tone(550.0, 0.65, rate), 0.72, 0.72)  # centre
    # A smooth anti-phase glide exercises the side/rear extraction without
    # sounding like a burst of static between the centre and bass tests.
    add(_sweep(960.0, 320.0, 0.75, rate), 0.45, -0.45)
    add(_sweep(28.0, 95.0, 1.10, rate), 0.72, 0.72)      # bass / LFE

    signal = np.concatenate(parts, axis=0)
    peak = float(np.max(np.abs(signal))) if signal.size else 0.0
    if peak > 0.0:
        signal *= _PEAK / peak
    return signal.astype(np.float32)


def bass_probe(sample_rate: int = 48_000) -> np.ndarray:
    """Clean, centred sub-bass and punch sweeps through the actual crossover."""
    rate = int(sample_rate)
    if rate < 8_000:
        raise TestSignalError("sample rate is too low for a test signal")
    mono = np.concatenate((
        _sweep(32.0, 95.0, 1.4, rate),
        np.zeros(round(0.12 * rate)),
        _sweep(95.0, 32.0, 1.4, rate),
    ))
    return np.column_stack((mono, mono)).astype(np.float32) * np.float32(_PEAK)


def channel_probe(sample_rate: int = 48_000, *, channels: int = 8) -> np.ndarray:
    """One short, distinct tone per physical channel in PipeWire order.

    The sequence is the channel map itself: the listener hears one channel at a
    time in ``FL FR FC LFE RL RR SL SR`` order (``FL FR FC LFE RL RR`` for 5.1).
    A final low sweep confirms the LFE path.
    """
    if channels not in (6, 8):
        raise ValueError("channel probe needs 6 or 8 channels")
    rate = int(sample_rate)
    if rate < 8_000:
        raise TestSignalError("sample rate is too low for a test signal")
    order = PHYSICAL_CHANNELS_71 if channels == 8 else PHYSICAL_CHANNELS_51
    freqs = (440.0, 554.0, 659.0, 45.0, 784.0, 880.0, 988.0, 1046.0)
    parts: list[np.ndarray] = [_silence(0.20, rate, channels)]
    for index, _name in enumerate(order):
        channels_block = np.zeros((int(0.42 * rate), channels), dtype=np.float64)
        if index == 3:
            mono = _sweep(32.0, 85.0, 0.42, rate)
        else:
            mono = _tone(freqs[index], 0.42, rate)
        channels_block[:, index] = mono
        parts.append(channels_block)
        parts.append(np.zeros((int(0.14 * rate), channels), dtype=np.float64))
    # All directional channels in a quiet chord, then a final LFE sweep.
    chord_len = int(0.85 * rate)
    chord = np.zeros((chord_len, channels), dtype=np.float64)
    for index, _name in enumerate(order):
        if index == 3:
            chord[:, index] = _sweep(30.0, 80.0, 0.85, rate) * 0.55
        else:
            chord[:, index] = _tone(freqs[index], 0.85, rate) * 0.45
    parts.append(chord)
    parts.append(_silence(0.20, rate, channels))

    signal = np.concatenate(parts, axis=0)
    peak = float(np.max(np.abs(signal))) if signal.size else 0.0
    if peak > 0.0:
        signal *= _PEAK / peak
    return signal.astype(np.float32)


def write_probe(
    path: Path | str, samples: np.ndarray, sample_rate: int
) -> Path:
    """Write a 16-bit PCM WAV so every common player can open it."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = np.round(clipped * 32767.0).astype(np.int16)
    # scipy selects the container from the extension, so keep a real .wav name
    # during writing and rename atomically afterwards.
    tmp = target.with_name(target.stem + ".tmp" + target.suffix)
    wavfile.write(tmp, int(sample_rate), pcm)
    os.replace(tmp, target)
    return target


def _resolve_state_dir(state_dir: Path | str | None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return home / "sonicfx" / "test-signals"


def _read_ahead(path: Path, channels: int, cancel: threading.Event) -> None:
    """Keep the next few seconds of the 24-bit WAV in the OS page cache.

    pw-play reads synchronously while servicing PipeWire. A cold disk read
    can exceed the entire graph period. Warm pages independently, without
    feeding the audio thread, decoding samples or holding a second full file.
    """
    bytes_per_second = monitor_module.MONITOR_RATE * channels * 3
    block = bytearray(256 * 1024)
    started = time.monotonic()
    try:
        with path.open("rb", buffering=0) as source:
            while not cancel.is_set() and source.readinto(block):
                lead = source.tell() / bytes_per_second - (time.monotonic() - started)
                if lead >= 6:
                    cancel.wait(lead - 5)
    except OSError:
        # This is a cache optimisation only. The player owns playback errors.
        return


class TestSignalPlayer:
    """Generate and play one probe at a time with ``pw-play`` or ``paplay``.

    The class never blocks the GUI thread: :meth:`play` spawns the player and
    returns.  :meth:`stop` is safe to call at shutdown and on mode changes.
    """

    def __init__(
        self,
        state_dir: Path | str | None = None,
        *,
        sample_rate: int = 48_000,
        player: str | None = None,
    ) -> None:
        self._state_dir = _resolve_state_dir(state_dir)
        self._sample_rate = int(sample_rate)
        self._player = player
        self._proc: subprocess.Popen[bytes] | None = None
        self._read_cancel: threading.Event | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    def probe(self, channels: int, *, bass_only: bool = False) -> Probe:
        """Return a cached probe, generating it on first use."""
        channels = 8 if int(channels) >= 8 else (6 if int(channels) == 6 else 2)
        if bass_only and channels != 2:
            raise TestSignalError("bass-only tests use the two-channel SonicFX input")
        # Version the direction probe separately so an old cached noise burst
        # isn't replayed after an upgrade.
        kind = "bass" if bass_only else ("direction-v2" if channels == 2 else f"{channels}ch")
        name = f"virtual-cinema-{kind}-{self._sample_rate}.wav"
        path = self._state_dir / name
        if not path.exists():
            if bass_only:
                samples = bass_probe(self._sample_rate)
            elif channels == 2:
                samples = stereo_probe(self._sample_rate)
            else:
                samples = channel_probe(self._sample_rate, channels=channels)
            write_probe(path, samples, self._sample_rate)
        return Probe(path=path, channels=channels, sample_rate=self._sample_rate)

    def play(self, sink: str, channels: int = 2, *, bass_only: bool = False) -> Probe:
        """Play the probe on ``sink`` (a PipeWire/Pulse node name)."""
        if not sink:
            raise TestSignalError("no output device is selected")
        probe = self.probe(channels, bass_only=bass_only)
        executable, args = self._command(sink, probe.path)
        self._start(executable, args)
        return probe

    @staticmethod
    def _strict_properties() -> str:
        return (
            "{ stream.dont-remix = true channelmix.disable = true "
            "node.dont-fallback = true node.dont-reconnect = true }"
        )

    @staticmethod
    def _master() -> Path:
        """Both paths require the complete print, never a raw ADM track bundle."""
        path = soundtrack_path()
        if path is None:
            raise TestSignalError("Black Meridian 7.1.4 is not installed")
        try:
            return monitor_module.validate_master(path)
        except monitor_module.MonitorError as exc:
            raise TestSignalError(str(exc)) from exc

    def play_soundtrack(self, sink: str, serial: int) -> None:
        """Play only the authored speaker print, directly on the selected port map."""
        path = self._master()
        if not is_physical_output(sink) or not any(
            item.name == sink and item.serial == serial and item.discrete_714
            for item in wiring.list_sinks()
        ):
            raise TestSignalError("Select a 7.1.4 device with all 12 named input ports")
        self._start("pw-play", [
            "--target", str(serial),
            "--latency", _PLAYBACK_LATENCY,
            "--channels", "12", "--channel-map", ",".join(wiring.CHANNELS_714),
            "--properties", self._strict_properties(),
            str(path),
        ], read_ahead=(path, 12))

    def play_monitor(self, sink: str, serial: int) -> Path:
        """Play the locally derived 2-channel HRTF monitor on a stereo device."""
        source = self._master()
        cached = monitor_module.monitor_path()
        if not monitor_module.monitor_is_current(source, cached):
            raise TestSignalError(
                "The headphone monitor is not prepared; click Play again to prepare it"
            )
        output = next(
            (item for item in wiring.list_sinks() if item.name == sink and item.serial == serial),
            None,
        )
        if output is not None and output.bluetooth_call:
            raise TestSignalError("Select High Fidelity Playback (A2DP) for the Bluetooth headset")
        if not is_physical_output(sink) or output is None or not output.monitor_ready:
            raise TestSignalError(
                "Select a live two-channel physical output for the headphone monitor"
            )
        # Amplified desktop volumes can eat all the monitor's headroom even
        # when the file is clean. Trim just this stream; never boost a quiet
        # device or change a user's volume, balance or speaker master.
        gain = 1.0 / max(1.0, output.output_gain)
        self._start("pw-play", [
            "--target", str(serial),
            "--latency", _PLAYBACK_LATENCY,
            "--volume", f"{gain:.8f}",
            "--channels", "2", "--channel-map", "FL,FR",
            "--properties", self._strict_properties(),
            str(cached),
        ], read_ahead=(cached, 2))
        return cached

    def _start(
        self, executable: str, args: list[str], *, read_ahead: tuple[Path, int] | None = None
    ) -> None:
        self.stop()
        if read_ahead is not None:
            self._read_cancel = threading.Event()
            threading.Thread(
                target=_read_ahead,
                args=(*read_ahead, self._read_cancel),
                name="sonicfx-read-ahead",
                daemon=True,
            ).start()
        try:
            self._proc = subprocess.Popen(
                [executable, *args],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                cwd="/",
            )
        except OSError as exc:
            self.stop()
            raise TestSignalError(f"could not start {executable}: {exc}") from exc

    def poll(self) -> int | None:
        """Return the exit code once the player finished, otherwise ``None``."""
        proc = self._proc
        if proc is None:
            return 0
        code = proc.poll()
        if code is not None:
            self.stop()
        return code

    def stop(self) -> None:
        """Terminate a running probe; never raises."""
        if self._read_cancel is not None:
            self._read_cancel.set()
            self._read_cancel = None
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=0.5)
        except Exception:  # noqa: BLE001 - shutdown must always succeed
            pass
        finally:
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except Exception:  # noqa: BLE001
                    pass

    # -- internals ---------------------------------------------------------
    def _command(self, sink: str, path: Path) -> tuple[str, list[str]]:
        player = self._player
        if player is None:
            if shutil.which("pw-play"):
                player = "pw-play"
            elif shutil.which("paplay"):
                player = "paplay"
            else:
                raise TestSignalError(
                    "neither pw-play nor paplay is installed; install PipeWire "
                    "or PulseAudio utilities to play the audio test"
                )
        if player == "paplay" and not shutil.which("paplay"):
            raise TestSignalError("paplay is not installed")
        if player == "pw-play" and not shutil.which("pw-play"):
            raise TestSignalError("pw-play is not installed")
        if player == "paplay":
            return player, [f"--device={sink}", str(path)]
        return player, ["--target", sink, "--latency", _PLAYBACK_LATENCY, str(path)]
