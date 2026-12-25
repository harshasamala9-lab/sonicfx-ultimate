"""Write the object master and package the EBU renderer's 4+7+0 output as 7.1.4."""
from __future__ import annotations

import shutil
import struct
import subprocess
import wave
from pathlib import Path
from xml.etree import ElementTree as ET

import numpy as np

from .instruments import RATE

TITLE = "Black Meridian"
ADM = "Black-Meridian-ADM.wav"
SURROUND = "Black-Meridian-7.1.4.wav"
BED = (
    ("Left", "L", (-1, 1, 0)),
    ("Right", "R", (1, 1, 0)),
    ("Center", "C", (0, 1, 0)),
    ("LFE", "LFE", (-1, 1, -1)),
    ("LeftSideSurround", "Lss", (-1, 0, 0)),
    ("RightSideSurround", "Rss", (1, 0, 0)),
    ("LeftRearSurround", "Lrs", (-1, -1, 0)),
    ("RightRearSurround", "Rrs", (1, -1, 0)),
    ("LeftTopSurround", "Lts", (-1, 0, 1)),
    ("RightTopSurround", "Rts", (1, 0, 1)),
)
HEIGHTS = {
    "Vault FL": (-1, 1, 1), "Vault FR": (1, 1, 1),
    "Vault RL": (-1, -1, 1), "Vault RR": (1, -1, 1),
}
MOVERS = ("The blade", "Thunderhead", "Ash spiral", "The summons")
TRACKS = len(BED) + len(HEIGHTS) + len(MOVERS)


def timecode(ms):
    minutes, rest = divmod(ms, 60_000)
    return f"00:{minutes:02}:{rest // 1000:02}.{rest % 1000:03}00"


def blocks(moves, end_ms):
    """Encode timed paths as ADM interpolation targets, holding poses between passes."""
    cursor = 0
    for start, end, points in sorted(moves):
        if start < cursor or end > end_ms or start >= end:
            raise ValueError(f"Overlapping or out-of-range object pass: {start}–{end}")
        if start > cursor:
            yield cursor, start, points[0]
        # A short time grid keeps constant energy around corners even on fast passes.
        knots = np.linspace(start, end, len(points))
        times = np.linspace(start, end, max(2, round((end - start) / 60) + 1)).round()
        positions = np.column_stack([np.interp(times, knots, c) for c in zip(*points, strict=True)])
        cursor = start
        for tick, xyz in zip(times[1:], positions[1:], strict=True):
            yield cursor, int(tick), xyz
            cursor = int(tick)
    if cursor < end_ms:
        yield cursor, end_ms, points[-1]


