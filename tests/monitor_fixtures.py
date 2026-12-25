"""Synthetic Black Meridian masters and HRTFs for fast monitor tests."""
from __future__ import annotations

import struct
from pathlib import Path

import numpy as np

from sonicfx.audio import monitor as monitor_module
from sonicfx.pipewire import wiring

SAMPLE_RATE = monitor_module.MONITOR_RATE
MASTER_HEADER = 68


def write_master(
    path: Path | str,
    *,
    frames: int = 4096,
    signals: dict[str, np.ndarray] | None = None,
    channels: int = 12,
) -> Path:
    """Write a valid 7.1.4 WAVE_FORMAT_EXTENSIBLE 24-bit PCM print.

    ``signals`` maps channel names to float waveforms; other channels are
    silent.  Override ``channels`` to make deliberately malformed prints.
    """
    target = Path(path)
    interleaved = np.zeros((frames, channels, 3), dtype=np.uint8)
    for index, name in enumerate(wiring.CHANNELS_714[:channels]):
        samples = (signals or {}).get(name)
        if samples is None:
            continue
        samples = np.asarray(samples, dtype=np.float64)
        if len(samples) < frames:
            samples = np.pad(samples, (0, frames - len(samples)))
        pcm = np.rint(np.clip(samples[:frames], -1.0, 1.0) * 8_388_607.0)
        pcm = pcm.astype(np.int32)
        interleaved[:, index, 0] = (pcm & 0xFF).astype(np.uint8)
        interleaved[:, index, 1] = ((pcm >> 8) & 0xFF).astype(np.uint8)
        interleaved[:, index, 2] = ((pcm >> 16) & 0xFF).astype(np.uint8)
    payload = interleaved.tobytes()
    fmt = struct.pack(
        "<IHHIIHHHHI",
        40,
        0xFFFE,
        channels,
        SAMPLE_RATE,
        SAMPLE_RATE * channels * 3,
        channels * 3,
        24,
        22,
        24,
        0x2D63F,
    )
    header = (
        b"RIFF"
        + struct.pack("<I", 60 + len(payload))
        + b"WAVEfmt "
        + fmt
        + bytes.fromhex("01000000 0000 1000 8000 00aa00389b71".replace(" ", ""))
        + b"data"
        + struct.pack("<I", len(payload))
    )
    assert len(header) == MASTER_HEADER
    target.write_bytes(header + payload)
    return target


def fake_hrtfs() -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Small asymmetric HRIRs: FL is much louder on the left ear."""
    hrtfs: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for name in monitor_module.SPEAKER_DIRECTIONS:
        if name == "FL":
            left, right = [0.8, 0.0], [0.2, 0.0]
        elif name == "FR":
            left, right = [0.2, 0.0], [0.8, 0.0]
        else:
            left, right = [0.5, 0.1], [0.1, 0.5]
        hrtfs[name] = (
            np.asarray(left, dtype=np.float32),
            np.asarray(right, dtype=np.float32),
        )
    return hrtfs


def decode_monitor(path: Path | str) -> tuple[np.ndarray, np.ndarray]:
    """Decode the 24-bit stereo monitor payload to two float32 channels."""
    raw = Path(path).read_bytes()[monitor_module.MONITOR_HEADER :]
    block = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 2, 3)
    value = (
        block[:, :, 0].astype(np.int32)
        | (block[:, :, 1].astype(np.int32) << 8)
        | (block[:, :, 2].astype(np.int32) << 16)
    )
    value = np.where(value >= (1 << 23), value - (1 << 24), value)
    samples = value.astype(np.float32) / 8_388_608.0
    return samples[:, 0], samples[:, 1]
