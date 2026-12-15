"""From a raw message to a planned join: authorisation, agent choice, updates, cancels, and silent drops."""
from datetime import datetime, timezone

import pytest

from invitekit import ALEX, ALLOW, CODE, MAILBOX, RECEIVED, SAM, SERVER, auth_results, directory, ics, message
from switchboard_sdk.meetings.inviteallow import InviteAllow, who
from switchboard_sdk.meetings.inviteauth import TrustHeader
from switchboard_sdk.meetings.intake import InviteGate, InviteIntake, named_in_description, plus_tag
from switchboard_sdk.meetings.schedule import MeetScheduler

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc).timestamp()
START = datetime(2026, 12, 15, 17, 0, tzinfo=timezone.utc).timestamp()
PERSONAS = {"north-star", "quill", "Operator"}


class Kit:
    def __init__(self, tmp_path, allow=ALLOW, **kw):
        self.now = NOW
        self.directory = directory()
        self.personas = set(PERSONAS)
        self.gate = InviteGate(self.directory, InviteAllow.parse(allow), lambda name: name in self.personas)
        self.joined = []
        self.outcomes = []

        async def join(code, agent, username):
            self.joined.append((code, agent, username))

        async def note(outcome):
            self.outcomes.append(outcome)

        self.scheduler = MeetScheduler(path=tmp_path / "invites.json", join=join, clock=lambda: self.now,
                                       recheck=lambda planned: self.gate.recheck(planned))
        settings = dict(directory=self.directory, scheduler=self.scheduler, authserv_id=SERVER, mailbox=MAILBOX,
                        default_agent="north-star", gate=self.gate, on_outcome=note,
                        clock=lambda: self.now)
        settings.update(kw)
        self.intake = InviteIntake(**settings)

    async def take(self, raw):
        (outcome,) = await self.intake.handle(raw)
        return outcome

    def planned(self):
        return [(p.code, p.agent, p.requested_by, p.start) for p in self.scheduler.planned()]

    def allow(self, text):
        self.gate._allow = InviteAllow.parse(text)


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


# ---------------------------------------------------------------- the happy path

async def test_an_invitation_from_a_directory_admin_plans_the_default_agent(kit):
    outcome = await kit.take(message(ics()))
    assert (outcome.result, outcome.agent, outcome.organizer, outcome.start) == ("scheduled", "north-star", ALEX, START)
    assert kit.planned() == [(CODE, "north-star", ALEX, START)]
    kit.now = START - 60
    await kit.scheduler.tick()
    assert kit.joined == [(CODE, "north-star", ALEX)]


async def test_an_update_replaces_and_a_cancellation_removes(kit):
    await kit.take(message(ics()))
    moved = ics(sequence=1, start="DTSTART:20261216T170000Z", end="DTEND:20261216T180000Z")
    assert (await kit.take(message(moved))).result == "updated"
    assert [p[3] for p in kit.planned()] == [START + 86_400]
    assert (await kit.take(message(ics(sequence=0)))).reason == "stale"
    cancel = ics(method="CANCEL", status="CANCELLED", sequence=2)
    assert (await kit.take(message(cancel, method="CANCEL"))).result == "cancelled"
    assert kit.planned() == []
    assert (await kit.take(message(cancel, method="CANCEL"))).reason == "unknown"


async def test_a_request_whose_status_is_cancelled_cancels(kit):
    await kit.take(message(ics()))
    assert (await kit.take(message(ics(status="CANCELLED", sequence=1)))).result == "cancelled"
    assert kit.planned() == []


async def test_a_weekly_series_plans_its_next_occurrence_and_one_cancelled_occurrence_is_skipped(kit):
    series = ics(start="DTSTART;TZID=America/New_York:20261215T120000", end="DTEND;TZID=America/New_York:20261215T130000",
                 extra=("RRULE:FREQ=WEEKLY;BYDAY=TU",), timezone_block=True)
    assert (await kit.take(message(series))).result == "scheduled"
    one = ics(method="CANCEL", status="CANCELLED", sequence=1, start="DTSTART;TZID=America/New_York:20261215T120000",
              end="DTEND;TZID=America/New_York:20261215T130000", extra=("RECURRENCE-ID;TZID=America/New_York:20261215T120000",))
    assert (await kit.take(message(one, method="CANCEL"))).result == "cancelled"
    assert [p[3] for p in kit.planned()] == [START + 7 * 86_400]


async def test_a_rule_that_is_not_expanded_plans_the_first_occurrence_and_says_so(kit):
    outcome = await kit.take(message(ics(extra=("RRULE:FREQ=MONTHLY;BYDAY=3TU",))))
    assert (outcome.result, outcome.reason) == ("scheduled", "first-occurrence-only")
    assert [p[3] for p in kit.planned()] == [START]


