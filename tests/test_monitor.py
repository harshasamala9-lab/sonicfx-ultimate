"""Derived 2-channel HRTF headphone monitor of the 7.1.4 print."""
from __future__ import annotations

import math
import os
import struct
from pathlib import Path

import numpy as np
import pytest
from scipy.io import wavfile

from sonicfx.audio import monitor as m
from tests.monitor_fixtures import decode_monitor, fake_hrtfs, write_master

SOFA = Path("/usr/share/libmysofa/MIT_KEMAR_normal_pinna.sofa")


def _sine(freq: float, frames: int, amplitude: float = 0.25) -> np.ndarray:
    t = np.arange(frames, dtype=np.float64) / m.MONITOR_RATE
    return amplitude * np.sin(2.0 * math.pi * freq * t)


def test_monitor_path_uses_application_state_directory(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    default = m.monitor_path()
    assert default == tmp_path / "sonicfx" / "monitor" / m.MONITOR_FILENAME
    assert "soundtrack" not in default.parts
    explicit = m.monitor_path(tmp_path / "custom")
    assert explicit == tmp_path / "custom" / m.MONITOR_FILENAME


def test_validate_master_requires_exact_7_1_4_extensible_header(tmp_path) -> None:
    good = write_master(tmp_path / "master.wav", frames=64)
    assert m.validate_master(good) == good

    with pytest.raises(m.MonitorError, match="not installed"):
        m.validate_master(tmp_path / "missing.wav")

    stereo = tmp_path / "stereo.wav"
    wavfile.write(stereo, m.MONITOR_RATE, np.zeros((32, 2), dtype=np.int16))
    with pytest.raises(m.MonitorError, match="12-channel 7.1.4"):
        m.validate_master(stereo)

    # A 12-channel file with the wrong layout mask is not the 7.1.4 print.
    wrong = bytearray(good.read_bytes())
    wrong[40:44] = struct.pack("<I", 0x3F)  # 5.1 channel mask
    bad_mask = tmp_path / "bad-mask.wav"
    bad_mask.write_bytes(wrong)
    with pytest.raises(m.MonitorError, match="12-channel 7.1.4"):
        m.validate_master(bad_mask)

    truncated = tmp_path / "truncated.wav"
    truncated.write_bytes(good.read_bytes()[:-1])
    with pytest.raises(m.MonitorError, match="12-channel 7.1.4"):
        m.validate_master(truncated)

    bad_size = bytearray(good.read_bytes())
    bad_size[64:68] = struct.pack("<I", 1)
    bad_size_file = tmp_path / "bad-size.wav"
    bad_size_file.write_bytes(bad_size)
    with pytest.raises(m.MonitorError, match="12-channel 7.1.4"):
        m.validate_master(bad_size_file)


def test_deep_idle_and_neutral_limit_paths(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(m, "_LIMIT_THRESHOLD", 0.5)
    monkeypatch.setattr(m, "_LOOKAHEAD_SAMPLES", 8)
    left = np.full(512, 0.1)
    right = np.full(512, -0.1)
    left[200] = 1.0
    right[320] = -0.8
    limited_l, limited_r = m._limit(left, right)
    assert float(np.max(np.abs(limited_l))) <= 0.5 + 1e-12
    assert float(np.max(np.abs(limited_r))) <= 0.5 + 1e-12
    # The gain is untouched well before the peak's lookahead window.
    assert np.array_equal(limited_l[:150], left[:150])
    assert np.array_equal(limited_r[:150], right[:150])
    # Quiet material takes the identity path with no gain processing.
    quiet_l, quiet_r = m._limit(left * 0.01, right * 0.01)
    assert np.array_equal(quiet_l, left * 0.01)
    assert np.array_equal(quiet_r, right * 0.01)


def test_crossover_response_is_complementary() -> None:
    nfft = 4096
    low = m._crossover_response(nfft, low=True)
    high = m._crossover_response(nfft, low=False)
    assert abs(complex(low[0])) == pytest.approx(1.0, abs=1e-5)
    assert abs(complex(low[-1])) < 1e-4
    assert abs(complex(high[0])) < 1e-4
    assert abs(complex(high[-1])) == pytest.approx(1.0, abs=1e-5)
    # LR4 branches sum to an all-pass: magnitude stays flat across frequency.
    # (Branch powers do not sum to one because LP and HP are out of phase at fc.)
    assert np.allclose(np.abs(low + high), 1.0, atol=1e-4)


def test_render_monitor_writes_24_bit_stereo_and_manages_bass(tmp_path) -> None:
    frames = 9600
    lfe_only = write_master(
        tmp_path / "lfe.wav", frames=frames, signals={"LFE": _sine(50.0, frames)}
    )
    lfe_out = tmp_path / "state" / "lfe-monitor.wav"
    m.render_monitor(lfe_only, lfe_out, hrtfs=fake_hrtfs())
    assert m.monitor_is_current(lfe_only, lfe_out)
    assert not list(lfe_out.parent.glob("*.tmp"))
    assert not list(lfe_out.parent.glob(".*.tmp"))

    content = lfe_out.read_bytes()
    assert len(content) == m.MONITOR_HEADER + frames * 2 * 3
    assert content[:4] == b"RIFF"
    assert struct.unpack_from("<I", content, 4)[0] == 36 + frames * 6
    assert content[8:16] == b"WAVEfmt "
    assert struct.unpack_from("<IHHIIHH", content, 16) == (
        16,
        1,
        2,
        m.MONITOR_RATE,
        m.MONITOR_RATE * 6,
        6,
        24,
    )
    assert content[36:40] == b"data"
    assert struct.unpack_from("<I", content, 40)[0] == frames * 6
    left, right = decode_monitor(lfe_out)
    main = slice(0, frames - int(0.02 * m.MONITOR_RATE))
    assert float(np.sqrt(np.mean(left[main] ** 2))) > 0.01
    assert np.allclose(left[main], right[main], atol=1e-6)

    # A front-left high-frequency tone keeps HRTF interaural level difference.
    hf = write_master(
        tmp_path / "fl-hf.wav", frames=frames, signals={"FL": _sine(5000.0, frames)}
    )
    hf_out = tmp_path / "state" / "fl-monitor.wav"
    m.render_monitor(hf, hf_out, hrtfs=fake_hrtfs())
    lf_left, lf_right = decode_monitor(hf_out)

    def energy(samples: np.ndarray) -> float:
        return float(np.sum(samples[main].astype(np.float64) ** 2))

    assert energy(lf_left) > 8.0 * energy(lf_right) > 0.0


def test_bass_and_limiter_are_continuous_across_render_boundaries(tmp_path, monkeypatch) -> None:
    frames = 60_000
    bass = _sine(52, frames, amplitude=0.85)
    # Summing correlated LFE and main-channel bass takes the monitor above
    # its limiter threshold at both FFT boundaries and one-second writes.
    master = write_master(
        tmp_path / "master.wav", frames=frames, signals={"LFE": bass, "FL": bass}
    )
    chunked = tmp_path / "chunked.wav"
    reference = tmp_path / "reference.wav"
    m.render_monitor(master, chunked, hrtfs=fake_hrtfs())
    monkeypatch.setattr(m, "_BLOCK_FRAMES", frames)
    monkeypatch.setattr(m, "_WRITE_BLOCK_FRAMES", frames)
    m.render_monitor(master, reference, hrtfs=fake_hrtfs())
    result = np.asarray(decode_monitor(chunked))
    assert np.max(np.abs(result)) == pytest.approx(m._LIMIT_THRESHOLD, abs=1e-5)
    assert np.allclose(result, decode_monitor(reference), atol=2e-6, rtol=0)
    with pytest.raises(m.MonitorError, match="cannot replace"):
        m.render_monitor(master, master, hrtfs=fake_hrtfs())
    assert m.validate_master(master) == master


def test_monitor_current_detects_missing_stale_and_corrupt_cache(tmp_path, monkeypatch) -> None:
    master = write_master(tmp_path / "master.wav", frames=2048)
    target = tmp_path / "monitor.wav"
    monkeypatch.setattr(m, "load_hrtfs", lambda **_kw: fake_hrtfs())
    m.ensure_monitor(master, target)
    assert m.monitor_is_current(master, target)

    # Master newer than the cached render marks the monitor stale.
    older = master.stat().st_mtime_ns - 10_000_000_000
    os.utime(target, ns=(older, older))
    assert not m.monitor_is_current(master, target)

    # Corrupting the monitor header invalidates it even if the size is right.
    target.write_bytes(b"\0" * target.stat().st_size)
    assert not m.monitor_is_current(master, target)
    assert not m.monitor_is_current(master, tmp_path / "neither.wav")


def test_ensure_monitor_reuses_cache_and_rerenders_when_stale(tmp_path, monkeypatch) -> None:
    master = write_master(tmp_path / "master.wav", frames=2048)
    target = tmp_path / "state" / "monitor.wav"
    calls = 0

    def load(**_kwargs):
        nonlocal calls
        calls += 1
        return fake_hrtfs()

    monkeypatch.setattr(m, "load_hrtfs", load)
    assert m.ensure_monitor(master, target) == target
    assert calls == 1

    monkeypatch.setattr(
        m, "load_hrtfs", lambda **_kw: pytest.fail("cached monitor was re-rendered")
    )
    assert m.ensure_monitor(master, target) == target

    older = master.stat().st_mtime_ns - 10_000_000_000
    os.utime(target, ns=(older, older))
    monkeypatch.setattr(m, "load_hrtfs", load)
    assert m.ensure_monitor(master, target) == target
    assert calls == 2
    assert m.monitor_is_current(master, target)


def test_render_monitor_honours_cancellation_without_partial_output(tmp_path) -> None:
    master = write_master(tmp_path / "master.wav", frames=4096)
    target = tmp_path / "state" / "monitor.wav"
    with pytest.raises(m.MonitorError, match="cancelled"):
        m.render_monitor(master, target, hrtfs=fake_hrtfs(), cancel=lambda: True)
    assert not target.exists()
    assert not list(target.parent.glob("*monitor*"))

    # Cancel after decoding, during the atomic output write.
    calls = 0

    def cancel_after_start() -> bool:
        nonlocal calls
        calls += 1
        return calls > 2

    with pytest.raises(m.MonitorError, match="cancelled"):
        m.render_monitor(master, target, hrtfs=fake_hrtfs(), cancel=cancel_after_start)
    assert calls > 2
    assert not target.exists()
    assert not list(target.parent.glob("*.tmp"))
    assert not list(target.parent.glob(".*.tmp"))


@pytest.mark.skipif(
    not SOFA.is_file(), reason="MIT KEMAR SOFA and libmysofa1 not installed"
)
def test_installed_sofa_hrtfs_are_complete_and_energy_normalised(tmp_path) -> None:
    hrtfs = m.load_hrtfs(sofa_path=SOFA)
    assert set(hrtfs) == set(m.SPEAKER_DIRECTIONS)
    energies = {
        name: float(np.sum(left.astype(np.float64) ** 2) + np.sum(right.astype(np.float64) ** 2))
        for name, (left, right) in hrtfs.items()
    }
    assert all(math.isfinite(value) and value > 0.0 for value in energies.values())
    assert energies["FL"] > 0.0
    for name, value in energies.items():
        assert value == pytest.approx(energies["FL"], rel=1e-4), name
    assert not np.array_equal(hrtfs["FL"][0], hrtfs["FL"][1])

    # End-to-end through libmysofa/ctypes with a tiny synthetic print.
    master = write_master(
        tmp_path / "master.wav",
        frames=4096,
        signals={"FL": _sine(1000.0, 4096), "FC": _sine(50.0, 4096)},
    )
    target = tmp_path / "monitor.wav"
    m.render_monitor(master, target, sofa_path=SOFA)
    assert m.monitor_is_current(master, target)
    left, right = decode_monitor(target)
    assert np.any(left != 0.0) or np.any(right != 0.0)

    with pytest.raises(m.MonitorError, match="SOFA HRTF file"):
        m.load_hrtfs(sofa_path=tmp_path / "missing.sofa")
