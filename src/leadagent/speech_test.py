"""Test sentences in phone quality, and how to score what speech-to-text made of them."""

from __future__ import annotations

import re
import subprocess
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

RATE = 8000
VOICES = ("Samantha", "Daniel", "Rishi")  # macOS voices: US, British and Indian English

# (what is said, the parts that must be right). Invented lead; 555-01xx numbers belong to nobody.
LINES: list[tuple[str, tuple[str, ...]]] = [
    ("Sure, I have a couple of minutes.", ()),
    ("Yes, I own the house. We bought it about six years ago.", ("six years",)),
    ("It's forty four ten North Seventh Street, Phoenix, Arizona.", ("forty four ten north seventh street", "phoenix")),
    ("No, it's eighteen twenty seven East Camelback Road, Phoenix, eight five oh one six.",
     ("eighteen twenty seven east camelback road", "eight five oh one six")),
    ("My bill is around two hundred thirty dollars a month, and three hundred ten in the summer.",
     ("two hundred thirty", "three hundred ten")),
    ("The roof is about twelve years old, and there's a little shade in the afternoon.", ("twelve years",)),
    ("You can reach me at six oh two, five five five, oh one four two.", ("six oh two five five five oh one four two",)),
    ("Could I do Tuesday the fourteenth at three thirty in the afternoon?", ("tuesday", "fourteenth", "three thirty")),
    ("I'd rather not be recorded, please.", ("not be recorded",)),
    ("Please stop calling me and take me off your list.", ("stop calling me",)),
    ("How much would solar actually save me?", ("solar",)),
    ("Is SunPeak the company that called me last week?", ("sunpeak",)),
]

_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
    "eighteen nineteen".split())}
_TENS = {w: 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_ORDINALS = {w: f"{i}th" for i, w in enumerate(
    "fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth fifteenth".split(), 4)}
_SAME = {"st": "street", "rd": "road", "ave": "avenue", "n": "north", "e": "east", "s": "south", "w": "west",
         "az": "arizona"}


def normalize(text: str) -> list[str]:
    """Words in one spelling, so that "$230" and "two hundred thirty dollars" are the same answer."""
    text = re.sub(r"\$\s?([\d,.]*\d)", r"\1 dollars", text.lower())
    text = re.sub(r"(?<=\d)[,:](?=\d)", "", text).replace("sun peak", "sunpeak")
    words = re.sub(r"[^\w\s]", " ", re.sub(r"['’]", "", text)).split()
    out: list[str] = []
    run: list[str] = []  # digits said one after another: 44 10, 6 0 2

    def close() -> None:
        if run:
            out.append("".join(run))
            run.clear()

    i = 0
    while i < len(words):
        w = _SAME.get(words[i], words[i])
        after = words[i + 1] if i + 1 < len(words) else ""
        number = _UNITS.get(w, _TENS.get(w))
        if w.isdigit():
            run.append(w)
        elif w in ("oh", "o") and (run or after in _UNITS) and (after in _UNITS or after in ("oh", "o") or run):
            run.append("0")
        elif number is not None:
            if w in _TENS and 1 <= _UNITS.get(after, 0) <= 9:
                number, i = number + _UNITS[after], i + 1
            elif after == "hundred":
                number, i = number * 100, i + 1
                rest = words[i + 1:i + 4]
                if rest[:1] == ["and"] and len(rest) > 1 and (rest[1] in _UNITS or rest[1] in _TENS):
                    rest, i = rest[1:], i + 1
                if rest and rest[0] in _TENS:
                    number, i = number + _TENS[rest[0]], i + 1
                    rest = rest[1:]
                    if rest and 1 <= _UNITS.get(rest[0], 0) <= 9:
                        number, i = number + _UNITS[rest[0]], i + 1
                elif rest and rest[0] in _UNITS:
                    number, i = number + _UNITS[rest[0]], i + 1
            run.append(str(number))
        else:
            close()
            out.append(_ORDINALS.get(w, w))
        i += 1
    close()
    return out


def word_errors(said: str, heard: str) -> tuple[int, int]:
    """(words wrong, missing or added; words said)."""
    a, b = normalize(said), normalize(heard)
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        previous, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (x != y))
    return row[-1], len(a)


