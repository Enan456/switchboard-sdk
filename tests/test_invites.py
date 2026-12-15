"""The invitation reader: iCalendar lines, times, recurrence, and the message around them."""
from datetime import datetime, timezone

import pytest

from invitekit import CODE, MAILBOX, ics, message
from switchboard_sdk.meetings.invites import (
    InviteError, Recurrence, find_meet_code, parse_calendar, parse_line, read_invite, read_message, unfold,
)


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def only(text, **kw):
    (event,) = parse_calendar(text, **kw).events
    return event


# ---------------------------------------------------------------- lines

def test_folded_lines_are_joined_whatever_the_line_ending():
    assert unfold("A:one\r\n two\r\n\tthree\r\nB:x\n y\n\nC:z") == ["A:onetwothree", "B:xy", "C:z"]


def test_a_line_has_a_name_parameters_and_a_value_and_quoted_parameters_may_hold_colons():
    line = parse_line('ATTENDEE;CN="Example: Alex; A";RSVP=TRUE:mailto:alex@mail.example')
    assert (line.name, line.value) == ("ATTENDEE", "mailto:alex@mail.example")
    assert line.params == {"CN": "Example: Alex; A", "RSVP": "TRUE"}
    assert parse_line("dtstart;tzid=Europe/Paris:20261215T170000").params == {"TZID": "Europe/Paris"}


@pytest.mark.parametrize("bad", ["", "no colon here", ":value", 'X;P="unterminated:1', "X;P:1"])
def test_lines_that_are_not_content_lines_are_none(bad):
    assert parse_line(bad) is None


# ---------------------------------------------------------------- one event

def test_a_google_invitation_is_read_whole():
    calendar = parse_calendar(ics())
    event = only(ics())
    assert calendar.method == "REQUEST"
    assert event.uid == "7kq2m9d0v1example@google.com" and event.sequence == 0
    assert (event.start, event.end) == (utc(2026, 12, 15, 17), utc(2026, 12, 15, 18))
    assert event.organizer == "alex.example@mail.example"
    assert event.attendees == ("alex.example@mail.example", MAILBOX)
    assert event.summary == "Weekly sync" and event.status == "CONFIRMED" and not event.cancelled
    assert event.conference == f"https://meet.google.com/{CODE}"
    assert "Join with Google Meet" in event.description and "\n\nLearn more" in event.description  # folded and unescaped
    assert not event.all_day and event.recurrence is None and not event.unexpanded and event.recurrence_id is None


def test_the_alarm_inside_the_event_does_not_overwrite_its_description():
    assert "reminder" not in only(ics()).description


@pytest.mark.parametrize("start,end,want_start,want_end", [
    # winter in New York is UTC-5, summer UTC-4
    ("DTSTART;TZID=America/New_York:20261215T120000", "DTEND;TZID=America/New_York:20261215T130000",
     utc(2026, 12, 15, 17), utc(2026, 12, 15, 18)),
    ("DTSTART;TZID=America/New_York:20260715T120000", "DTEND;TZID=America/New_York:20260715T123000",
     utc(2026, 7, 15, 16), utc(2026, 7, 15, 16, 30)),
    ("DTSTART;TZID=Asia/Kolkata:20261215T223000", "DTEND;TZID=Asia/Kolkata:20261215T233000",
     utc(2026, 12, 15, 17), utc(2026, 12, 15, 18)),
    ('DTSTART;TZID="/Europe/Berlin":20261215T180000', "DTEND;TZID=Europe/Berlin:20261215T190000",
     utc(2026, 12, 15, 17), utc(2026, 12, 15, 18)),
])
def test_times_with_a_zone_are_converted_to_utc(start, end, want_start, want_end):
    event = only(ics(start=start, end=end, timezone_block=True))
    assert (event.start, event.end) == (want_start, want_end)


def test_floating_times_are_taken_in_the_default_zone():
    text = ics(start="DTSTART:20261215T120000", end="DTEND:20261215T130000")
    assert only(text).start == utc(2026, 12, 15, 12)
    assert only(text, default_tz="America/New_York").start == utc(2026, 12, 15, 17)


def test_an_unknown_zone_or_an_unreadable_date_is_refused_with_a_fixed_reason():
    with pytest.raises(InviteError, match="unknown time zone"):
        parse_calendar(ics(start="DTSTART;TZID=Mars/Olympus_Mons:20261215T120000"))
    with pytest.raises(InviteError, match="unknown time zone"):
        parse_calendar(ics(start="DTSTART;TZID=../../etc/passwd:20261215T120000"))
    with pytest.raises(InviteError, match="unreadable date"):
        parse_calendar(ics(start="DTSTART:tomorrow at noon"))
    with pytest.raises(InviteError, match="unreadable date"):
        parse_calendar(ics(start="DTSTART:20261345T120000Z"))


def test_all_day_events_are_marked():
    event = only(ics(start="DTSTART;VALUE=DATE:20261215", end="DTEND;VALUE=DATE:20261216"))
    assert event.all_day and event.start == utc(2026, 12, 15)


