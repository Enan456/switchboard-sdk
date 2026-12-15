"""Google Meet codes as typed and as spoken."""
import pytest

from switchboard_sdk.meetings.meetcode import MeetCodeError, meeting_url, parse_meeting_code

CODE = "abc-defg-hij"


@pytest.mark.parametrize("heard", [
    "abc-defg-hij",
    "ABC-DEFG-HIJ",
    "abcdefghij",
    "  abc-defg-hij  ",
    "abc defg hij",
    "https://meet.google.com/abc-defg-hij",
    "https://meet.google.com/abc-defg-hij?authuser=0&hs=179",
    "http://meet.google.com/abcdefghij",
    "meet.google.com/abc-defg-hij",
    "https://meet.google.com/meet/abc-defg-hij",
    "https://meet.google.com/abc-defg-hij/",
    "<https://meet.google.com/abc-defg-hij>",
    "a b c dash d e f g dash h i j",
    "A B C dash D E F G dash H I J.",
    "a b c d e f g h i j",
    "abc dash defg dash hij",
    "a, b, c, hyphen, d, e, f, g, hyphen, h, i, j",
    "a b c minus d e f g minus h i j",
    "a-b-c d-e-f-g h-i-j",
    "the code is a b c dash d e f g dash h i j",
    "meeting code abc-defg-hij",
])
def test_every_accepted_form_gives_the_same_code(heard):
    assert parse_meeting_code(heard) == CODE


def test_speech_to_text_may_group_the_ten_letters_differently():
    assert parse_meeting_code("abcd efg hij") == CODE
    assert parse_meeting_code("abc-def-ghij") == CODE


def test_a_written_code_may_itself_spell_a_separator_word():
    assert parse_meeting_code("abc-dash-hij") == "abc-dash-hij"
    assert parse_meeting_code("https://meet.google.com/abc-dash-hij") == "abc-dash-hij"


@pytest.mark.parametrize("heard", [
    "", "   ", None, 42, "abc-defg", "abc-defg-hijk", "abc-d3fg-hij", "a b c dash d e f",
    "one two three", "abcdefghijk", "https://meet.google.com/", "https://meet.google.com/abc-defg-hij/extra",
    "https://meet.google.com/lookup/abcdefghij", "x" * 400, "äbc-defg-hij",
])
def test_anything_else_is_refused_with_a_speakable_sentence(heard):
    with pytest.raises(MeetCodeError) as refused:
        parse_meeting_code(heard)
    message = str(refused.value)
    assert message.endswith(".") and len(message) < 120 and "\n" not in message


@pytest.mark.parametrize("heard", [
    "https://zoom.us/j/1234567890", "https://meet.google.com.evil.test/abc-defg-hij",
    "https://evil.test/meet.google.com/abc-defg-hij", "teams.microsoft.com/abc-defg-hij",
])
def test_a_link_to_anywhere_else_is_not_a_meet_link(heard):
    with pytest.raises(MeetCodeError):
        parse_meeting_code(heard)


def test_meeting_url_is_the_plain_meet_link():
    assert meeting_url(CODE) == "https://meet.google.com/abc-defg-hij"
