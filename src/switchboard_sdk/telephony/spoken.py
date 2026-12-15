"""Reading digits out of speech-recognition text (Twilio's SpeechResult)."""
from __future__ import annotations

import re

_WORDS = {
    "zero": "0", "oh": "0", "o": "0",
    "one": "1", "won": "1",
    "two": "2", "too": "2", "to": "2",
    "three": "3",
    "four": "4", "for": "4", "fore": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8", "ate": "8",
    "nine": "9", "niner": "9",
}
_REPEATS = {"double": 2, "triple": 3}
_TOKEN = re.compile(r"[^\W_]+")
_ASCII_DIGITS = frozenset("0123456789")

#: Hints for Twilio's recogniser when digits are expected.
DIGIT_HINTS = "zero, oh, one, two, three, four, five, six, seven, eight, nine, double"


def _read(text) -> tuple[str, bool]:
    """(digits, whether every word was read as digits)."""
    if not isinstance(text, str):
        return "", False
    tokens = _TOKEN.findall(text.casefold())
    out: list[str] = []
    clean = bool(tokens)
    repeat = 1
    for token in tokens:
        if token in _REPEATS:
            if repeat != 1:
                clean = False
            repeat = _REPEATS[token]
            continue
        if _ASCII_DIGITS.issuperset(token):
            digits = token
        else:
            digits = _WORDS.get(token, "")
        if not digits:
            clean = False
            repeat = 1
            continue
        out.append(digits * repeat if len(digits) == 1 else digits)
        repeat = 1
    if repeat != 1:  # a trailing "double" with nothing after it
        clean = False
    return "".join(out), clean


def digits_from_speech(text: str) -> str:
    """ "four eight two six." -> "4826". Words that are not digits contribute nothing."""
    return _read(text)[0]


def only_digits(text: str) -> str | None:
    """The digits if the utterance is nothing but digits, else None."""
    digits, clean = _read(text)
    return digits if clean and digits else None