# ---------------------------------------------------------------- nothing is planned for

@pytest.mark.parametrize("raw,reason", [
    (message(ics(), trace=[("Received", RECEIVED), ("Authentication-Results", auth_results(dmarc="fail", dkim="fail"))]), "dmarc"),
    # allowlisted, but nothing shows the message is genuine
    (message(ics(), trace=[("Received", RECEIVED), ("Authentication-Results", auth_results(dmarc="none", dkim="none"))]), "no-aligned-dkim"),
    (message(ics(), trace=[("Received", RECEIVED)]), "no-verdict"),
    # a signature that passes, for a different domain than the From address
    (message(ics(), trace=[("Received", RECEIVED), ("Authentication-Results", auth_results(dmarc="none", signed_by="evil.example"))]), "no-aligned-dkim"),
    # a forged passing header under the genuine failing one
    (message(ics(), trace=[("Received", RECEIVED), ("Authentication-Results", auth_results(dmarc="fail"))],
             extra_headers=["Authentication-Results: " + auth_results()]), "more-than-one-verdict"),
    # a forged passing header on a message a logged-in user submitted, which our server never judged
    (message(ics(), trace=[("Received", RECEIVED.replace("ESMTPS", "ESMTPSA"))],
             extra_headers=["Authentication-Results: " + auth_results()]), "not-inbound-smtp"),
    (message(ics(organizer=ALEX), sender="mallory@mail.example"), "from-is-not-organizer"),
    # genuine mail from people who are simply not on the list
    (message(ics(organizer="stranger@mail.example"), sender="stranger@mail.example"), "not-permitted"),
    (message(ics(organizer="alex.example+x@mail.example"), sender="alex.example+x@mail.example"), "not-permitted"),
    (message(ics(organizer="x@sub.team.example"), sender="x@sub.team.example"), "not-permitted"),
    (message(ics(organizer="x@team.example.evil.example"), sender="x@team.example.evil.example"), "not-permitted"),
    (message(ics(organizer="x@notteam.example"), sender="x@notteam.example"), "not-permitted"),
    (message(ics(organizer="alex.example@mail.example.evil.example"), sender="alex.example@mail.example.evil.example"), "not-permitted"),
])
async def test_unauthorised_messages_are_dropped_and_name_nobody(kit, raw, reason):
    outcome = await kit.take(raw)
    assert (outcome.result, outcome.reason, outcome.organizer, outcome.agent) == ("dropped", reason, None, None)
    assert kit.planned() == []


async def test_a_display_name_showing_an_allowlisted_address_gets_nowhere(kit):
    raw = message(ics(organizer=ALEX), sender="mallory@evil.example").replace(
        b"From: Alex Example <mallory@evil.example>", f'From: "{ALEX}" <mallory@evil.example>'.encode())
    assert (await kit.take(raw)).reason == "from-is-not-organizer"
    raw = message(ics(organizer="mallory@evil.example"), sender="mallory@evil.example").replace(
        b"From: Alex Example <mallory@evil.example>", f'From: "{ALEX}" <mallory@evil.example>'.encode())
    assert (await kit.take(raw)).reason == "not-permitted"


async def test_case_does_not_matter_and_anyone_at_an_allowlisted_domain_is_accepted_without_being_in_the_directory(kit):
    upper = await kit.take(message(ics(organizer=ALEX.upper()), sender="Alex.Example@MAIL.Example"))
    assert (upper.result, upper.organizer) == ("scheduled", ALEX)
    other = await kit.take(message(ics(uid="two", organizer="someone.new@team.example", code="xyz-abcd-efg"), sender="someone.new@team.example"))
    assert (other.result, other.organizer) == ("scheduled", "someone.new@team.example")
    assert kit.directory.person_by_phone("+15550100009") is None  # nobody was looked up, nobody needed to exist


async def test_a_forged_cancellation_cancels_nothing(kit):
    await kit.take(message(ics()))
    forged = message(ics(method="CANCEL", status="CANCELLED", sequence=5), method="CANCEL",
                     trace=[("Received", RECEIVED), ("Authentication-Results", auth_results(dmarc="fail", dkim="fail"))])
    assert (await kit.take(forged)).result == "dropped"
    assert len(kit.planned()) == 1


async def test_one_organizer_cannot_cancel_or_move_anothers_event(kit):
    await kit.take(message(ics()))
    theirs = message(ics(method="CANCEL", status="CANCELLED", sequence=5, organizer=SAM), sender=SAM, method="CANCEL")
    assert (await kit.take(theirs)).reason == "other-organizer"
    assert (await kit.take(message(ics(sequence=5, organizer=SAM, code="xyz-abcd-efg"), sender=SAM))).reason == "other-organizer"
    assert kit.planned() == [(CODE, "north-star", ALEX, START)]


