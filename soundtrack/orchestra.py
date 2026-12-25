"""Offline scoring stage. Sources go to bed seats, overhead spots or timed ADM paths."""
from __future__ import annotations

import math

import numpy as np
from scipy import signal
from scipy.ndimage import maximum_filter1d, uniform_filter1d

from .instruments import RATE, level, voice
from .master import MOVERS, TRACKS

L, R, C, SUB, LS, RS, LR, RR, TL, TR, FLIGHT_L, FLIGHT_R, BACK_L, BACK_R = range(14)
BLADE, THUNDER, ASH, CALL = range(14, 18)
TAU = 2 * math.pi


def hz(note):
    return 440 * 2 ** ((note - 69) / 12)


def seconds(length):
    return np.arange(round(length * RATE)) / RATE


def ramp(x, attack, release):
    """Raised-cosine edges; never truncate a pitched sample at full amplitude."""
    for side, duration in ((x, attack), (x[::-1], release)):
        n = min(len(x), round(duration * RATE))
        side[:n] *= np.sin(np.linspace(0, math.pi / 2, n)) ** 2
    return x


def filter_audio(x, kind, cutoff, order=2):
    sos = signal.butter(order, cutoff, kind, output="sos", fs=RATE)
    return signal.sosfilt(sos, x).astype(np.float32)


def oscillator(frequency):
    return np.sin(np.cumsum(frequency, dtype=np.float64) * (TAU / RATE))


