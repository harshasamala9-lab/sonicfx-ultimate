"""Black Meridian — original cue for spatial orchestra, chorus and four moving effects.

From the repository root: python -m soundtrack.render --fetch --renderer /path/to/ear-render
"""
from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from .instruments import fetch, voice
from .master import ADM, SURROUND, render, write_adm
from .orchestra import (
    BACK_L,
    BACK_R,
    BLADE,
    C,
    CALL,
    FLIGHT_L,
    FLIGHT_R,
    L,
    LR,
    LS,
    R,
    RR,
    RS,
    TL,
    TR,
    Stage,
    ramp,
    seconds,
)

DURATION = 128
CUTS = ((0, 1.05), (39.04, 40), (88.82, 90), (112.54, 114))


def summons(s, at, length, note, gain, direction):
    """The call begins offstage, rises, then falls towards the screen."""
    d = direction
    x = voice(s.cache, "soft", note, length)
    x *= np.linspace(.35, 1.0, len(x))
    s.move(CALL, at, ramp(x, .18, .39), gain, [
        (d, -1, .04), (d, -.42, .26), (.65 * d, 0, .72),
        (-.2 * d, .68, .87), (-.78 * d, 1, .1)
    ], send=.67)


def omen(s):
    # Cold bow noise circles a stationary, detuned D. A nearly inaudible octave
    # opens up above the listener long before there's a recognisable orchestra.
    for i, track in enumerate((BACK_R, BACK_L, TL, TR, FLIGHT_R, FLIGHT_L)):
        at = 1.06 + i * .54
        t = seconds(17)
        air = s.noise(17, 390 + 93 * i, 3400 + 275 * i)
        air *= (.63 + .31 * np.cos(t * .9 + i)) * (.4 + .6 * t / 17)
        s.put(track, at, ramp(air, 1.45, 3), .011, send=.51)
    scrape = voice(s.cache, "scrape", -11, 5.8)
    s.move(BLADE, 2.3, ramp(scrape, 1.17, 1.8), .057, [
        (-1, .4, .48), (-1, -.91, 1), (.25, -1, .97), (1, .1, .85)
    ], send=.72)
    s.play("trem", LS, 3.65, 81, 5.85, .029, fade=(2, 1.27))
    s.play("high", RR, 4.81, 82, 4, .019, fade=(1.8, 1.1))
    s.rumble(5.42, 38, 13.3, .086)
    s.storm(8.39, 6.8, .12, 1)
    s.play("gong", LR, 8.67, -12, 9.5, .098, send=.72)
    s.play("bow", C, 9.09, 38, 6.87, .13, fade=(1.68, .98))
    # The minor second and falling tritone form the recurring D – Eb – A call.
    summons(s, 11.2, 2.66, 50, .145, -1)
    s.play("soft", R, 13.91, 51, .92, .119, send=.73)
    s.play("legato", L, 14.72, 45, 4.39, .122, fade=(.26, .8), send=.7)
    for offset, weight in ((0, .19), (.43, .096), (2.61, .27), (3.03, .12)):
        s.drum(15.13 + offset, weight, offset > 1, big=weight > .14)
    s.choir(16.45, (50, 57, 63), 3.78, .076, swell=.8)
    s.sweep(20.18, 2.03, .17, 1)