def metadata(paths, end_ms):
    """One programme, one 7.1.2 DirectSpeakers pack and eight mono object packs."""
    xml = ET.Element("ebuCoreMain", xmlns="urn:ebu:metadata-schema:ebuCore_2016")
    sub = ET.SubElement
    adm = sub(sub(sub(xml, "coreMetadata"), "format"), "audioFormatExtended")
    start, end = timecode(0), timecode(end_ms)
    # Profile readers use the reserved programme name; the work title is in bext.
    programme = sub(adm, "audioProgramme", audioProgrammeID="APR_1001",
                    audioProgrammeName="Atmos_Master", start=start, end=end)
    contents = []
    for index, name in enumerate(("Score and room", "Vault and moving effects"), 1):
        cid = f"ACO_{0x1000 + index:04x}"
        sub(programme, "audioContentIDRef").text = cid
        content = sub(adm, "audioContent", audioContentID=cid, audioContentName=name)
        sub(content, "dialogue", mixedContentKind="0").text = "2"
        contents.append(content)

    chna = bytearray(struct.pack("<HH", TRACKS, TRACKS))
    channels, packs, streams, formats, uids = [], [], [], [], []
    names = [f"RoomCentric{n}" for n, _, _ in BED] + list(HEIGHTS) + list(MOVERS)
    for i, name in enumerate(names, 1):
        direct = i <= len(BED)
        label, kind = ("0001", "DirectSpeakers") if direct else ("0003", "Objects")
        number = i if direct else i - len(BED)
        code = f"{label}{0x1000 + number:04x}"
        pack_id = "AP_00011001" if direct else f"AP_{code}"
        uid, track, stream = f"ATU_{i:08x}", f"AT_{code}_01", f"AS_{code}"
        channel = f"AC_{code}"
        if i == 1 or not direct:
            oid = f"AO_{0x1000 + i:04x}"
            sub(contents[int(not direct)], "audioObjectIDRef").text = oid
            group = "Orchestra 7.1.2" if direct else name
            obj = sub(adm, "audioObject", audioObjectID=oid, audioObjectName=group,
                      start=start, duration=end)
            sub(obj, "audioPackFormatIDRef").text = pack_id
            pack = ET.Element("audioPackFormat", audioPackFormatID=pack_id,
                              audioPackFormatName=group, typeLabel=label, typeDefinition=kind)
            packs.append(pack)
        sub(obj, "audioTrackUIDRef").text = uid
        sub(pack, "audioChannelFormatIDRef").text = channel
        ch = ET.Element("audioChannelFormat", audioChannelFormatID=channel,
                        audioChannelFormatName=name, typeLabel=label, typeDefinition=kind)
        channels.append(ch)
        if direct:
            _, speaker, xyz = BED[i - 1]
            timeline = [(0, end_ms, xyz)]
        elif name in HEIGHTS:
            timeline = [(0, end_ms, HEIGHTS[name])]
        else:
            timeline = blocks(paths[name], end_ms)
        for j, (a, b, xyz) in enumerate(timeline, 1):
            block = sub(ch, "audioBlockFormat", audioBlockFormatID=f"AB_{code}_{j:08x}")
            if direct:
                sub(block, "speakerLabel").text = "RC_" + speaker
            else:
                block.attrib.update(rtime=timecode(a), duration=timecode(b - a))
            sub(block, "cartesian").text = "1"
            for axis, value in zip("XYZ", xyz, strict=True):
                sub(block, "position", coordinate=axis).text = f"{value:.5f}"
            if not direct:
                interp = "0" if j == 1 else "0.005208"
                sub(block, "jumpPosition", interpolationLength=interp).text = "1" if j == 1 else "0"

        pcm = {"formatLabel": "0001", "formatDefinition": "PCM"}
        fmt = ET.Element("audioTrackFormat", audioTrackFormatID=track,
                         audioTrackFormatName="PCM_" + name, **pcm)
        sub(fmt, "audioStreamFormatIDRef").text = stream
        formats.append(fmt)
        src = ET.Element("audioStreamFormat", audioStreamFormatID=stream,
                         audioStreamFormatName="PCM_" + name, **pcm)
        sub(src, "audioChannelFormatIDRef").text = channel
        sub(src, "audioPackFormatIDRef").text = pack_id
        sub(src, "audioTrackFormatIDRef").text = track
        streams.append(src)
        ref = ET.Element("audioTrackUID", UID=uid, sampleRate=str(RATE), bitDepth="24")
        sub(ref, "audioTrackFormatIDRef").text = track
        sub(ref, "audioPackFormatIDRef").text = pack_id
        uids.append(ref)
        chna.extend(struct.pack("<H12s14s11sx", i, uid.encode(), track.encode(), pack_id.encode()))

    adm.extend(packs + channels + streams + formats + uids)
    return ET.tostring(xml, encoding="utf-8", xml_declaration=True), bytes(chna)


def dbmd():
    """Authoring tool, 24 fps timeline, automatic trims and headphone modes off."""
    def segment(tag, body):
        checksum = (-len(body) - sum(body)) & 255
        return struct.pack("<BH", tag, len(body)) + body + bytes([checksum])

    info = bytearray(248)
    struct.pack_into("64s3B", info, 32, b"SonicFX offline score", 1, 0, 0)
    info[111] = 2
    trims = struct.pack("<IHB", 0xF8726FBD, TRACKS, 0) + (b"\1" + bytes(14)) * 9
    trims += bytes(125 + TRACKS)
    return struct.pack("<I", 0x01000006) + segment(9, info) + segment(10, trims) + b"\0"


def chunk(tag, data):
    return struct.pack("<4sI", tag, len(data)) + data + bytes(len(data) % 2)