class Stage:
    def __init__(self, cache, length):
        self.cache = cache
        self.rng = np.random.default_rng(4517)
        self.audio = np.zeros((TRACKS, length * RATE), np.float32)
        self.hall = np.zeros(length * RATE, np.float32)
        self.paths = {name: [] for name in MOVERS}
        self.takes = {}

    def noise(self, length, low, high):
        white = self.rng.standard_normal(round(length * RATE), dtype=np.float32)
        return level(filter_audio(white, "bandpass", (low, high)))

    def put(self, track, at, x, gain, send=0.24):
        start = round(at * RATE)
        stop = min(start + len(x), len(self.hall))
        if start < 0 or stop <= start:
            raise ValueError(f"Source outside score: {at}")
        part = x[:stop - start] * gain
        self.audio[track, start:stop] += part
        if send and track != SUB:
            self.hall[start:stop] += part * send

    def move(self, track, at, x, gain, path, send=0.22):
        self.paths[MOVERS[track - BLADE]].append(
            (round(at * 1000), round((at + len(x) / RATE) * 1000), path)
        )
        self.put(track, at, x, gain, send)

    def play(self, part, track, at, pitch, length, gain, *, fade=None, send=0.24, swell=0):
        take = self.takes.get(part, 1)
        self.takes[part] = 3 - take
        pitch += self.rng.normal(0, 0.035)
        x = voice(self.cache, part, pitch, length, take)
        attack, release = fade or (0.004, min(0.13, length * 0.31))
        if swell:
            x *= np.linspace(1 - swell, 1, len(x))
        self.put(track, at, ramp(x, attack, release), gain * self.rng.uniform(.94, 1.06), send)

    def rumble(self, at, root, length, power):
        """Distinct low drone, beating overtones in the hall, and dedicated subharmonic."""
        t = seconds(length)
        f = hz(root)
        for track, drift in ((L, -0.23), (R, 0.21), (LR, -0.51), (RR, 0.62)):
            phase = TAU * (f + drift) * t + 0.18 * np.sin(TAU * t * (0.24 + 0.2 * drift))
            bow = np.sin(phase) + .32 * np.sin(2 * phase) + .15 * np.sin(3 * phase)
            bow += .12 * self.noise(length, 54, 235)
            bow *= .80 + .2 * np.sin(t * (2.65 + drift))
            self.put(track, at, ramp(bow, .75, .6), power * (.64 if track > C else 1))
        sub = oscillator(f / 2 + 0.32 * np.cos(t * 1.1))
        self.put(SUB, at, ramp(sub, .7, .55), power * .82)

    def impact(self, at, root, power, length=3.4):
        """Descending pressure pulse, distorted low brass-like rip and breaking stone."""
        t = seconds(length)
        f = hz(root) / 2
        sub = oscillator(f + 42 * np.exp(-t * 17) - 5 * t / length)
        sub *= np.exp(-t * 2.95 / length)
        self.put(SUB, at, ramp(sub, .013, .3), .96 * power)
        for track, delta in ((L, -0.35), (R, 0.37), (C, 0.0)):
            pitch = 2 * f + delta + 78 * np.exp(-t * 15) - 4 * t / length
            edge = self.noise(length, 120, 3200) * np.exp(-t * 9)
            body = np.tanh(1.95 * oscillator(pitch) + .63 * oscillator(1.498 * pitch) + edge)
            body += self.noise(length, 53, 175) * .35
            body *= np.exp(-t * 4.8 / length)
            self.put(track, at, ramp(body, .004, .23), power * (.65 if track == C else .9))
        for i, track in enumerate((RS, LS, BACK_L, BACK_R, LR, RR)):
            crack = self.noise(length, 130, 5100 - 550 * i)
            crack *= np.exp(-t * (3.5 + i)) + .27 * np.exp(-t * 1.25)
            self.put(track, at + .038 + i * .021, ramp(crack, .002, .2), power * .21)

    def storm(self, at, length, power, direction):
        """Multiple lightning cracks followed by a rolling, travelling low front."""
        t = seconds(length)
        grain = self.noise(length, 58, 480) + .85 * self.noise(length, 39, 112)
        crack = self.noise(length, 190, 4800)
        front = np.zeros_like(t)
        for offset, amp in ((0, 1), (.14, .54), (.39, .39), (1.04, .47), (1.74, .29)):
            age = np.maximum(0, t - offset)
            e = (1 - np.exp(-age * 145)) * amp
            front += e * (grain * np.exp(-age * 1.42) + crack * .57 * np.exp(-age * 9))
        front += grain * .36 * np.sin(t * 2.21) ** 2
        d = direction
        self.move(THUNDER, at, ramp(front, .005, length * .6), power, [
            (d, -.95, .15), (d, -.3, .93), (0, .23, 1), (-d, .75, .64), (-d, 1, .1)
        ], send=.43)
        self.put(SUB, at + .08, ramp(self.noise(length, 28, 53), .08, length * .8), power * .48)

    def sweep(self, end, length, power, direction):
        """Accelerating Doppler fly-by, from behind the seats over the screen."""
        t = seconds(length)
        p = t / length
        turn = np.tanh((p - .72) * 12)
        whine = oscillator((200 - 88 * turn) * (1 + .018 * np.sin(18 * t)))
        streak = .46 * whine + self.noise(length, 100, 650)
        streak += self.noise(length, 650, 7100) * p * .64
        streak *= 1 / (1 + (6 * (p - .72)) ** 2)
        d = direction
        self.move(BLADE, end - length, ramp(streak, .22, .15), power, [
            (-d, -1, 0), (-d, -.9, .64), (-d * .55, -.6, 1), (0, .05, 1),
            (d * .65, .72, .84), (d, 1, 0)
        ])

    def rise(self, end, length, power, direction):
        """Counter-rotating cyclic pitch rise and reversed suspended metal."""
        t = seconds(length)
        p = t / length
        lift = np.zeros_like(t)
        for octave in range(-2, 5):
            log_f = octave + p + p**3
            weight = np.exp(-.48 * (log_f - 1.63)**2)
            lift += weight * oscillator(73.42 * 2**log_f)
        lift += self.noise(length, 140, 4700) * p**2 * 1.9
        lift *= p ** 1.55
        d = direction
        self.move(ASH, end - length, ramp(lift, .12, .055), power, [
            (d, 1, 0), (d, 0, .35), (.4 * d, -1, .65), (-d, -.75, .97),
            (-d, .7, 1), (.5 * d, 1, 1), (d, -.5, 1), (0, .95, .08)
        ])
        for i, track in enumerate((FLIGHT_L, BACK_R, FLIGHT_R, BACK_L)):
            x = voice(self.cache, "crash", -11 + 3 * i, length * (.65 + .1 * i), 1 + i % 2)
            self.put(track, end - len(x) / RATE, ramp(x[::-1], .6, .04), .57 * power)
        self.play("roll", C, end - length, -4, length, power * 1.4, swell=.96)

    def choir(self, at, notes, length, power, *, swell=.35):
        """Split opposite ranks across stage and galleries; don't copy a summed choir."""
        for i, note in enumerate(notes):
            upper = note >= 66
            part = "women" if upper else "men"
            seat = (L, R, C, R, L)[i]
            far = (RS, LS, RR, LR, RS)[i]
            attack = min(length * .22, .1 + swell * .34)
            for track, detune, gain, lag in ((seat, -.06, .86, 0), (far, .08, .63, .054)):
                self.play(part, track, at + lag + .017 * i, note + detune, length,
                          power * gain * (.72 if upper else 1), send=.46, swell=swell,
                          fade=(attack, min(.4, length * .31)))
            if upper:
                self.play(part, (TL, TR)[i % 2], at + .11, note - .14, length,
                          power * .43, fade=(attack, .35), swell=.68)

    def brass(self, at, root, top, length, power, *, accent=False):
        """Antiphonal horns, tuba and low trombone spread; a biting upper double."""
        hit = length < .68
        bone, horn = ("bone_hit", "horn_hit") if hit else ("bone", "horn")
        for i, (patch, track, pitch, weight) in enumerate((
            ("tuba", C, root, .91), (bone, L, root + .04, .93),
            (bone, R, root + 7, .81), (horn, L, top, .89),
            (horn, R, top - .09, .79), (horn, LS, top + .12, .48),
            (bone, C, top - 12, .57), ("trumpet", R, top + 12, .29 if accent else .12),
        )):
            lag = self.rng.uniform(-.009, .012) + .004 * i
            self.play(patch, track, at + lag, pitch, length, power * weight,
                      send=.29, swell=0 if hit else .18)
        if accent:
            self.play("horn_hit", RS, at + .043, top, .74, .68 * power)
            self.play("bone_hit", C, at + .01, root, .53, power * .7)
            self.play("fall", LR, at + length * .71, root + 7, .81, power * .34, send=.5)

    def drum(self, at, power, hand, *, big=False):
        """A flam of two giants, low toms and a pair of distant answering sticks."""
        a, b, c, d = (L, R, LS, RR) if hand else (R, L, RS, LR)
        self.play("skin", a, at, -5.7, 1.6, power, send=.2)
        self.play("tenor", b, at + .017, -3.2, 1.2, .69 * power)
        self.play("stick", c, at + .033, .8, .93, .54 * power)
        self.play("tenor", d, at + .062, -7, 1.18, .36 * power)
        if big:
            self.play("big", C, at, -2.3, 2.1, 1.03 * power)
            self.play("kettle", b, at + .008, -4, 1.58, .73 * power)
            self.play("snare", c, at + .009, -6, .75, .48 * power)
            t = seconds(.84)
            thump = oscillator(41 + 61 * np.exp(-35 * t)) * np.exp(-5 * t)
            self.put(SUB, at + .005, ramp(thump, .007, .16), .57 * power)

    def finish(self, silences):
        """Independent diffuse returns, fixed cinematic headroom and linked peak control."""
        # Synthetic scoring stage: predelay, sparse early wall returns, a high-frequency
        # tail that dies before the low one. No hall signal is ever sent into the LFE.
        send = filter_audio(self.hall, "highpass", 135)
        t = seconds(4.8)
        returns = (.14, .14, .066, 0, .216, .216, .23, .23, .102, .102, .16, .16, .19, .19)
        for track, gain in enumerate(returns):
            if not gain:
                continue
            delay = self.rng.uniform(.022, .065)
            age = np.maximum(t - delay, 0)
            white = self.rng.standard_normal(len(t))
            ir = white * np.exp(-age * 3.6) + .73 * filter_audio(
                white, "lowpass", 2250
            ) * np.exp(-age * 1.52)
            ir *= 1 - np.exp(-age * 52)
            ir /= np.sqrt(np.sum(ir**2))
            for offset, scale in ((0, .36), (.018, -.29), (.049, .21), (.089, .19)):
                ir[round((delay + offset) * RATE)] += scale
            wet = signal.oaconvolve(send, ir.astype(np.float32))[:len(send)]
            self.audio[track] += filter_audio(wet, "lowpass", 6350) * gain

        for track, x in enumerate(self.audio):
            if track == SUB:
                x[:] = 1.17 * filter_audio(filter_audio(x, "high", 19, 4), "low", 94, 8)
            else:
                x[:] = filter_audio(x, "high", 40 if track < 8 else 72)
        # Cuts are performed *after* the hall returns. The silence is part of the score.
        for start, end in silences:
            i, j = round(start * RATE), round(end * RATE)
            for x in self.audio:
                ramp(x[:i], 0, .075)
                x[i:j] = 0
                ramp(x[j:], .003, 0)
        for x in self.audio:
            ramp(x, .2, 2.65)

        # One envelope on the entire scene; individual object levels never pump
        # independently of their surroundings. 1 ms blocks, 8 ms lookahead.
        per_ms = RATE // 1000
        frames = self.audio.reshape(TRACKS, -1, per_ms)
        peaks = np.maximum(frames.max(axis=(0, 2)), -frames.min(axis=(0, 2)))
        reduction = np.minimum(1, 4.65 / np.maximum(.01, peaks))
        held = -maximum_filter1d(-reduction, 80, origin=31)
        gain = uniform_filter1d(held, 15)
        envelope = np.interp(np.arange(len(send)) / per_ms, np.arange(len(gain)), gain)
        self.audio *= envelope / 6.72
        return self.audio