def pursuit(s, at, bar, root, n, gain, density):
    """Bowed pedal in 3+3+2 against the duple low drum. Inner voices slip a semitone."""
    step = bar / 16
    # Different bowings and rests on each pass; the last four steps answer the call.
    lower = (
        (0, 0, 7, 0, 1, 7, 0, -1), (0, 7, 12, 1, 0, 7, 0, 1),
        (0, 0, 7, 12, 7, 0, 1, 7), (0, 7, 0, 0, 12, 10, 8, 7),
    )[n % 4]
    for i, interval in enumerate(lower):
        accent = i in (0, 3, 6)
        if density == 0 and not accent:
            continue
        t = at + i * 2 * step + s.rng.uniform(-.008, .008)
        g = gain * (1 if accent else .62)
        s.play("cello", R, t, root + interval, step * 2.4, g, send=.19)
        if accent:
            s.play("bass", L, t + .011, root, .49, g * 1.09)
            s.play("viola", LS, t + .021, root + 12 + interval, .29, g * .48)
        if density >= 2:
            j = (i + n) % 8
            upper = (12, 19, 12, 20, 19, 12, 13, 19)[j]
            s.play("viola", L, t + step, root + upper, step * 1.79, g * .86)
        if density >= 3:
            pitch = (24, 24, 31, 25, 24, 19, 25, 24)[i]
            s.play("violin", L if n % 2 else R, t, root + pitch, .24, g * .72)
            if n % 4 == 3 or i > 4:
                s.play("violin", RS, t + step, root + pitch + 7, .18, g * .48)