def header(channels, frames, extra=b""):
    extensible = channels == 12
    align = channels * 3
    fmt = struct.pack("<HHIIHH", 0xFFFE if extensible else 1, channels, RATE,
                      RATE * align, align, 24)
    if extensible:
        # FL FR FC LFE BL BR SL SR TFL TFR TBL TBR, KSDATAFORMAT_SUBTYPE_PCM
        fmt += struct.pack("<HHI", 22, 24, 0x2D63F)
        fmt += bytes.fromhex("01000000 0000 1000 8000 00aa00389b71")
    data_size = frames * align
    chunks = chunk(b"fmt ", fmt) + extra + struct.pack("<4sI", b"data", data_size)
    return struct.pack("<4sI4s", b"RIFF", 4 + len(chunks) + data_size, b"WAVE") + chunks


def write_adm(path: Path, audio, paths):
    channels, frames = audio.shape
    if channels != TRACKS or frames % (RATE // 1000):
        raise ValueError("ADM requires the complete track set and whole millisecond duration")
    axml, chna = metadata(paths, frames * 1000 // RATE)
    bext = struct.pack("<256s32s32s10s8sQH254x", TITLE.encode(), b"SonicFX",
                       b"BlackMeridian01", b"2026-12-23", b"00:00:00", 0, 1)
    extra = chunk(b"bext", bext) + chunk(b"chna", chna) + chunk(b"axml", axml)
    rng = np.random.default_rng(24)
    with path.open("wb") as handle:
        handle.write(header(channels, frames, extra + chunk(b"dbmd", dbmd())))
        for start in range(0, frames, RATE):
            x = audio[:, start:start + RATE].T
            if not np.all(np.abs(x) < 1):
                raise ValueError(f"Invalid sample or overload at {start / RATE}s")
            # TPDF at the 24-bit LSB, preserving deliberately silent regions.
            dither = (rng.random(x.shape) - rng.random(x.shape)) * (x != 0)
            pcm = np.rint(x * 8388607 + dither).astype("<i4", order="C")
            handle.write(pcm.view("u1").reshape(-1, 4)[:, :3].tobytes())


def ear_input(source: Path, target: Path):
    """Adapt the two ADM profile differences documented in EBU Tech 3393.

    EAR rejects a stream referencing both its pack and its channel, and
    doesn't know the RC_LFE convention. Translate only metadata in scratch
    space; the track order, CHNA, audio samples and motion are preserved.
    """
    with source.open("rb") as src, target.open("wb") as out:
        src.seek(12)
        chunks = {}
        while True:
            tag, size = struct.unpack("<4sI", src.read(8))
            if tag == b"data":
                break
            chunks[tag] = src.read(size)
            src.seek(size % 2, 1)
        tree = ET.fromstring(chunks[b"axml"])
        for stream in tree.findall(".//{*}audioStreamFormat"):
            stream.remove(stream.find("{*}audioPackFormatIDRef"))
        lfe = tree.find(".//{*}audioChannelFormat[@audioChannelFormatName='RoomCentricLFE']")
        lfe.find(".//{*}speakerLabel").text = "LFE1"
        tag = lfe.tag.replace("audioChannelFormat", "frequency")
        ET.SubElement(lfe, tag, typeDefinition="lowPass").text = "120"
        extra = chunk(b"chna", chunks[b"chna"]) + chunk(b"axml", ET.tostring(tree))
        out.write(header(TRACKS, size // (3 * TRACKS), extra))
        shutil.copyfileobj(src, out)


def render(directory: Path, renderer: str):
    """Reference render from the actual ADM, including the moving objects."""
    source = directory / "ear-input.wav"
    ear_input(directory / ADM, source)
    rendered = directory / "ear-4+7+0.wav"
    subprocess.run([renderer, "-s", "4+7+0", "--strict", "--fail-on-overload",
                    source, rendered], check=True)
    with wave.open(str(rendered), "rb") as src, (directory / SURROUND).open("wb") as out:
        if (src.getnchannels(), src.getframerate(), src.getsampwidth()) != (12, RATE, 3):
            raise ValueError("Expected a 7.1.4 / 48 kHz / 24-bit EBU render")
        out.write(header(12, src.getnframes()))
        while block := src.readframes(RATE):
            # BS.2051 has sides before rears; WAVEFORMATEXTENSIBLE is the reverse.
            pcm = np.frombuffer(block, dtype="u1").reshape(-1, 12, 3)
            out.write(pcm[:, [0, 1, 2, 3, 6, 7, 4, 5, 8, 9, 10, 11]].tobytes())
