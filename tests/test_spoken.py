"""Digits out of Twilio SpeechResult text."""
import pytest

from switchboard_sdk.telephony.spoken import digits_from_speech, only_digits


@pytest.mark.parametrize("text,want", [
    ("4826", "4826"),
    ("4 8 2 6", "4826"),
    ("4-8-2-6", "4826"),
    ("four eight two six.", "4826"),
    ("Four, Eight, too, Six", "4826"),
    ("oh one zero O", "0100"),
    ("double eight", "88"),
    ("two double eight two", "2882"),
    ("triple 4 one", "4441"),
    ("double oh seven", "007"),
    ("one two three four five six", "123456"),
    ("for ate won niner", "4819"),
    ("48 26", "4826"),
    ("my code is 12 34", "1234"),
    ("", ""),
    ("hello there", ""),
    ("double", ""),
    ("double trouble 5", "5"),
    ("١٢٣", ""),
    ("12a4", ""),
])
def test_digits_from_speech(text, want):
    assert digits_from_speech(text) == want


@pytest.mark.parametrize("text", [None, 5, b"12"])
def test_non_text_is_empty(text):
    assert digits_from_speech(text) == ""
    assert only_digits(text) is None


@pytest.mark.parametrize("text,want", [
    ("101", "101"), ("one oh one.", "101"), ("1 0 1", "101"), ("double one", "11"),
])
def test_only_digits_accepts_pure_digit_utterances(text, want):
    assert only_digits(text) == want


@pytest.mark.parametrize("text", ["", "can I talk to north star", "extension two please", "double", "go to 101"])
def test_only_digits_refuses_anything_else(text):
    assert only_digits(text) is None