def test_a_missing_end_comes_from_the_duration_or_is_an_hour():
    assert only(ics(end="DURATION:PT45M")).end == utc(2026, 12, 15, 17, 45)
    assert only(ics(end="X-NOTHING:1")).end == utc(2026, 12, 15, 18)
    assert only(ics(end="DTEND:20261215T160000Z")).end == utc(2026, 12, 15, 18)  # an end before the start


def test_uid_and_start_are_required_and_a_bad_sequence_counts_as_zero():
    with pytest.raises(InviteError, match="no usable UID"):
        parse_calendar(ics(uid=""))
    with pytest.raises(InviteError, match="no start time"):
        parse_calendar(ics(start="X-NOTHING:1"))
    assert only(ics(sequence="many")).sequence == 0
    assert only(ics(sequence=3)).sequence == 3


def test_a_calendar_without_events_or_with_only_other_components_has_none():
    assert parse_calendar("BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VTODO\r\nUID:x\r\nEND:VTODO\r\nEND:VCALENDAR").events == ()
    assert parse_calendar("not a calendar at all").events == ()


# ---------------------------------------------------------------- recurrence

def starts(rule, n=5, after=None):
    out = []
    for start in rule.starts(after):
        out.append(datetime.fromtimestamp(start, timezone.utc))
        if len(out) == n:
            break
    return out


def test_a_weekly_rule_keeps_its_wall_time_across_a_clock_change():
    # 12:00 in New York every Tuesday; US clocks go forward on 2027-03-14
    event = only(ics(start="DTSTART;TZID=America/New_York:20270302T120000",
                     end="DTEND;TZID=America/New_York:20270302T130000", extra=("RRULE:FREQ=WEEKLY;BYDAY=TU",)))
    assert not event.unexpanded
    assert starts(event.recurrence, 4) == [utc(2027, 3, 2, 17), utc(2027, 3, 9, 17), utc(2027, 3, 16, 16), utc(2027, 3, 23, 16)]


def test_weekly_on_several_days_every_other_week_with_a_count():
    event = only(ics(start="DTSTART:20261214T170000Z", end="DTEND:20261214T180000Z",
                     extra=("RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;COUNT=5",)))
    assert starts(event.recurrence, 10) == [utc(2026, 12, 14, 17), utc(2026, 12, 16, 17), utc(2026, 12, 28, 17),
                                            utc(2026, 12, 30, 17), utc(2027, 1, 11, 17)]


def test_daily_with_an_interval_an_until_and_excluded_dates():
    event = only(ics(extra=("RRULE:FREQ=DAILY;INTERVAL=2;UNTIL=20261221T170000Z", "EXDATE:20261217T170000Z")))
    assert starts(event.recurrence, 10) == [utc(2026, 12, 15, 17), utc(2026, 12, 19, 17), utc(2026, 12, 21, 17)]


def test_an_excluded_date_still_counts_towards_the_count():
    event = only(ics(extra=("RRULE:FREQ=DAILY;COUNT=3", "EXDATE:20261216T170000Z")))
    assert starts(event.recurrence, 10) == [utc(2026, 12, 15, 17), utc(2026, 12, 17, 17)]


def test_next_start_is_the_first_occurrence_after_a_moment_even_years_into_a_series():
    event = only(ics(start="DTSTART:20200107T170000Z", end="DTEND:20200107T180000Z", extra=("RRULE:FREQ=WEEKLY",)))
    after = utc(2026, 12, 15, 17).timestamp()  # itself an occurrence: strictly after
    assert datetime.fromtimestamp(event.recurrence.next_start(after), timezone.utc) == utc(2026, 12, 22, 17)
    assert datetime.fromtimestamp(event.recurrence.next_start(after - 1), timezone.utc) == utc(2026, 12, 15, 17)
    finished = only(ics(extra=("RRULE:FREQ=DAILY;COUNT=2",))).recurrence
    assert finished.next_start(utc(2026, 12, 16, 17).timestamp()) is None


def test_a_rule_survives_storage_and_can_leave_out_one_more_occurrence():
    rule = only(ics(extra=("RRULE:FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20270101",))).recurrence
    again = Recurrence.from_dict(rule.to_dict())
    assert again == rule
    thinner = again.without(utc(2026, 12, 17, 17).timestamp())
    assert starts(thinner, 3) == [utc(2026, 12, 15, 17), utc(2026, 12, 22, 17), utc(2026, 12, 24, 17)]
    assert thinner.without(utc(2026, 12, 17, 17).timestamp()) is thinner
    with pytest.raises(Exception):
        Recurrence.from_dict({**rule.to_dict(), "freq": "HOURLY"})


@pytest.mark.parametrize("rule", [
    "FREQ=MONTHLY;BYDAY=1TU", "FREQ=YEARLY", "FREQ=WEEKLY;BYSETPOS=1", "FREQ=DAILY;BYDAY=MO", "FREQ=WEEKLY;BYDAY=1MO",
    "FREQ=WEEKLY;INTERVAL=0", "FREQ=WEEKLY;COUNT=lots", "FREQ=WEEKLY;UNTIL=whenever", "INTERVAL=2", "",
])
def test_rules_that_are_not_expanded_leave_the_first_occurrence_only(rule):
    event = only(ics(extra=(f"RRULE:{rule}",)))
    assert event.recurrence is None and event.unexpanded and event.start == utc(2026, 12, 15, 17)