def key_facts_missed(keys: tuple[str, ...], heard: str) -> list[str]:
    text = f" {' '.join(normalize(heard))} "
    return [k for k in keys if f" {' '.join(normalize(k))} " not in text]


@dataclass
class Clip:
    said: str
    keys: tuple[str, ...]
    voice: str
    audio: np.ndarray  # 16-bit samples at RATE

    @property
    def speech_end_s(self) -> float:
        return speech_end(self.audio)


def speech_end(audio: np.ndarray) -> float:
    """The second at which the last word ends, whatever silence follows it."""
    frame = RATE // 100
    frames = audio[: len(audio) // frame * frame].reshape(-1, frame).astype(float)
    loud = np.sqrt((frames**2).mean(axis=1))
    return float((np.nonzero(loud > 0.03 * loud.max())[0][-1] + 1) / 100)


def phone_quality(audio: np.ndarray, seed: int = 0) -> np.ndarray:
    """What a phone line leaves of it: 300 to 3400 Hz, 8-bit mu-law, and a little noise."""
    spectrum = np.fft.rfft(audio.astype(float))
    hz = np.fft.rfftfreq(len(audio), 1 / RATE)
    spectrum[(hz < 300) | (hz > 3400)] = 0
    x = np.fft.irfft(spectrum, len(audio))
    x = x / max(1.0, np.abs(x).max()) * 0.5 + np.random.default_rng(seed).normal(0, 0.002, len(x))
    codes = np.round(np.sign(x) * np.log1p(255 * np.abs(x).clip(0, 1)) / np.log(256) * 127) / 127
    return (np.sign(codes) * (256 ** np.abs(codes) - 1) / 255 * 32767).astype(np.int16)


def _read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (RATE, 1, 2):
            raise ValueError(f"{path} is not 16-bit mono at {RATE} Hz")
        return np.frombuffer(w.readframes(w.getnframes()), np.int16)


def computer_voice(text: str, voice: str) -> np.ndarray:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "line.wav"
        subprocess.run(["/usr/bin/say", "-v", voice, "-o", str(path), "--file-format=WAVE",
                        f"--data-format=LEI16@{RATE}", text], check=True, capture_output=True, timeout=60)
        return phone_quality(_read_wav(path))


def split_reading(audio: np.ndarray, pause_s: float = 1.2) -> list[np.ndarray]:
    """One recording of all lines, cut wherever the reader paused."""
    frame = RATE // 50
    frames = audio[: len(audio) // frame * frame].reshape(-1, frame).astype(float)
    loud = np.sqrt((frames**2).mean(axis=1))
    speech = np.nonzero(loud > 0.05 * np.percentile(loud, 99))[0]
    if not len(speech):
        return []
    parts, start = [], speech[0]
    for before, now in zip(speech, [*speech[1:], None], strict=True):
        if now is None or (now - before) / 50 > pause_s:
            if before - start > 10:  # shorter than a fifth of a second is a click, not a sentence
                parts.append(audio[max(0, start - 10) * frame:(before + 10) * frame])
            start = now
    return parts


def own_voice(path: Path) -> list[Clip]:
    """The user's own recording of LINES, in order, with a two-second pause after each."""
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "reading.wav"
        subprocess.run(["/usr/bin/afconvert", "-f", "WAVE", "-d", f"LEI16@{RATE}", "-c", "1", str(path), str(wav)],
                       check=True, capture_output=True, timeout=60)
        parts = split_reading(_read_wav(wav))
    if len(parts) != len(LINES):
        raise ValueError(f"heard {len(parts)} sentences instead of {len(LINES)}; "
                         "pause two seconds after each, but not inside one")
    return [Clip(said, keys, "own", phone_quality(p)) for (said, keys), p in zip(LINES, parts, strict=True)]


def computer_clips() -> list[Clip]:
    return [Clip(said, keys, voice, computer_voice(said, voice)) for voice in VOICES for said, keys in LINES]
