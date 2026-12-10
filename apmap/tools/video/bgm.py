"""使用合成音色生成原创双声道配乐。"""
import argparse
from pathlib import Path
import wave

import numpy as np

RATE = 48000
BEAT = .6
CHORDS = ((53, 57, 60, 64), (55, 59, 62, 64), (52, 55, 59, 62), (57, 60, 64, 67))


def clock(seconds):
    return np.arange(round(seconds * RATE)) / RATE


def tone(note, t, phase=0):
    return np.sin(2 * np.pi * 440 * 2 ** ((note - 69) / 12) * t + phase)


def add(mix, start, signal, pan=0):
    index = round(start * RATE)
    length = min(len(signal), len(mix) - index)
    angle = (pan + 1) * np.pi / 4
    mix[index:index + length] += signal[:length, None] * [np.cos(angle), np.sin(angle)]


def synthesize(seconds=62):
    rng = np.random.default_rng(814)
    mix = np.zeros((round(seconds * RATE), 2))
    for bar in range(int(np.ceil(seconds / (4 * BEAT)))):
        start = bar * 4 * BEAT
        chord = CHORDS[bar % len(CHORDS)]
        t = clock(4 * BEAT + .45)
        envelope = np.minimum(t / .33, 1) * np.clip((t[-1] - t) / .5, 0, 1)
        for voice, note in enumerate(chord):
            detune = rng.uniform(.025, .065)
            pad = (tone(note, t) + .65 * tone(note + detune, t, 1)
                   + .13 * tone(note + 12, t))
            add(mix, start, .042 * envelope * pad, (voice - 1.5) * .39)
        t = clock(.48)
        for step, voice in enumerate((0, 2, 1, 3, 2, 1, 3, 2)):
            at = start + (step * .5 + (.035 if step % 2 else 0)) * BEAT
            if at >= seconds:
                break
            note = chord[voice] + 12
            pluck = (tone(note, t) * np.exp(-8 * t)
                     + .25 * tone(note + 12, t) * np.exp(-21 * t))
            pluck *= np.minimum(t / .009, 1) * np.clip((t[-1] - t) / .08, 0, 1)
            add(mix, at, .105 * pluck, -.25 if step % 2 else .25)
            if at + .19 < seconds:
                add(mix, at + .19, .021 * pluck, .52 if step % 2 else -.52)
            if bar >= 1:
                th = clock(.085)
                noise = rng.normal(size=len(th))
                noise = np.convolve(np.diff(noise, prepend=0), [.25, .5, .25], mode="same")
                add(mix, at, (.022 if step % 2 else .012) * noise * np.exp(-55 * th)
                    * np.minimum(th / .004, 1), .3)
                if step in (0, 4, 7):
                    tk = clock(.25)
                    phase = 51 * tk + 1.9 * (1 - np.exp(-33 * tk))
                    kick = np.sin(2 * np.pi * phase) * np.exp(-16 * tk)
                    add(mix, at, .17 * kick * np.minimum(tk / .005, 1))
    t = clock(seconds)
    mix *= (np.clip(t / 1.5, 0, 1) * np.clip((seconds - t) / 3, 0, 1))[:, None]
    # 这组音色和节奏的 -18.2 dBFS RMS 实测约为 -16 LUFS。
    gain = 10 ** (-18.2 / 20) / np.sqrt(np.mean(mix ** 2))
    mix *= min(gain, .94 / np.max(np.abs(mix)))
    return mix


def write(out):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out), "wb") as wav:
        wav.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(np.round(32767 * synthesize()).astype("<i2").tobytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    write(parser.parse_args().out)
