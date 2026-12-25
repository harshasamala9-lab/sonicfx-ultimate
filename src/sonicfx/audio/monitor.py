"""Derived HRTF headphone monitor for the Black Meridian 7.1.4 print.

The shipped ``soundtrack/`` masters are an 18-track ADM WAV and a discrete
12-channel 7.1.4 print.  When a 12-port 7.1.4 output is not available, SonicFX
can derive a local **headphone monitoring render** from the 7.1.4 print so the
cue can be auditioned on ordinary two-channel headphones or speakers.  This is
an explicitly 2-channel HRTF monitor, not genuine 7.1.4 loudspeaker playback,
not Dolby Atmos decoding and not a replacement master.

The monitor is rendered once into the application state directory (never into
``soundtrack/``) using the same MIT KEMAR SOFA HRTFs as SonicFX's native
binaural stage.  A 4th-order Linkwitz-Riley crossover at 120 Hz sends the mono
bass bus directly to both ears so headphone HRTF bass roll-off does not hollow
out the score.  It uses ``libmysofa`` via ``ctypes`` exactly like PipeWire's
``spatializer``; no extra Python package is needed.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import math
import os
import struct
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from scipy import fft as sfft
from scipy.signal import butter

from sonicfx.pipewire import wiring
from sonicfx.pipewire.spatial import find_sofa_file

__all__ = [
    "MONITOR_FILENAME",
    "MONITOR_VERSION",
    "MonitorError",
    "SPEAKER_DIRECTIONS",
    "ensure_monitor",
    "load_hrtfs",
    "monitor_is_current",
    "monitor_path",
    "render_monitor",
    "validate_master",
]

MONITOR_VERSION = 2
MONITOR_FILENAME = (
    f"black-meridian-headphone-monitor-v{MONITOR_VERSION}-2ch-48000.wav"
)
MONITOR_RATE = 48_000
MONITOR_HEADER = 44
_MASTER_HEADER = 68
_MASTER_ORDER = wiring.CHANNELS_714
_CROSSOVER_HZ = 120.0
# HRTF speaker positions in PipeWire's convention: 0 deg front, 90 deg left,
# elevation positive up.  These match spatial_graph._BINAURAL_SPEAKERS_714 and
# the channel order of Black-Meridian-7.1.4.wav.
SPEAKER_DIRECTIONS: dict[str, tuple[float, float]] = {
    "FL": (30.0, 0.0),
    "FR": (-30.0, 0.0),
    "FC": (0.0, 0.0),
    "RL": (150.0, 0.0),
    "RR": (-150.0, 0.0),
    "SL": (90.0, 0.0),
    "SR": (-90.0, 0.0),
    "TFL": (30.0, 45.0),
    "TFR": (-30.0, 45.0),
    "TRL": (150.0, 45.0),
    "TRR": (-150.0, 45.0),
}
# Master relative levels are calibrated for 12 discrete loudspeakers.  The
# monitor uses energy-normalised HRIRs (front reference) and a mono bass bus
# routed directly to both ears; these constants were calibrated against the
# 7.1.4 master's spectral balance, loudness and true peak.
_BASS_GAIN = 0.955
_PRE_GAIN = 10.0 ** (-2.5 / 20.0)
_LIMIT_THRESHOLD = 10.0 ** (-3.1 / 20.0)  # ~-3 dBFS true-peak ceiling
_LOOKAHEAD_SAMPLES = 240  # 5 ms smooth ramp before a peak reaches the ceiling
_BLOCK_FRAMES = 12_288
_WRITE_BLOCK_FRAMES = 48_000


class MonitorError(RuntimeError):
    """The local headphone monitor could not be located, validated or rendered."""


def _state_root() -> Path:
    home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return home / "sonicfx" / "monitor"


def monitor_path(state_dir: Path | str | None = None) -> Path:
    """Return the local monitor cache path (never inside ``soundtrack/``)."""
    root = Path(state_dir) if state_dir is not None else _state_root()
    return root / MONITOR_FILENAME


def _master_frames(path: Path) -> int:
    size = path.stat().st_size
    if size <= _MASTER_HEADER:
        raise MonitorError("Expected the 12-channel 7.1.4 PCM master")
    with path.open("rb") as handle:
        header = handle.read(_MASTER_HEADER)
    if (
        len(header) != _MASTER_HEADER
        or header[:4] != b"RIFF"
        or struct.unpack_from("<I", header, 4)[0] != size - 8
        or header[8:16] != b"WAVEfmt "
        or struct.unpack_from("<IHHIIHHHHI", header, 16)
        != (40, 0xFFFE, 12, MONITOR_RATE, 1_728_000, 36, 24, 22, 24, 0x2D63F)
        or header[44:60] != bytes.fromhex("01000000 0000 1000 8000 00aa00389b71")
        or header[60:64] != b"data"
        or struct.unpack_from("<I", header, 64)[0] != size - _MASTER_HEADER
    ):
        raise MonitorError("Expected the 12-channel 7.1.4 PCM master")
    payload = size - _MASTER_HEADER
    if payload <= 0 or payload % (12 * 3):
        raise MonitorError("Expected the 12-channel 7.1.4 PCM master")
    return payload // (12 * 3)


def validate_master(path: Path | str) -> Path:
    """Verify the exact WAVE_FORMAT_EXTENSIBLE 7.1.4 print and return its path."""
    master = Path(path)
    if not master.is_file():
        raise MonitorError("Black Meridian 7.1.4 is not installed")
    try:
        _master_frames(master)
    except OSError as exc:
        raise MonitorError("Black Meridian 7.1.4 is not installed") from exc
    return master


def monitor_is_current(master: Path | str, target: Path | str) -> bool:
    """True when ``target`` is a complete stereo monitor newer than ``master``."""
    master_path = Path(master)
    target_path = Path(target)
    try:
        frames = _master_frames(master_path)
        if not target_path.is_file() or target_path.stat().st_size != (
            MONITOR_HEADER + frames * 2 * 3
        ):
            return False
        if target_path.stat().st_mtime_ns < master_path.stat().st_mtime_ns:
            return False
        with target_path.open("rb") as handle:
            header = handle.read(MONITOR_HEADER)
    except (OSError, MonitorError):
        return False
    return (
        len(header) == MONITOR_HEADER
        and header[:4] == b"RIFF"
        and struct.unpack_from("<I", header, 4)[0] == 36 + frames * 6
        and header[8:16] == b"WAVEfmt "
        and struct.unpack_from("<IHHIIHH", header, 16)
        == (16, 1, 2, MONITOR_RATE, MONITOR_RATE * 6, 6, 24)
        and header[36:40] == b"data"
        and struct.unpack_from("<I", header, 40)[0] == frames * 6
    )


class _MySofa:
    """Minimal ctypes wrapper for libmysofa's simple API."""

    def __init__(
        self,
        lib_path: str | None = None,
        sofa_path: Path | str | None = None,
    ) -> None:
        candidates = [lib_path] if lib_path else []
        found = ctypes.util.find_library("mysofa")
        if found:
            candidates.append(found)
        candidates.extend(["libmysofa.so.1", "libmysofa.so"])
        last_error: Exception | None = None
        lib = None
        for candidate in candidates:
            if not candidate:
                continue
            try:
                lib = ctypes.CDLL(candidate)
                break
            except OSError as exc:
                last_error = exc
        if lib is None:
            raise MonitorError(
                "headphone monitor needs libmysofa1 for its SOFA HRTF file"
            ) from last_error
        lib.mysofa_open.argtypes = [
            ctypes.c_char_p,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.mysofa_open.restype = ctypes.c_void_p
        lib.mysofa_getfilter_float.argtypes = [
            ctypes.c_void_p,
            ctypes.c_float,
            ctypes.c_float,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
        ]
        lib.mysofa_getfilter_float.restype = None
        lib.mysofa_close.argtypes = [ctypes.c_void_p]
        lib.mysofa_close.restype = None
        self._lib = lib
        resolved = Path(sofa_path) if sofa_path is not None else find_sofa_file()
        if resolved is None or not resolved.is_file():
            raise MonitorError(
                "headphone monitor needs a SOFA HRTF file; install libmysofa1 "
                "or set SONICFX_SOFA"
            )
        self._sofa_path = resolved
        self._length = ctypes.c_int(0)
        error = ctypes.c_int(0)
        self._handle = lib.mysofa_open(
            str(self._sofa_path).encode(),
            float(MONITOR_RATE),
            ctypes.byref(self._length),
            ctypes.byref(error),
        )
        if not self._handle or error.value:
            self._handle = None
            raise MonitorError("could not open the SOFA HRTF file")

    def close(self) -> None:
        if self._handle is not None:
            self._lib.mysofa_close(self._handle)
            self._handle = None

    def __enter__(self) -> _MySofa:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def filter(self, azimuth: float, elevation: float) -> tuple[np.ndarray, np.ndarray]:
        if self._handle is None:
            raise MonitorError("SOFA HRTF file is closed")
        az = math.radians(azimuth)
        el = math.radians(elevation)
        x = math.cos(el) * math.cos(az)
        y = math.cos(el) * math.sin(az)
        z = math.sin(el)
        length = self._length.value
        left = (ctypes.c_float * length)()
        right = (ctypes.c_float * length)()
        delay_left = ctypes.c_float(0.0)
        delay_right = ctypes.c_float(0.0)
        self._lib.mysofa_getfilter_float(
            self._handle,
            ctypes.c_float(x),
            ctypes.c_float(y),
            ctypes.c_float(z),
            left,
            right,
            ctypes.byref(delay_left),
            ctypes.byref(delay_right),
        )
        return (
            np.ctypeslib.as_array(left).astype(np.float32).copy(),
            np.ctypeslib.as_array(right).astype(np.float32).copy(),
        )


def load_hrtfs(
    *, sofa_path: Path | str | None = None, lib_path: str | None = None
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Load and energy-normalise the MIT KEMAR HRIRs for the 7.1.4 directions.

    Every direction is normalised so its total (left + right) energy matches the
    front-left HRIR, preserving interaural level and time differences while
    keeping all virtual speakers at the same reference level.
    """
    with _MySofa(lib_path=lib_path, sofa_path=sofa_path) as sofa:
        raw = {
            name: sofa.filter(azimuth, elevation)
            for name, (azimuth, elevation) in SPEAKER_DIRECTIONS.items()
        }

    def energy(pair: tuple[np.ndarray, np.ndarray]) -> float:
        left, right = pair
        return float(
            np.sum(left.astype(np.float64) ** 2)
            + np.sum(right.astype(np.float64) ** 2)
        )

    reference = energy(raw["FL"])
    if reference <= 1e-12:
        raise MonitorError("SOFA HRTF filters are empty")
    hrtfs: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for name, (left, right) in raw.items():
        scale = math.sqrt(reference / max(energy((left, right)), 1e-20))
        hrtfs[name] = (
            (left * scale).astype(np.float32),
            (right * scale).astype(np.float32),
        )
    return hrtfs


def _decode_block(raw: bytes) -> np.ndarray:
    """Read the interleaved PCM once, returning contiguous rows per speaker."""
    # Each overlapping signed word holds a sample in its top three bytes.
    # Shifting out the preceding byte also sign-extends negative values.
    words = np.ndarray((len(raw) // 3,), dtype="<i4", buffer=b"\0" + raw, strides=(3,))
    channels = (words >> 8).reshape(-1, len(_MASTER_ORDER)).T
    block = channels.astype(np.float32, order="C")
    block *= 1.0 / (1 << 23)
    return block


def _crossover_response(nfft: int, *, low: bool) -> np.ndarray:
    """Exact LR4 (two cascaded 2nd-order Butterworth) response for ``nfft``."""
    sos = butter(
        2,
        _CROSSOVER_HZ,
        btype="low" if low else "high",
        fs=MONITOR_RATE,
        output="sos",
    )
    freqs = np.fft.rfftfreq(nfft, 1.0 / MONITOR_RATE)
    z1 = np.exp(-2j * np.pi * freqs * (1.0 / MONITOR_RATE))
    z2 = z1 * z1
    response = np.ones(len(freqs), dtype=np.complex128)
    for b0, b1, b2, a0, a1, a2 in sos:
        response *= (b0 + b1 * z1 + b2 * z2) / (a0 + a1 * z1 + a2 * z2)
    # LR4 cascades two identical 2nd-order Butterworth branches.
    response *= response
    return response.astype(np.complex64)


def _ear_filters(hrtfs: dict[str, tuple[np.ndarray, np.ndarray]]) -> tuple[np.ndarray, int]:
    """Combine bass management and the directional filters once per render."""
    if any(name not in hrtfs for name in SPEAKER_DIRECTIONS):
        raise MonitorError("missing HRTF directions for the 7.1.4 monitor")
    lengths = [len(ir) for pair in hrtfs.values() for ir in pair]
    if not lengths or min(lengths) == 0:
        raise MonitorError("SOFA HRTF filters are empty")
    # Linear overlap-add: reserve space for the longest HRIR plus 64 ms
    # of LR4 decay. At 120 Hz the residual is far below the 24-bit floor.
    nfft = sfft.next_fast_len(_BLOCK_FRAMES + max(lengths) - 1 + 3072, real=True)
    low = _crossover_response(nfft, low=True) * _BASS_GAIN
    high = _crossover_response(nfft, low=False)
    filters = np.empty((2, len(_MASTER_ORDER), len(low)), dtype=np.complex64)
    for index, name in enumerate(_MASTER_ORDER):
        filters[:, index] = low
        if name != "LFE":
            for ear, ir in enumerate(hrtfs[name]):
                filters[ear, index] += high * sfft.rfft(ir, n=nfft)
    return filters, nfft


def _forward_min(values: np.ndarray, window: int) -> np.ndarray:
    """Running minimum over ``values[n .. n + window - 1]`` (inf past end)."""
    width = max(1, int(window))
    n = len(values)
    if width == 1:
        return values.copy()
    padded = np.concatenate(
        [values.astype(np.float64), np.full(width - 1, np.inf)]
    )
    total = ((len(padded) + width - 1) // width) * width
    if total > len(padded):
        padded = np.concatenate(
            [padded, np.full(total - len(padded), np.inf)]
        )
    blocks = padded.reshape(-1, width)
    prefix = np.minimum.accumulate(blocks, axis=1).ravel()
    suffix = np.minimum.accumulate(blocks[:, ::-1], axis=1)[:, ::-1].ravel()
    return np.minimum(suffix[:n], prefix[width - 1 : width - 1 + n])


def _limit(left: np.ndarray, right: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Transparent lookahead peak limiter with a 5 ms ramp and no overshoot.

    A forward minimum of the required gain is averaged over a causal 5 ms
    window.  Every sample in that window sees the peak, so the smoothed gain
    never exceeds ``threshold / peak`` at the peak itself.
    """
    width = _LOOKAHEAD_SAMPLES
    peak = np.maximum(np.abs(left), np.abs(right))
    needed = np.minimum(1.0, _LIMIT_THRESHOLD / np.maximum(peak, 1e-12))
    if float(needed.min()) >= 1.0:
        return left, right
    ahead = _forward_min(needed, width)
    padded = np.concatenate(
        [np.full(width - 1, ahead[0], dtype=np.float64), ahead]
    )
    cumulative = np.concatenate([[0.0], np.cumsum(padded)])
    gain = (cumulative[width:] - cumulative[:-width]) / width
    return left * gain, right * gain


def _write_monitor_wav(
    destination: Path,
    tmp: Path,
    left: np.ndarray,
    right: np.ndarray,
    check_cancel,
) -> None:
    frames = len(left)
    payload_size = frames * 2 * 3
    header = (
        b"RIFF"
        + struct.pack("<I", 36 + payload_size)
        + b"WAVEfmt "
        + struct.pack(
            "<IHHIIHH", 16, 1, 2, MONITOR_RATE, MONITOR_RATE * 6, 6, 24
        )
        + b"data"
        + struct.pack("<I", payload_size)
    )
    with tmp.open("wb") as handle:
        handle.write(header)
        for start in range(0, frames, _WRITE_BLOCK_FRAMES):
            check_cancel()
            stop = min(frames, start + _WRITE_BLOCK_FRAMES)
            # Supply the limiter's complete lookahead and release history on
            # both sides of each write, so block boundaries remain inaudible.
            lo = max(0, start - _LOOKAHEAD_SAMPLES)
            hi = min(frames, stop + _LOOKAHEAD_SAMPLES)
            limited_l, limited_r = _limit(left[lo:hi], right[lo:hi])
            interleaved = np.empty((stop - start, 2), dtype=np.float64)
            interleaved[:, 0] = limited_l[start - lo : stop - lo]
            interleaved[:, 1] = limited_r[start - lo : stop - lo]
            np.clip(interleaved, -1.0, 1.0, out=interleaved)
            pcm = np.rint(interleaved * 8_388_607.0).astype("<i4")
            payload = (
                pcm.reshape(-1, 1).view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
            )
            handle.write(payload)
    check_cancel()
    os.replace(tmp, destination)


def render_monitor(
    master: Path | str,
    target: Path | str,
    *,
    sofa_path: Path | str | None = None,
    lib_path: str | None = None,
    hrtfs: dict[str, tuple[np.ndarray, np.ndarray]] | None = None,
    cancel=None,
) -> Path:
    """Render the derived 2-channel HRTF headphone monitor from ``master``."""
    source = validate_master(master)
    destination = Path(target)
    if destination.resolve() == source.resolve():
        raise MonitorError("The monitor cannot replace the 7.1.4 master")
    destination.parent.mkdir(parents=True, exist_ok=True)
    frames = _master_frames(source)

    def check_cancel() -> None:
        if cancel is not None and cancel():
            raise MonitorError("headphone monitor preparation was cancelled")

    check_cancel()
    if hrtfs is None:
        hrtfs = load_hrtfs(sofa_path=sofa_path, lib_path=lib_path)
    filters, nfft = _ear_filters(hrtfs)
    # One sequential read and just two inverse FFTs per block. Only the
    # finished ear signals scale with cue length, not 12 full-size FFTs.
    ears = np.zeros((2, frames), dtype=np.float32)
    with source.open("rb") as handle:
        handle.seek(_MASTER_HEADER)
        for start in range(0, frames, _BLOCK_FRAMES):
            check_cancel()
            count = min(_BLOCK_FRAMES, frames - start) * len(_MASTER_ORDER) * 3
            raw = handle.read(count)
            if len(raw) != count:
                raise MonitorError("The 7.1.4 master was truncated during preparation")
            spectra = sfft.rfft(_decode_block(raw), n=nfft)
            mix = np.einsum("cf,ecf->ef", spectra, filters)
            part = sfft.irfft(mix, n=nfft)
            stop = min(start + nfft, frames)
            ears[:, start:stop] += part[:, : stop - start]

    # The master ends in its own tail; a short fade prevents any click if the
    # final HRTF tail was truncated at the print's final sample.
    fade = min(frames, int(0.02 * MONITOR_RATE))
    ears[:, -fade:] *= np.linspace(1.0, 0.0, fade, endpoint=False, dtype=np.float32)
    ears *= _PRE_GAIN

    with NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False) as file:
        tmp = Path(file.name)
    try:
        _write_monitor_wav(destination, tmp, ears[0], ears[1], check_cancel)
    finally:
        tmp.unlink(missing_ok=True)
    return destination


def ensure_monitor(
    master: Path | str,
    target: Path | str,
    *,
    sofa_path: Path | str | None = None,
    lib_path: str | None = None,
    cancel=None,
) -> Path:
    """Return a current cached monitor, rendering it atomically if needed."""
    source = validate_master(master)
    destination = Path(target)
    if monitor_is_current(source, destination):
        return destination
    return render_monitor(
        source,
        destination,
        sofa_path=sofa_path,
        lib_path=lib_path,
        cancel=cancel,
    )
