"""Offline sampler for Black Meridian. Pitches are MIDI keys, not the file's octave."""
from __future__ import annotations

import warnings
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

import numpy as np
from scipy import signal
from scipy.io import wavfile

RATE = 48_000
REVISION = "440300901dfe9275fd84e0b7763af1f8443ae62e"
BASE = f"https://raw.githubusercontent.com/sgossner/VSCO-2-CE/{REVISION}/"
CHOIR = (
    "https://raw.githubusercontent.com/peastman/sso/825e240ee518103e11903c49f42983914ed713cc/"
    "Sonatina%20Symphonic%20Orchestra/Samples-looped/"
)
PERC = "VSCO 1 Percussion/"
PATCHES = {
    # Instrument, root pitches, sample path. Alternate bows/takes on repeated notes.
    "horn": ("G1 A#1 D2 F2 A2 C3", "Brass/F Horn/sus/MOHorn_sus_{}_v3_1"),
    "soft": ("G1 D2 A2 C3", "Brass/F Horn/sus/MOHorn_sus_{}_v1_1"),
    "horn_hit": ("A#1 D2 F2 A2 C3 D4", "Brass/F Horn/stac/MOHorn_stac_{}_v3_rr@"),
    "bone": ("D#1 F1 A#1 D2 F2 C3", "Brass/Tenor Trombone/sus/tenortbn_sus_{}_v3_1"),
    "bone_hit": ("A#0 F1 A#1 F2", "Brass/Tenor Trombone/stac/tenortbn_stac_{}_v4_rr@"),
    "fall": ("G1 A#1 D2", "Brass/OldTrombone/Fall/Trombone_Fall_{}_1"),
    "tuba": ("A#0 D#1 F1 A#1", "Brass/Tuba/sus/Tuba3_sus_{}_v3_rr1_Mid"),
    "trumpet": ("A2 C3 D#3 G3 A#3 D4", "Brass/Trumpet/sus/Sum_SHTrumpet_sus_{}_v3_rr1"),
    "bass": ("A#0 D1 E1", "Strings/Solo Contrabass/Spic/BKCtbss_Spic_{}_v3_rr@"),
    "bow": ("E0 C1 E1 G#1", "Strings/Solo Contrabass/Trem/BKCtbss_Trem_{}_v2_rr1"),
    "cello": ("C1 E1 G1 B1 D2 F2 A2", "Strings/Cello Section/spic/spic_{}_v2_RR@"),
    "legato": ("C1 G1 D2 A2 C3", "Strings/Cello Section/susvib/susvib_{}_v3_1"),
    "viola": ("C2 E2 G2 B2 D3 F3 A3", "Strings/Viola Section/spic/Violas_spic_{}_v2_rr@"),
    "violin": ("G2 B2 D3 F#3 A3 C4 E4", "Strings/Violin Section/Spic/VlnEns_Spic_{}_v2_rr@"),
    "high": ("D3 A3 C4 E4 G4 B4 D5", "Strings/Violin Section/susVib/VlnEns_susVib_{}_v2"),
    "trem": ("G2 D3 A3 C4 E4 G4 D5", "Strings/Violin Section/Trem/VlnEns_Trem_{}_v2"),
    "men": ("g2 a#2 c3 d3 f3 a3 c4 d4 f4", "Chorus/chorus-male-{}"),
    "women": ("g4 a4 c5 d5 f5", "Chorus/chorus-female-{}"),
}
HITS = {
    "kettle": "Percussion/Timpani/Timpani1_Hit_v3_rr1_Sum",
    "roll": "Percussion/Timpani/Rolls/Timpani1_Roll_v5_rr1_Sum",
    "big": "Percussion/BDrumNewhit_v7_rr1_Sum",
    "skin": PERC + "drums/other/ethnic/giant/mallet/EthnicLargeMallet_hit_ff_@",
    "stick": PERC + "drums/other/ethnic/giant/sticks/EthnicLargeSticks_hit_f_@",
    "tenor": PERC + "drums/tenor/tenor_lower/tenor_fff_@",
    "snare": PERC + "drums/snare/drum3_marching/snare3_f_@",
    "anvil": "Percussion/Anvil_Hit1_v3_Sum",
    "crash": "Percussion/cymbal-crash1_ff_rr@",
    "gong": PERC + "varMetal/Gong/gong_hit_fff",
    "scrape": PERC + "varMetal/Cymbals/susp/susp_FX_scrape_continuous",
    "cresc": PERC + "varMetal/Cymbals/susp/susp_hit_softmall_roll2_cresc",
}


def key(name: str) -> int:
    # VSCO names middle C as C3; the chorus uses c4.
    base = 12 if name.islower() else 24
    return base + int(name[-1]) * 12 + "C D EF G A B".index(name[0].upper()) + ("#" in name)


def paths():
    for pitches, template in PATCHES.values():
        for pitch in pitches.split():
            yield template.format(pitch)
    yield from HITS.values()


def fetch(cache: Path) -> None:
    def download(name):
        path = cache / name
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            url = CHOIR if name.startswith("Chorus/") else BASE
            with urlopen(url + quote(name), timeout=60) as response:
                data = response.read()
            if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
                raise ValueError(f"Expected a WAV sample: {name}")
            tmp = path.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(path)

    files = sorted({p.replace("@", take) + ".wav" for p in paths() for take in ("1", "2")})
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(download, files))


def level(x):
    """Normalise the loudest 50 ms; retain transient shape and natural decay."""
    window = min(len(x), RATE // 20)
    blocks = x[:len(x) // window * window].reshape(-1, window)
    return x / np.sqrt(np.mean(blocks**2, axis=1).max())


@lru_cache(maxsize=160)
def sample(path: Path):
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", "Chunk .* not understood", wavfile.WavFileWarning)
        rate, raw = wavfile.read(path)
    x = raw.astype(np.float32)
    if x.ndim == 2:
        x = x.mean(axis=1)
    x = signal.sosfilt(signal.butter(2, 26, "high", fs=rate, output="sos"), x)
    start = np.argmax(np.abs(x) > np.max(np.abs(x)) * 0.025)
    return rate, level(x[max(0, start - int(rate * 0.007)):]).astype(np.float32)


def voice(cache, patch, pitch, length, take=1):
    """One independent point source. Pitch for unpitched drums is a semitone offset."""
    if patch in HITS:
        path, root = HITS[patch], 0
    else:
        notes, pattern = PATCHES[patch]
        note = min(notes.split(), key=lambda n: abs(pitch - key(n)))
        path, root = pattern.format(note), key(note)
    rate, x = sample(cache / (path.replace("@", str(take)) + ".wav"))
    if patch in ("men", "women"):
        x = x[int(rate * 0.65):]
    speed = rate / RATE * 2 ** ((pitch - root) / 12)
    if speed > 1.04:
        x = signal.sosfilt(signal.butter(6, 0.95 / speed, output="sos"), x)
    ticks = np.arange(min(round(length * RATE), int(len(x) / speed))) * speed
    return np.interp(ticks, np.arange(len(x)), x).astype(np.float32)