async def test_with_an_empty_allowlist_nothing_is_ever_planned_or_joined(tmp_path):
    kit = Kit(tmp_path, allow="")
    for raw in (message(ics()), message(ics(organizer=SAM), sender=SAM)):
        assert (await kit.take(raw)).reason == "not-permitted"
    kit.now = START
    await kit.scheduler.tick()
    assert kit.planned() == [] and kit.joined == []


@pytest.mark.parametrize("change", ["address-delisted", "domain-delisted", "list-emptied", "agent-gone", "persona-gone"])
async def test_what_changes_between_the_invitation_and_the_meeting_is_checked_again_at_join_time(tmp_path, change, caplog):
    kit = Kit(tmp_path)
    sender = SAM if change == "domain-delisted" else ALEX
    assert (await kit.take(message(ics(organizer=sender, extra=("RRULE:FREQ=WEEKLY",)), sender=sender))).result == "scheduled"
    if change == "address-delisted":
        kit.allow("team.example")
    elif change == "domain-delisted":
        kit.allow(ALEX)
    elif change == "list-emptied":
        kit.allow("")
    elif change == "agent-gone":
        from switchboard_sdk.directory import Directory
        kit.gate._directory = Directory.from_dict({"people": [], "agents": [
            {"name": "Operator", "extension": "0", "voice_id": "v", "persona": "", "chat_username": "o",
             "known_tier_allowed": True, "capabilities": ""}]})
    elif change == "persona-gone":
        kit.personas.discard("north-star")
    kit.now = START - 60
    caplog.set_level("INFO")
    await kit.scheduler.tick()
    assert kit.joined == [] and kit.planned() == []  # the whole series is dropped, not just this week
    assert "outcome=dropped (" + ("no-such-agent" if "gone" in change else "not-permitted") + ")" in caplog.text
    assert "@" not in caplog.text


async def test_still_on_the_list_at_join_time_joins(tmp_path):
    kit = Kit(tmp_path)
    await kit.take(message(ics()))
    kit.allow("mail.example")  # the list changed, but still covers the organizer
    kit.now = START - 60
    await kit.scheduler.tick()
    assert kit.joined == [(CODE, "north-star", ALEX)]


async def test_the_trust_header_is_asked_for_when_configured_and_a_secret_that_cannot_be_read_raises(tmp_path):
    marker = TrustHeader("X-Switchboard-Inbound", "fake-marker-value")

    async def trust():
        return marker

    kit = Kit(tmp_path, trust=trust)
    assert (await kit.take(message(ics()))).reason == "trust-header"
    good = message(ics(), trace=[(marker.name, marker.value), ("Received", RECEIVED), ("Authentication-Results", auth_results())])
    assert (await kit.take(good)).result == "scheduled"

    async def broken():
        raise RuntimeError("openbao is down")

    kit.intake._trust = broken
    with pytest.raises(RuntimeError):  # the poller leaves the message unread and retries
        await kit.intake.handle(good)


@pytest.mark.parametrize("calendar,reason", [
    (ics(code=None), "no-meet-link"),
    (ics(code=None, description="Join Zoom https://zoom.example/j/123"), "no-meet-link"),
    (ics(start="DTSTART;VALUE=DATE:20261215", end="DTEND;VALUE=DATE:20261216"), "all-day"),
    (ics(start="DTSTART:20261214T170000Z", end="DTEND:20261214T180000Z"), "ended"),
])
async def test_authorised_invitations_that_cannot_be_joined_are_ignored(kit, calendar, reason):
    outcome = await kit.take(message(calendar))
    assert (outcome.result, outcome.reason) == ("ignored", reason)
    assert kit.planned() == []


@pytest.mark.parametrize("raw,reason", [
    (b"", "no calendar part"),
    (b"Subject: hi\r\n\r\nhttps://meet.google.com/abc-defg-hij", "no calendar part"),
    (message(ics(method="REPLY"), method="REPLY"), "not a request or a cancellation"),
    (message(ics(uid="")), "no usable UID"),
])
async def test_messages_that_are_not_invitations_are_ignored(kit, raw, reason):
    outcome = await kit.take(raw)
    assert (outcome.result, outcome.reason) == ("ignored", reason)


async def test_handle_never_raises(kit, monkeypatch):
    monkeypatch.setattr("switchboard_sdk.meetings.intake.read_invite", lambda *a: 1 / 0)
    outcome = await kit.take(message(ics()))
    assert (outcome.result, outcome.reason) == ("dropped", "error-ZeroDivisionError")

    async def broken(outcome):
        raise RuntimeError("hook")

    kit.intake._on_outcome = broken
    assert (await kit.intake.handle(b""))[0].result == "dropped"  # the failing hook does not escape either