def advance(s):
    # 96 bpm, eight bars. Three distant impacts draw successively closer.
    for n, root in enumerate((38, 38, 39, 38, 34, 35, 37, 38)):
        at = 20 + 2.5 * n
        g = .33 + .061 * n
        pursuit(s, at, 2.5, root, n, .32 * g, n // 2)
        if n in (0, 3, 6):
            s.impact(at, root, g * .68, 2.7)
            s.brass(at, root, root + 12, 1.88, g * .41)
        if n in (1, 2, 4, 5):
            s.play("bow", L, at, root, 2.73, .26 * g, swell=.35)
            s.play("trem", R, at, root + 24, 2.53, .141 * g, swell=.63)
        for pos in ((0, 6) if n < 4 else (0, 3, 6, 7)):
            s.drum(at + pos * .3125, g * (.68 if pos == 0 else .43), pos % 2, big=pos == 0)
    s.storm(24.93, 4.8, .18, -1)
    s.choir(29.72, (46, 53, 58, 65), 2.74, .13)
    s.choir(32.2, (47, 54, 62, 69), 2.88, .165)
    summons(s, 31.25, 3.56, 57, .24, 1)
    s.sweep(35.25, 2.21, .29, -1)
    s.rise(39.03, 4.48, .295, -1)
    s.play("trem", L, 35.2, 74, 3.83, .23, swell=.85)
    s.play("trem", R, 36, 75, 3.05, .18, swell=.95)
    s.brass(37.5, 38, 57, 1.5, .33, accent=True)
    s.sweep(39.27, 1.39, .32, 1)


def breach(s, at, root, power):
    s.impact(at, root, power)
    s.play("gong", LR, at + .109, -5, 6.75, power * .38, send=.45)
    s.play("crash", L, at + .008, -4, 4.56, power * .28)
    s.play("crash", R, at + .046, .38, 4.67, power * .19)
    s.play("anvil", BACK_R, at + .073, -7, 2.4, power * .16, send=.57)
    s.play("big", RR, at + .081, -7, 2.8, power * .5)


def battalion(s):
    # 106 2/3 bpm. First statement at full scale, then suddenly no percussion.
    roots = (38, 39, 38, 36, 34, 39, 33, 37)
    calls = (50, 51, 45, 48, 53, 51, 52, 49)
    for n, (root, top) in enumerate(zip(roots, calls, strict=True)):
        at = 40 + 2.25 * n
        if n in (0, 4):
            breach(s, at, root, .81)
        pursuit(s, at, 2.25, root, n, .27, 2 + n % 2)
        s.brass(at, root, top, 1.54 if n % 2 == 0 else .56, .39, accent=n % 2 == 0)
        if n % 2:
            s.brass(at + .847, root, top + 1, .42, .26)
            s.brass(at + 1.403, root, top - 5, .83, .34)
        s.play("legato", RS, at + .022, top, 2.4, .185, swell=.38)
        for step in ((0, 6, 10, 12) if n % 2 == 0 else (0, 3, 6, 9, 10, 14)):
            s.drum(at + step * 2.25 / 16, .59 if step in (0, 10) else .31,
                   (n + step // 2) % 2, big=step in (0, 10))
    s.storm(40.18, 4.64, .28, 1)
    s.sweep(49.29, 1.93, .36, -1)
    s.choir(48.74, (46, 53, 62, 69), 2.46, .18)
    s.choir(51.05, (51, 58, 63, 67), 2.45, .19)
    s.choir(53.29, (45, 52, 58, 64), 2.37, .2)
    s.rise(57.98, 2.83, .26, 1)
    s.play("anvil", C, 58, -12, 3.81, .25, send=.83)
    s.choir(58.16, (50, 57, 65, 74), 3.86, .177, swell=.56)
    s.choir(61.56, (51, 58, 63, 69), 4.28, .19, swell=.24)
    s.rumble(58, 38, 7.98, .169)
    summons(s, 59.4, 5.86, 50, .237, -1)
    s.play("cresc", TL, 61.9, -1, 4.35, .135, swell=.53)
    s.sweep(66.3, 2.95, .26, 1)


def ascent(s):
    # 120 bpm. One melodic line crosses from cellos to horns to high divided strings.
    roots = (38, 38, 39, 38, 34, 36, 39, 33, 34, 35, 37, 38)
    line = (57, 58, 51, 50, 53, 55, 58, 57, 62, 65, 67, 69)
    for n, (root, top) in enumerate(zip(roots, line, strict=True)):
        at = 66 + 2 * n
        g = .5 + .045 * n
        pursuit(s, at, 2, root, n, g * .328, min(3, 1 + n // 3))
        s.play("legato", R, at, top - 12, 2.2, .27 * g, swell=.25)
        s.play("high", L, at, top + 12, 2.16, .185 * g, fade=(.18, .32), swell=.5)
        if n in (0, 4, 8):
            s.impact(at, root, .62 * g)
            s.play("crash", LS, at, -6, 4.6, .23 * g)
        if n >= 3:
            s.brass(at, root, top - 12 if top > 64 else top, 1.86, .43 * g)
        if n in (5, 7, 9):
            s.brass(at + 1.52, root, root + 7, .34, .34)
        if n > 5:
            # The canopy answers the rising string line in the opposite direction.
            seat = (BACK_L, BACK_R, FLIGHT_R, FLIGHT_L)[n % 4]
            s.play("trem", seat, at + .18, top + 12, 1.88, .133 * g, swell=.66)
        for step in ((0, 6, 12) if n < 6 else (0, 3, 6, 8, 10, 12, 15)):
            strength = .65 if step in (0, 6) else .31
            s.drum(at + step * .125, strength * g, (step + n) % 2, big=strength > .5)
    s.storm(70.1, 5.2, .23, -1)
    s.choir(73.89, (46, 53, 58, 65), 4.12, .172)
    s.choir(77.66, (51, 58, 63, 70), 2.4, .194)
    s.choir(79.73, (45, 52, 58, 69), 2.45, .205)
    summons(s, 76.4, 4.59, 57, .31, 1)
    s.sweep(82.23, 1.8, .3, -1)
    s.rise(88.8, 7.1, .41, 1)
    s.sweep(89.08, 1.98, .43, 1)
    # Accelerando against a fixed pulse, pulling into the cut.
    for i, at in enumerate(84 + 4.74 * (1 - np.linspace(1, .07, 24)**1.47)):
        s.play("snare", (LR, RR, L, R)[i % 4], at, -3 + i * .19, .42, .12 + .012 * i)
    s.play("trem", TR, 84, 86, 4.75, .169, swell=.92)
    s.play("trem", TL, 84, 87, 4.75, .143, swell=.86)


def arrival(s):
    # 128 bpm, twelve bars. A broad doubled top line over half-time, asymmetric hits.
    # Bass, brass lead, inner choir, upper choir. The tritone returns at the cadence.
    harmony = (
        (38, 62, 53, 69), (39, 63, 58, 70), (38, 57, 53, 69), (38, 58, 55, 70),
        (34, 53, 50, 74), (36, 55, 51, 72), (39, 58, 55, 75), (33, 57, 52, 70),
        (38, 62, 53, 77), (39, 63, 58, 75), (34, 58, 53, 74), (33, 57, 51, 69),
    )
    bar = 1.875
    for n, (root, lead, middle, descant) in enumerate(harmony):
        at = 90 + bar * n
        if n % 4 == 0:
            breach(s, at, root, 1.04 if not n else .91)
        pursuit(s, at, bar, root, n, .31, 3)
        s.brass(at, root, lead, 1.78 if n % 4 != 3 else .61, .496, accent=n % 2 == 0)
        s.choir(at - .063, (root + 12, middle, lead, descant), 2.05, .298, swell=.13)
        s.play("high", L, at, descant, 2.04, .221, fade=(.1, .248))
        s.play("bow", R, at, root, 1.95, .19)
        # A delayed horn response across the upper balconies, passed to the choir.
        seat = (FLIGHT_R, BACK_R, BACK_L, FLIGHT_L)[n % 4]
        s.play("horn", seat, at + .16, lead - 12, 1.61, .142, fade=(.27, .33))
        s.play("women", (BACK_R, BACK_L)[n % 2], at + .34, descant, 1.71, .132, swell=.48)
        if n % 4 == 3:
            for j, interval in enumerate((1, -5)):
                s.brass(at + (6 + j * 5) * bar / 16, root, lead + interval, .46, .43,
                        accent=j == 1)
        hits = (0, 3, 6, 10, 12) if n % 2 == 0 else (0, 2, 6, 9, 12, 14, 15)
        for step in hits:
            power = {0: .83, 6: .62, 10: .71, 12: .59}.get(step, .32)
            s.drum(at + step * bar / 16, power, (n + step // 2) % 2, big=power >= .62)
        s.play("snare", LS if n % 2 else RS, at + bar / 2, -4, .69, .33)
    s.storm(90.05, 5.2, .36, 1)
    s.sweep(97.72, 2.52, .42, -1)
    summons(s, 94.34, 3.84, 62, .38, 1)
    s.storm(98.94, 4.44, .35, -1)
    s.rise(105, 3.55, .31, -1)
    s.sweep(105.15, 1.6, .39, 1)
    s.rise(112.51, 3.56, .37, 1)
    s.sweep(112.7, 1.57, .51, -1)

    # Last, much wider blow, with a bent brass tail and a single exposed minor second.
    breach(s, 114, 38, 1.22)
    s.storm(114.11, 7.5, .43, 1)
    s.brass(114, 38, 50, 3.55, .64, accent=True)
    s.drum(114, .96, False, big=True)
    s.choir(114, (38, 50, 57, 65, 74), 4.45, .32, swell=.08)
    s.play("fall", R, 116.86, 45, 1.1, .38, send=.71)
    s.rumble(114.39, 38, 10.16, .265)
    s.play("trem", BACK_L, 116, 75, 7.9, .078, fade=(1.2, 4.2), send=.71)
    summons(s, 117.11, 5.64, 50, .114, -1)
    s.play("gong", C, 117.68, -12, 10.21, .091, fade=(1.39, 5.1), send=.58)


def compose(cache):
    s = Stage(cache, DURATION)
    for scene in (omen, advance, battalion, ascent, arrival):
        scene(s)
    return s.finish(CUTS), s.paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache/sonicfx/meridian")
    parser.add_argument("--fetch", action="store_true", help="download missing instrument takes")
    parser.add_argument("--renderer", default="ear-render", help="EBU ADM Renderer executable")
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args()
    if args.fetch:
        fetch(args.cache)
    args.out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.out) as scratch:
        directory = Path(scratch)
        print("Scoring Black Meridian…", flush=True)
        audio, paths = compose(args.cache)
        write_adm(directory / ADM, audio, paths)
        del audio
        print("Rendering the object master to 7.1.4…", flush=True)
        render(directory, args.renderer)
        for name in (ADM, SURROUND):
            (directory / name).replace(args.out / name)
            print(args.out / name)


if __name__ == "__main__":
    main()
