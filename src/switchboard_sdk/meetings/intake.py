"""From one raw mail message to a planned meeting join, or to nothing.

    handle(raw) -> read the invitation -> is the sender who the invitation says, and in the
                   directory? (switchboard_sdk.meetings.inviteauth) -> which agent -> plan or cancel
                   (switchboard_sdk.meetings.schedule)

Anything that is not a verifiable invitation from an organizer on the invite allowlist
(``switchboard_sdk.meetings.inviteallow``) is dropped. The organizer need not be in the directory, and an
invitation never earns more than tier KNOWN. The same gate is asked again when the join is due
(``InviteGate.recheck``), because the allowlist, the agents and the personas can all change
between the invitation and the meeting. Nothing is ever joined for anyone else, and no reply is sent: ``on_outcome`` is the
hook for a courtesy reply later.

Which agent joins, first match wins:
1. a line ``agent: <name>`` in the event description;
2. plus-addressing, ``meetings+<name>@…``, in the event's attendees or the message's recipients;
3. the configured default agent.
A name that is not a directory agent with a persona file (or is the operator) plans nothing;
there is no silent fall-back to the default.

Log lines carry an outcome, a fixed reason, and for verified organizers a short tag
(a hash, ``inviteallow.who``), the agent name and start time. Never a subject, address, meeting code or any other message text.
"""
from __future__ import annotations

import html
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from email.message import EmailMessage

from switchboard_sdk.directory import Directory
from switchboard_sdk.meetings.inviteallow import InviteAllow, address_key, who
from switchboard_sdk.meetings.inviteauth import NotAuthorised, TrustHeader, authorise
from switchboard_sdk.meetings.invites import Event, Invite, InviteError, read_invite, read_message
from switchboard_sdk.meetings.schedule import MeetScheduler, Planned, _stamp

log = logging.getLogger(__name__)

_BREAK = re.compile(r"<\s*(?:br|/p|/div|/li)\b[^>]*>", re.I)
_TAG = re.compile(r"<[^>]{0,500}>")
_AGENT_LINE = re.compile(r"^[ \t]*agent[ \t]*:[ \t]*(\S[^\n]{0,60}?)[ \t]*$", re.I | re.M)
_RECIPIENT_HEADERS = ("To", "Cc", "Delivered-To", "X-Original-To")


@dataclass(frozen=True)
class Outcome:
    """What became of one event of one message. ``organizer`` is set only once the sender is verified."""

    result: str  # scheduled | updated | cancelled | ignored | dropped
    reason: str = ""
    organizer: str | None = None  # the verified organizer address
    agent: str | None = None
    start: float | None = None


def named_in_description(description: str) -> str | None:
    text = html.unescape(_TAG.sub("", _BREAK.sub("\n", description)))
    match = _AGENT_LINE.search(text)
    return match.group(1) if match else None


def plus_tag(addresses: tuple[str, ...], mailbox: str) -> str | None:
    """The ``tag`` of the first ``local+tag@domain`` among the addresses, for our ``local@domain``."""
    key = address_key(mailbox)
    if key is None:
        return None
    local, domain = key.rsplit("@", 1)
    for address in addresses:
        candidate = address_key(address)
        if candidate is None:
            continue
        theirs, their_domain = candidate.rsplit("@", 1)
        if their_domain == domain and theirs.startswith(local + "+") and len(theirs) > len(local) + 1:
            return theirs[len(local) + 1:]
    return None


def _recipients(message: EmailMessage) -> tuple[str, ...]:
    found: list[str] = []
    for name in _RECIPIENT_HEADERS:
        for header in message.get_all(name) or []:
            try:
                found.extend(a.addr_spec for a in header.addresses)
            except Exception:
                continue
    return tuple(found[:200])


class InviteGate:
    """Who may send which agent by invitation; asked when an invitation arrives and again at join time."""

    def __init__(self, directory: Directory, allow: InviteAllow, has_persona: Callable[[str], bool]):
        self._directory = directory
        self._allow = allow
        self._has_persona = has_persona

    def permits(self, organizer: str | None) -> bool:
        return organizer is not None and self._allow.permits(organizer)

    def agent(self, asked: str) -> str | None:
        """The directory name of an agent that may attend: it exists, is not the operator, has a persona file."""
        agent = self._directory.agent_by_name(asked)
        if agent is None or not self._has_persona(agent.name):
            return None
        return agent.name

    def recheck(self, planned: Planned) -> str | None:
        """Why a planned join must be dropped now, or None: the CURRENT allowlist, agents and personas decide."""
        if not self.permits(planned.requested_by):
            return "not-permitted"
        if self.agent(planned.agent) != planned.agent:
            return "no-such-agent"
        return None


