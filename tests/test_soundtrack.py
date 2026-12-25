"""Check the authored masters, independently of external renderers or playback hardware."""
from __future__ import annotations

import struct
from pathlib import Path
from xml.etree import ElementTree

import numpy as np
import pytest

from sonicfx.audio import monitor, test_signal
from sonicfx.pipewire import wiring

DIRECTORY = Path(__file__).resolve().parents[1] / "soundtrack"
PRINT = DIRECTORY / "Black-Meridian-7.1.4.wav"
MASTER = DIRECTORY / "Black-Meridian-ADM.wav"
RATE = 48_000
rendered = pytest.mark.skipif(
    not (PRINT.exists() or MASTER.exists()), reason="optional score assets not rendered"
)


def read_master(path, channels):
    chunks = {}
    with path.open("rb") as src:
        kind, size, wave = struct.unpack("<4sI4s", src.read(12))
        assert (kind, size + 8, wave) == (b"RIFF", path.stat().st_size, b"WAVE")
        while True:
            name, size = struct.unpack("<4sI", src.read(8))
            if name == b"data":
                break
            chunks[name] = src.read(size)
            src.seek(size % 2, 1)
        assert size == 128 * RATE * channels * 3
        assert struct.unpack_from("<HI", chunks[b"fmt "], 2) == (channels, RATE)
        assert struct.unpack_from("<H", chunks[b"fmt "], 14) == (24,)
        pcm = np.memmap(path, "u1", "r", offset=src.tell(), shape=(128 * RATE, channels, 3))
    return chunks, pcm


def unpack(block):
    # Sign-extend the three little-endian bytes without reading the rest of the score.
    return (
        block[..., 2].view("i1").astype(float) * 65536
        + block[..., 1].astype(float) * 256
        + block[..., 0]
    ) / 8388608


@rendered
def test_discrete_print_dynamics_and_lfe():
    chunks, pcm = read_master(PRINT, 12)
    assert struct.unpack_from("<I", chunks[b"fmt "], 20) == (0x2D63F,)
    for end in (40, 90, 114):
        assert not pcm[end * RATE - RATE // 2:end * RATE].any()
    intro = unpack(pcm[2 * RATE:5 * RATE])
    arrival = unpack(pcm[90 * RATE:94 * RATE])
    assert np.std(arrival) > 10 * np.std(intro) > 0
    assert np.std(arrival, axis=0).min() > .001
    # No duplicated front or height feeds; no full-band audio leaking to LFE.
    corr = np.corrcoef(arrival.T)
    assert np.max(np.abs(corr - np.eye(12))) < .95
    sub = np.abs(np.fft.rfft(arrival[:, 3] * np.hanning(len(arrival)))) ** 2
    assert sub[20 * 4:80 * 4].sum() > .95 * sub.sum()
    assert sub[120 * 4:].sum() < .001 * sub.sum()
    _, master = read_master(MASTER, 18)
    assert np.max(np.abs(unpack(master[90 * RATE:94 * RATE, 3]) - arrival[:, 3])) < 2e-7


@rendered
def test_adm_links_and_active_object_paths():
    chunks, pcm = read_master(MASTER, 18)
    assert struct.unpack_from("<HH", chunks[b"chna"]) == (18, 18)
    tree = ElementTree.fromstring(chunks[b"axml"])
    tracks = tree.findall(".//{*}audioTrackUID")
    assert len(tracks) == 18
    for i, uid in enumerate(tracks):
        row = struct.unpack_from("<H12s14s11sx", chunks[b"chna"], 4 + 40 * i)
        assert row == (
            i + 1, uid.attrib["UID"].encode(),
            uid.findtext("{*}audioTrackFormatIDRef").encode(),
            uid.findtext("{*}audioPackFormatIDRef").encode(),
        )
    channels = tree.findall(".//{*}audioChannelFormat")
    assert [c.attrib["typeDefinition"] for c in channels] == ["DirectSpeakers"] * 10 + [
        "Objects"
    ] * 8
    for index, channel in enumerate(channels[10:], 10):
        poses = [tuple(float(p.text) for p in block.findall("{*}position")) for block in channel]
        if index < 14:
            assert len(poses) == 1 and poses[0][2] == 1
        else:
            assert len(set(poses)) > 30
            assert np.ptp(poses, axis=0).min() > .7
        assert np.std(unpack(pcm[::512, index])) > .0001


@rendered
def test_player_pins_verified_output_and_refuses_adm_or_stale_device(monkeypatch, tmp_path):
    player = test_signal.TestSignalPlayer(tmp_path)
    launched = []
    monkeypatch.setattr(player, "_start", lambda cmd, args, **kw: launched.append((cmd, args)))
    sink = wiring.SinkInfo("alsa_output.avr", 93, "AVR", channels=12, discrete_714=True)
    monkeypatch.setattr(wiring, "list_sinks", lambda: [sink])
    monkeypatch.setattr(test_signal, "soundtrack_path", lambda: MASTER)
    with pytest.raises(test_signal.TestSignalError, match="PCM master"):
        player.play_soundtrack(sink.name, sink.serial)
    monkeypatch.setattr(test_signal, "soundtrack_path", lambda: PRINT)
    with pytest.raises(test_signal.TestSignalError, match="12 named"):
        player.play_soundtrack(sink.name, 92)
    assert not launched
    player.play_soundtrack(sink.name, sink.serial)
    [(cmd, args)] = launched
    assert cmd == "pw-play" and args[args.index("--target") + 1] == "93"
    assert args[args.index("--channel-map") + 1] == "FL,FR,FC,LFE,RL,RR,SL,SR,TFL,TFR,TRL,TRR"
    props = args[args.index("--properties") + 1]
    for key in ("stream.dont-remix", "node.dont-fallback", "node.dont-reconnect"):
        assert key + " = true" in props


@rendered
def test_print_qualifies_for_derived_headphone_monitor():
    assert monitor.validate_master(PRINT) == PRINT
    assert "soundtrack" not in monitor.monitor_path().parts
    assert not (DIRECTORY / monitor.MONITOR_FILENAME).exists()