# ---------------------------------------------------------------- which agent

def test_the_agent_line_is_found_in_plain_and_html_descriptions():
    assert named_in_description("Agenda\nAgent: Quill\nmore") == "Quill"
    assert named_in_description("<p>Agenda</p><b>agent</b>:&nbsp;north star<br>more".replace("&nbsp;", " ")) == "north star"
    assert named_in_description("x<br/>  AGENT :quill  <br>y") == "quill"
    assert named_in_description("our travel agent: is late") is None
    assert named_in_description("agent:") is None and named_in_description("") is None


def test_the_plus_tag_is_read_only_from_our_own_mailbox():
    assert plus_tag((ALEX, "Meetings+Quill@Switchboard.Example"), MAILBOX) == "quill"
    assert plus_tag((MAILBOX, "meetings+@switchboard.example", "meetings+x@other.example", "other+x@switchboard.example"), MAILBOX) is None


async def test_plus_addressing_picks_the_agent_from_the_events_guests(kit):
    plus = "meetings+quill@switchboard.example"
    assert (await kit.take(message(ics(attendees=(ALEX, plus)), to=plus))).agent == "quill"


async def test_an_invitation_whose_guests_do_not_include_our_mailbox_sends_nobody(kit):
    # A genuine signed invitation to someone else's event, replayed to our mailbox.
    plus = "meetings+quill@switchboard.example"
    outcome = await kit.take(message(ics(uid="two", attendees=(ALEX,)), to=plus))
    assert (outcome.result, outcome.reason) == ("ignored", "not-invited")
    assert kit.planned() == []


async def test_the_description_line_wins_over_plus_addressing_and_aliases_work(kit):
    plus = "meetings+quill@switchboard.example"
    calendar = ics(attendees=(ALEX, plus), description=f"Join: https://meet.google.com/{CODE}\\nagent: North")
    assert (await kit.take(message(calendar, to=plus))).agent == "north-star"


@pytest.mark.parametrize("asked", ["nobody", "no-persona", "../../etc/passwd"])
async def test_an_agent_that_does_not_exist_or_has_no_persona_plans_nothing(kit, asked):
    calendar = ics(description=f"Join: https://meet.google.com/{CODE}\\nagent: {asked}")
    outcome = await kit.take(message(calendar))
    assert (outcome.result, outcome.reason) == ("ignored", "no-such-agent")  # no silent fall-back to the default
    assert kit.planned() == []


# ---------------------------------------------------------------- logging

async def test_log_lines_carry_no_subject_address_code_or_uid(kit, caplog):
    caplog.set_level("DEBUG")
    await kit.take(message(ics(summary="Secret merger talks")))
    await kit.take(message(ics(organizer="stranger@mail.example", summary="Secret merger talks"), sender="stranger@mail.example"))
    await kit.take(message(ics(method="CANCEL", status="CANCELLED", sequence=1), method="CANCEL"))
    text = caplog.text
    assert f"outcome=scheduled reason=- by={who(ALEX)} agent=north-star start=2026-12-15T17:00Z" in text
    assert "outcome=dropped reason=not-permitted" in text and "outcome=cancelled" in text
    for private in ("Secret", "merger", "@", CODE, "7kq2m9d0v1example", "Weekly sync", "stranger", "alex", "mail.example"):
        assert private not in text


async def test_the_outcome_hook_sees_every_outcome(kit):
    await kit.take(message(ics()))
    await kit.take(b"")
    assert [o.result for o in kit.outcomes] == ["scheduled", "ignored"]


async def test_being_taken_off_the_guest_list_drops_the_planned_join(kit):
    plus = "meetings+quill@switchboard.example"
    assert (await kit.take(message(ics(attendees=(ALEX, plus)), to=plus))).result == "scheduled"
    outcome = await kit.take(message(ics(attendees=(ALEX,), sequence=1), to=plus))
    assert (outcome.result, outcome.reason) == ("cancelled", "uninvited")
    assert kit.planned() == []


async def test_only_an_older_version_without_us_is_ignored_as_stale(kit):
    plus = "meetings+quill@switchboard.example"
    assert (await kit.take(message(ics(attendees=(ALEX, plus), sequence=2), to=plus))).result == "scheduled"
    outcome = await kit.take(message(ics(attendees=(ALEX,), sequence=1), to=plus))  # older: a stale copy
    assert (outcome.result, outcome.reason) == ("ignored", "not-invited")
    assert len(kit.planned()) == 1
    # As new as the plan: calendars drop a guest without raising the sequence, so this takes us off.
    outcome = await kit.take(message(ics(attendees=(ALEX,), sequence=2), to=plus))
    assert (outcome.result, outcome.reason) == ("cancelled", "uninvited")
    assert kit.planned() == []