class InviteIntake:
    def __init__(
        self,
        *,
        directory: Directory,
        scheduler: MeetScheduler,
        authserv_id: str,
        mailbox: str,
        default_agent: str,
        gate: InviteGate,
        trust: Callable[[], Awaitable[TrustHeader]] | None = None,
        default_tz: str = "UTC",
        on_outcome: Callable[[Outcome], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self._directory = directory
        self._scheduler = scheduler
        self._authserv_id = authserv_id
        self._mailbox = mailbox
        self._default_agent = default_agent
        self._gate = gate
        self._trust = trust  # the mail server's marker header, when it is set up to add one
        self._default_tz = default_tz
        self._on_outcome = on_outcome  # hook: a courtesy reply to the organizer (no outbound mail yet)
        self._clock = clock

    def _invited(self, event: Event) -> bool:
        """Our mailbox, or a plus-address of it, is among the event's own guests (signed content)."""
        key = address_key(self._mailbox)
        if key is None:
            return False
        local, domain = key.rsplit("@", 1)
        for attendee in event.attendees:
            candidate = address_key(attendee)
            if candidate is None:
                continue
            theirs, their_domain = candidate.rsplit("@", 1)
            if their_domain == domain and (theirs == local or theirs.startswith(local + "+")):
                return True
        return False

    def agent_for(self, event: Event, recipients: tuple[str, ...]) -> str | None:
        """The directory name of the agent to send, or None when the one asked for cannot go."""
        asked = (named_in_description(event.description)
                 or plus_tag((*event.attendees, *recipients), self._mailbox)
                 or self._default_agent)
        return self._gate.agent(asked)

    async def handle(self, raw: bytes) -> list[Outcome]:
        """A message that cannot be used is dropped and logged without its content; that never raises.

        The one thing that does raise is failing to read the trust header's secret: the caller
        (the mailbox poller) then leaves the message unread and tries again later.
        """
        trust = await self._trust() if self._trust is not None else None
        try:
            outcomes = self._handle(raw, trust)
        except Exception as exc:
            outcomes = [Outcome("dropped", f"error-{type(exc).__name__}")]
        for outcome in outcomes:
            if outcome.organizer is None:
                log.info("meet invite: outcome=%s reason=%s", outcome.result, outcome.reason or "-")
            else:
                log.info("meet invite: outcome=%s reason=%s by=%s agent=%s start=%s", outcome.result,
                         outcome.reason or "-", who(outcome.organizer), outcome.agent or "-",
                         _stamp(outcome.start) if outcome.start is not None else "-")
            if self._on_outcome is not None:
                try:
                    await self._on_outcome(outcome)
                except Exception as exc:
                    log.warning("meet invite: outcome hook failed (%s)", type(exc).__name__)
        return outcomes

    def _handle(self, raw: bytes, trust: TrustHeader | None) -> list[Outcome]:
        message = read_message(raw)
        try:
            invite = read_invite(message, self._default_tz)
        except InviteError as exc:
            return [Outcome("ignored", str(exc))]
        recipients = _recipients(message)
        return [self._event(raw, trust, invite, event, recipients) for event in invite.events]

    def _event(self, raw: bytes, trust: TrustHeader | None, invite: Invite, event: Event,
               recipients: tuple[str, ...]) -> Outcome:
        try:
            organizer = authorise(raw, event.organizer, authserv_id=self._authserv_id, trust=trust)
        except NotAuthorised as exc:
            return Outcome("dropped", exc.reason)
        if not self._gate.permits(organizer):
            return Outcome("dropped", "not-permitted")  # verified, but a stranger: named nowhere
        start = event.start.timestamp()
        occurrence = event.recurrence_id.timestamp() if event.recurrence_id is not None else None
        if invite.method == "CANCEL" or event.cancelled:
            result = self._scheduler.cancel(event.uid, event.sequence, organizer, occurrence)
            return Outcome("cancelled" if result == "cancelled" else "ignored", "" if result == "cancelled" else result,
                           organizer, start=start)
        if not self._invited(event):
            # Our mailbox is not among the event's guests. Either a genuine invitation to some
            # other event was sent on to us (a replay), or we were taken off the guest list: plan
            # nothing, and drop any plan this organizer's earlier invitation made (fail closed).
            # Calendars often remove a guest without raising SEQUENCE, so a version as new as the
            # plan counts as being taken off: an agent in a meeting it was removed from is worse
            # than a missed join. Only a strictly older version is a stale copy and is ignored.
            newest = max((p.sequence for p in self._scheduler.planned() if p.uid == event.uid), default=None)
            if newest is None or event.sequence < newest:
                return Outcome("ignored", "not-invited", organizer, start=start)
            result = self._scheduler.cancel(event.uid, event.sequence, organizer, occurrence)
            return Outcome("cancelled" if result == "cancelled" else "ignored",
                           "uninvited" if result == "cancelled" else "not-invited", organizer, start=start)
        if event.all_day:
            return Outcome("ignored", "all-day", organizer, start=start)
        code = invite.meet_code(event)
        if code is None:
            return Outcome("ignored", "no-meet-link", organizer, start=start)
        agent = self.agent_for(event, recipients)
        if agent is None:
            return Outcome("ignored", "no-such-agent", organizer, start=start)
        planned = Planned(uid=event.uid, sequence=event.sequence, code=code, agent=agent, requested_by=organizer,
                          start=start, end=event.end.timestamp(), recurrence=event.recurrence, occurrence=occurrence)
        result = self._scheduler.plan(planned)
        if result in ("scheduled", "updated"):
            return Outcome(result, "first-occurrence-only" if event.unexpanded else "", organizer, agent, planned.start)
        return Outcome("ignored", result, organizer, agent, start)
