"""Google Meet codes as people type and say them.

A code is ten letters in groups of three, four and three: ``abc-defg-hij``.
``parse_meeting_code`` accepts that, the same without hyphens, a
``meet.google.com`` link, and the spoken forms a voice agent passes on
("a b c dash d e f g dash h i j"). Anything else raises ``MeetCodeError`` with a
short sentence that can be read to the caller.
"""
from __future__ import annotations

import re

MEET_HOST = "meet.google.com"

_NOT_A_CODE = "That is not a Google Meet code. A code is ten letters, like a b c, d e f g, h i j."
_NOT_MEET = "That link is not a Google Meet link."

_URL = re.compile(r"(?:https?://)?([a-z0-9.-]+\.[a-z]{2,})(/[^\s?#]*)?", re.I)
_WRITTEN = re.compile(r"[a-z]{3}[-\s]?[a-z]{4}[-\s]?[a-z]{3}")
_TOKEN = re.compile(r"[^\W\d_]+")
_SEPARATORS = frozenset({"dash", "hyphen", "minus"})
_LEADING = (
    "the meeting code is", "the meet code is", "the code is", "meeting code", "meet code", "the meeting is",
    "the code", "code", "it is", "it's",
)


class MeetCodeError(ValueError):
    """Not a Google Meet code. The message is a short sentence fit to be spoken."""


def meeting_url(code: str) -> str:
    return f"https://{MEET_HOST}/{code}"


def _grouped(letters: str) -> str:
    if len(letters) != 10 or not (letters.isascii() and letters.isalpha()):
        raise MeetCodeError(_NOT_A_CODE)
    return f"{letters[:3]}-{letters[3:7]}-{letters[7:]}"


def parse_meeting_code(heard: object) -> str:
    """The code as ``abc-defg-hij``, from a code, a Meet link or a spoken code."""
    if not isinstance(heard, str):
        raise MeetCodeError(_NOT_A_CODE)
    text = heard.strip().strip("<>\"'.,;!").casefold()
    if not text or len(text) > 300:
        raise MeetCodeError(_NOT_A_CODE)

    link = _URL.fullmatch(text.split("?")[0].split("#")[0])
    if link is not None:
        if link.group(1) != MEET_HOST:
            raise MeetCodeError(_NOT_MEET)
        parts = [part for part in (link.group(2) or "").split("/") if part]
        if parts[:1] == ["meet"]:  # Google also links meet.google.com/meet/<code>
            parts = parts[1:]
        if len(parts) != 1:
            raise MeetCodeError(_NOT_A_CODE)
        return _grouped(parts[0].replace("-", ""))

    for lead in _LEADING:
        if text.startswith(lead + " "):
            text = text[len(lead) + 1:].strip(" :")
            break
    if _WRITTEN.fullmatch(text):
        return _grouped(re.sub(r"[-\s]", "", text))

    # Spoken: letters one at a time or in runs, with the hyphens said aloud or left out.
    if any(ch.isdigit() for ch in text):
        raise MeetCodeError(_NOT_A_CODE)
    tokens = [token for token in _TOKEN.findall(text) if token not in _SEPARATORS]
    return _grouped("".join(tokens))