def test_a_change_to_one_occurrence_names_it_and_is_not_itself_a_series():
    event = only(ics(start="DTSTART:20261222T190000Z", end="DTEND:20261222T200000Z",
                     extra=("RECURRENCE-ID:20261222T170000Z", "RRULE:FREQ=WEEKLY")))
    assert event.recurrence_id == utc(2026, 12, 22, 17) and event.recurrence is None and not event.unexpanded


# ---------------------------------------------------------------- Meet code

@pytest.mark.parametrize("text", [
    f"https://meet.google.com/{CODE}", f"Join: meet.google.com/{CODE}.", f'<a href="https://meet.google.com/{CODE}?hs=224">x</a>',
    "https://MEET.google.com/ABC-defg-HIJ", "https://meet.google.com/meet/abcdefghij",
])
def test_a_meet_link_anywhere_in_a_text_gives_the_code(text):
    assert find_meet_code("nothing here", text) == CODE


@pytest.mark.parametrize("text", [
    "", "https://meet.google.com/", "https://meet.google.com/lookup/abcdefghij", "https://meet.google.com/abc-defg-hijk",
    "https://evil.example/meet.google.com.html", "https://zoom.example/j/1234567890", "abc-defg-hij",
    "https://meet.google.com.evil.example/abc-defg-hij",
])
def test_other_links_and_bare_words_give_none(text):
    assert find_meet_code(text) is None


def test_the_code_comes_from_the_conference_field_then_location_then_description_then_the_body():
    def code(**kw):
        invite = read_invite(read_message(message(ics(**kw), **{k: kw.pop(k) for k in ("body",) if k in kw})))
        return invite.meet_code(invite.events[0])

    assert code() == CODE
    assert code(conference=False, description="Agenda only", location="https://meet.google.com/xyz-abcd-efg") == "xyz-abcd-efg"
    assert code(conference=False, description="See meet.google.com/qrs-tuvw-xyz") == "qrs-tuvw-xyz"
    invite = read_invite(read_message(message(ics(code=None), body="Join at https://meet.google.com/mno-pqrs-tuv now")))
    assert invite.meet_code(invite.events[0]) == "mno-pqrs-tuv"
    invite = read_invite(read_message(message(ics(code=None))))
    assert invite.meet_code(invite.events[0]) is None


# ---------------------------------------------------------------- the message

def test_the_calendar_is_found_inline_or_as_an_ics_attachment():
    for kw in ({}, {"attachment": False}, {"inline": False}):
        invite = read_invite(read_message(message(ics(), **kw)))
        assert invite.method == "REQUEST" and invite.events[0].uid.endswith("@google.com")


def test_a_cancellation_is_read_as_one():
    invite = read_invite(read_message(message(ics(method="CANCEL", status="CANCELLED", sequence=1), method="CANCEL")))
    assert invite.method == "CANCEL" and invite.events[0].cancelled and invite.events[0].sequence == 1


def test_the_method_falls_back_to_the_content_type_and_then_to_request():
    text = ics().replace("METHOD:REQUEST\r\n", "")
    assert read_invite(read_message(message(text, method="CANCEL", attachment=False))).method == "CANCEL"
    assert read_invite(read_message(message(text, inline=False))).method == "REQUEST"


@pytest.mark.parametrize("method", ["REPLY", "COUNTER", "PUBLISH", "REFRESH"])
def test_replies_and_other_methods_are_not_invitations(method):
    with pytest.raises(InviteError, match="not a request or a cancellation"):
        read_invite(read_message(message(ics(method=method), method=method)))


def test_a_message_without_a_calendar_or_with_a_broken_one_is_refused_with_a_fixed_reason():
    with pytest.raises(InviteError, match="no calendar part"):
        read_invite(read_message(message(ics(), inline=False, attachment=False)))
    with pytest.raises(InviteError, match="no calendar part"):
        read_invite(read_message(b"Subject: hello\r\n\r\njust text https://meet.google.com/abc-defg-hij\r\n"))
    with pytest.raises(InviteError, match="no usable UID"):
        read_invite(read_message(message(ics(uid=""))))
    with pytest.raises(InviteError, match="too large"):
        read_invite(read_message(message(ics(description="x" * 300_000))))


def test_reasons_never_quote_the_message():
    secret = "TOP-SECRET-TITLE"
    for text in (ics(uid="", summary=secret), ics(start=f"DTSTART:{secret}"), ics(start=f"DTSTART;TZID={secret}:20261215T120000")):
        with pytest.raises(InviteError) as err:
            read_invite(read_message(message(text)))
        assert secret not in str(err.value)


def test_garbage_bytes_do_not_raise_anything_but_invite_error():
    for raw in (b"", b"\xff\xfe\x00garbage", b"Content-Type: text/calendar\r\n\r\n\xff\xff", b"Content-Type: multipart/mixed\r\n\r\nno boundary"):
        with pytest.raises(InviteError):
            read_invite(read_message(raw))
