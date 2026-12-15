"""Calendar invitations as they arrive by mail: the iCalendar part of a message, read tolerantly.

    read_message(raw bytes)   -> email message (standard library parser)
    read_invite(message)      -> Invite: METHOD (REQUEST or CANCEL) and its events, each with UID,
                                 SEQUENCE, start and end in UTC, organizer, attendees, the Google
                                 Meet code if one is given, and a simple recurrence if it has one

Nothing here decides whether a message is to be believed: that is ``switchboard_sdk.meetings.inviteauth``.
Everything read here is sender-controlled text. ``InviteError`` messages are fixed short
reasons and never carry message content, so they are safe to log.

Recurrence: DAILY and WEEKLY rules (INTERVAL, COUNT, UNTIL, BYDAY on weekly, WKST, EXDATE) are
expanded in the event's own time zone, so a 9:00 meeting stays at 9:00 across a clock change.
Any other rule is not expanded: the event keeps only its first occurrence (``Event.unexpanded``).
"""
from __future__ import annotations

import email
import email.policy
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from switchboard_sdk.meetings.meetcode import MeetCodeError, parse_meeting_code

MAX_CALENDAR_BYTES = 256_000
MAX_BODY_CHARS = 200_000
MAX_EVENTS = 50
DEFAULT_LENGTH = timedelta(hours=1)

_NAME = re.compile(r"[A-Za-z0-9-]+")
_MEET_LINK = re.compile(r"(?:https?://)?meet\.google\.com/(?:meet/)?[a-z]{3}-?[a-z]{4}-?[a-z]{3}(?![a-z0-9-])", re.I)
_DATE = re.compile(r"(\d{4})(\d{2})(\d{2})")
_DATETIME = re.compile(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", re.I)
_DURATION = re.compile(r"([+-]?)P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", re.I)
_ESCAPE = re.compile(r"\\(.)", re.S)
_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_RULE_PARTS = frozenset({"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "WKST"})
_CALENDAR_TYPES = frozenset({"text/calendar", "application/ics"})
_MAX_STEPS = 20_000  # days walked when expanding one rule


class InviteError(ValueError):
    """The message holds no usable invitation. The text is a fixed reason, never message content."""


# ---------------------------------------------------------------- iCalendar lines

@dataclass(frozen=True)
class Line:
    name: str
    params: dict[str, str]
    value: str


def unfold(text: str) -> list[str]:
    """Content lines with folded continuations (a line starting with a space or tab) joined back."""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw.strip():
            lines.append(raw)
    return lines


def parse_line(line: str) -> Line | None:
    """``NAME;PARAM=value;PARAM="quoted: value":value``; None for anything that is not that."""
    match = _NAME.match(line)
    if match is None:
        return None
    i = match.end()
    params: dict[str, str] = {}
    while i < len(line) and line[i] == ";":
        equals = line.find("=", i)
        if equals < 0:
            return None
        name = line[i + 1:equals].upper()
        i = equals + 1
        values: list[str] = []
        while True:
            if i < len(line) and line[i] == '"':
                close = line.find('"', i + 1)
                if close < 0:
                    return None
                values.append(line[i + 1:close])
                i = close + 1
            else:
                end = i
                while end < len(line) and line[end] not in ";:,":
                    end += 1
                values.append(line[i:end])
                i = end
            if i < len(line) and line[i] == ",":
                i += 1
                continue
            break
        params[name] = ",".join(values)
    if i >= len(line) or line[i] != ":":
        return None
    return Line(match.group().upper(), params, line[i + 1:])


def _unescape(value: str) -> str:
    return _ESCAPE.sub(lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def _address(value: str) -> str | None:
    text = value.strip()
    if text[:7].casefold() == "mailto:":
        text = text[7:]
    text = text.strip().casefold()
    return text if "@" in text and not re.search(r"[\s<>,;\"]", text) and len(text) <= 254 else None


# ---------------------------------------------------------------- times

def _zone(tzid: str | None, default: tzinfo) -> tzinfo:
    if not tzid:
        return default
    key = tzid.strip().lstrip("/")
    if key.upper() in ("UTC", "Z", "ETC/UTC", "GMT"):
        return timezone.utc
    try:
        return ZoneInfo(key)
    except Exception:  # unknown key, or one that is not a valid key at all
        raise InviteError("unknown time zone") from None


def _zone_key(zone: tzinfo) -> str:
    return zone.key if isinstance(zone, ZoneInfo) else "UTC"


@dataclass(frozen=True)
class _When:
    utc: datetime
    local: datetime  # naive wall time in ``zone``
    zone: tzinfo
    all_day: bool


def _when(value: str, tzid: str | None, default: tzinfo) -> _When:
    text = value.strip()
    match = _DATETIME.fullmatch(text)
    try:
        if match is not None:
            local = datetime(*(int(g) for g in match.groups()[:6]))
            zone = timezone.utc if match.group(7) else _zone(tzid, default)
            return _When(local.replace(tzinfo=zone).astimezone(timezone.utc), local, zone, False)
        match = _DATE.fullmatch(text)
        if match is not None:
            zone = _zone(tzid, default)
            local = datetime.combine(date(*(int(g) for g in match.groups())), time())
            return _When(local.replace(tzinfo=zone).astimezone(timezone.utc), local, zone, True)
    except InviteError:
        raise
    except (ValueError, OverflowError):
        pass
    raise InviteError("unreadable date")


def _duration(value: str) -> timedelta | None:
    match = _DURATION.fullmatch(value.strip())
    if match is None or not any(match.groups()[1:]):
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in match.groups()[1:])
    length = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    return None if match.group(1) == "-" else length


# ---------------------------------------------------------------- recurrence

@dataclass(frozen=True)
class Recurrence:
    """A DAILY or WEEKLY rule, kept as plain values so that it can be stored as JSON."""

    tz: str  # IANA key, or "UTC"
    first: str  # wall time of the first occurrence in ``tz``, ISO without offset
    freq: str  # DAILY | WEEKLY
    interval: int = 1
    count: int | None = None
    until: float | None = None  # last moment an occurrence may start, epoch seconds
    byday: tuple[int, ...] = ()  # weekly only; Monday is 0
    wkst: int = 0
    exdates: tuple[float, ...] = ()  # occurrence starts left out, epoch seconds

    def starts(self, after: float | None = None) -> Iterator[float]:
        """Occurrence starts (epoch seconds) in order; with ``after``, only those later than it."""
        zone: tzinfo = timezone.utc if self.tz == "UTC" else ZoneInfo(self.tz)
        first = datetime.fromisoformat(self.first)
        days = self.byday or (first.weekday(),)
        week0 = first.date() - timedelta(days=(first.weekday() - self.wkst) % 7)
        step = 0
        if after is not None and self.count is None:
            # nothing to count: skip straight to the neighbourhood of ``after``
            behind = (datetime.fromtimestamp(after, zone).date() - first.date()).days - 1
            step = max(0, behind - behind % (self.interval * 7))
        emitted = 0
        for step in range(step, step + _MAX_STEPS):
            day = first.date() + timedelta(days=step)
            if self.freq == "DAILY":
                if step % self.interval:
                    continue
            elif day.weekday() not in days or ((day - week0).days // 7) % self.interval:
                continue
            start = datetime.combine(day, first.time()).replace(tzinfo=zone).timestamp()
            emitted += 1
            if self.count is not None and emitted > self.count:
                return
            if self.until is not None and start > self.until:
                return
            if any(abs(start - skipped) < 1 for skipped in self.exdates):
                continue
            if after is None or start > after:
                yield start

    def next_start(self, after: float) -> float | None:
        return next(self.starts(after), None)

    def without(self, start: float) -> "Recurrence":
        """The same rule with one more occurrence left out."""
        if any(abs(start - skipped) < 1 for skipped in self.exdates):
            return self
        return Recurrence(**{**self.to_dict(), "byday": self.byday, "exdates": (*self.exdates, start)})

    def to_dict(self) -> dict:
        return {"tz": self.tz, "first": self.first, "freq": self.freq, "interval": self.interval, "count": self.count,
                "until": self.until, "byday": list(self.byday), "wkst": self.wkst, "exdates": list(self.exdates)}

    @classmethod
    def from_dict(cls, data: dict) -> "Recurrence":
        rule = cls(
            tz=str(data["tz"]), first=str(data["first"]), freq=str(data["freq"]), interval=int(data.get("interval", 1)),
            count=None if data.get("count") is None else int(data["count"]),
            until=None if data.get("until") is None else float(data["until"]),
            byday=tuple(int(d) for d in data.get("byday", ())), wkst=int(data.get("wkst", 0)),
            exdates=tuple(float(x) for x in data.get("exdates", ())),
        )
        if rule.freq not in ("DAILY", "WEEKLY") or rule.interval < 1 or not all(0 <= d <= 6 for d in (*rule.byday, rule.wkst)):
            raise ValueError("bad recurrence")
        datetime.fromisoformat(rule.first)
        if rule.tz != "UTC":
            ZoneInfo(rule.tz)
        return rule


def _recurrence(rule: str, start: _When, exdates: tuple[float, ...]) -> Recurrence | None:
    """The rule if it is one this module expands, else None."""
    parts: dict[str, str] = {}
    for piece in rule.strip().split(";"):
        key, equals, value = piece.partition("=")
        if piece and (not equals or key.upper() in parts):
            return None
        if piece:
            parts[key.upper()] = value.strip().upper()
    if not parts or set(parts) - _RULE_PARTS or parts.get("FREQ") not in ("DAILY", "WEEKLY"):
        return None
    try:
        interval = int(parts.get("INTERVAL", "1"))
        count = int(parts["COUNT"]) if "COUNT" in parts else None
        byday = tuple(_WEEKDAYS[d] for d in parts["BYDAY"].split(",")) if "BYDAY" in parts else ()
        wkst = _WEEKDAYS[parts.get("WKST", "MO")]
    except (ValueError, KeyError):
        return None
    if interval < 1 or interval > 400 or (count is not None and not 1 <= count <= 5000):
        return None
    if byday and parts["FREQ"] != "WEEKLY":
        return None
    until = None
    if "UNTIL" in parts:
        try:
            last = _when(parts["UNTIL"], _zone_key(start.zone), start.zone)
        except InviteError:
            return None
        until = (last.utc + (timedelta(days=1) if last.all_day else timedelta())).timestamp()
    return Recurrence(tz=_zone_key(start.zone), first=start.local.isoformat(), freq=parts["FREQ"], interval=interval,
                      count=count, until=until, byday=tuple(sorted(set(byday))), wkst=wkst, exdates=exdates)


# ---------------------------------------------------------------- events

@dataclass(frozen=True)
class Event:
    uid: str
    sequence: int
    start: datetime  # UTC
    end: datetime  # UTC, later than start
    all_day: bool
    organizer: str | None  # lower case address
    attendees: tuple[str, ...]
    summary: str
    status: str  # upper case; "" when not given
    description: str
    location: str
    conference: str  # X-GOOGLE-CONFERENCE
    recurrence_id: datetime | None  # set on a change to one occurrence of a series
    recurrence: Recurrence | None  # a rule this module expands
    unexpanded: bool  # the event repeats by a rule that is not expanded: first occurrence only

    @property
    def cancelled(self) -> bool:
        return self.status == "CANCELLED"


@dataclass(frozen=True)
class Calendar:
    method: str | None
    events: tuple[Event, ...]


def _event(lines: list[Line], default: tzinfo) -> Event:
    first: dict[str, Line] = {}
    attendees: list[str] = []
    exdate_lines: list[Line] = []
    for line in lines:
        if line.name == "ATTENDEE":
            address = _address(line.value)
            if address is not None and address not in attendees and len(attendees) < 500:
                attendees.append(address)
        elif line.name == "EXDATE":
            exdate_lines.append(line)
        else:
            first.setdefault(line.name, line)

    def text(name: str, limit: int) -> str:
        return _unescape(first[name].value).strip()[:limit] if name in first else ""

    uid = first["UID"].value.strip() if "UID" in first else ""
    if not uid or len(uid) > 500:
        raise InviteError("no usable UID")
    if "DTSTART" not in first:
        raise InviteError("no start time")
    start = _when(first["DTSTART"].value, first["DTSTART"].params.get("TZID"), default)
    end = None
    if "DTEND" in first:
        end = _when(first["DTEND"].value, first["DTEND"].params.get("TZID"), default).utc
    elif "DURATION" in first:
        length = _duration(first["DURATION"].value)
        end = start.utc + length if length else None
    if end is None or end <= start.utc:
        end = start.utc + (timedelta(days=1) if start.all_day else DEFAULT_LENGTH)
    try:
        sequence = max(0, int(first["SEQUENCE"].value.strip())) if "SEQUENCE" in first else 0
    except ValueError:
        sequence = 0
    recurrence_id = None
    if "RECURRENCE-ID" in first:
        recurrence_id = _when(first["RECURRENCE-ID"].value, first["RECURRENCE-ID"].params.get("TZID"), start.zone).utc
    exdates: list[float] = []
    for line in exdate_lines:
        for value in line.value.split(","):
            try:
                exdates.append(_when(value, line.params.get("TZID"), start.zone).utc.timestamp())
            except InviteError:
                continue
    recurrence = None
    has_rule = "RRULE" in first
    if has_rule and recurrence_id is None and not start.all_day:
        recurrence = _recurrence(first["RRULE"].value, start, tuple(exdates[:2000]))
    return Event(
        uid=uid, sequence=sequence, start=start.utc, end=end, all_day=start.all_day,
        organizer=_address(first["ORGANIZER"].value) if "ORGANIZER" in first else None,
        attendees=tuple(attendees), summary=text("SUMMARY", 300),
        status=first["STATUS"].value.strip().upper() if "STATUS" in first else "",
        description=text("DESCRIPTION", 20_000), location=text("LOCATION", 2000),
        conference=text("X-GOOGLE-CONFERENCE", 500), recurrence_id=recurrence_id, recurrence=recurrence,
        unexpanded=has_rule and recurrence is None and recurrence_id is None,
    )


def parse_calendar(text: str, default_tz: str = "UTC") -> Calendar:
    """The VEVENTs of an iCalendar object. Unknown lines and components (VTIMEZONE, VALARM) are skipped.

    Floating times (no ``Z``, no ``TZID``) are taken to be in ``default_tz``.
    """
    default = _zone(default_tz, timezone.utc)
    method: str | None = None
    events: list[Event] = []
    stack: list[str] = []
    current: list[Line] | None = None
    for raw in unfold(text):
        line = parse_line(raw)
        if line is None:
            continue
        if line.name == "BEGIN":
            stack.append(line.value.strip().upper())
            if stack == ["VCALENDAR", "VEVENT"]:
                current = []
        elif line.name == "END":
            if stack == ["VCALENDAR", "VEVENT"] and current is not None:
                if len(events) >= MAX_EVENTS:
                    raise InviteError("too many events")
                events.append(_event(current, default))
                current = None
            if stack:
                stack.pop()
        elif stack == ["VCALENDAR", "VEVENT"] and current is not None:
            if len(current) < 5000:
                current.append(line)
        elif stack == ["VCALENDAR"] and line.name == "METHOD" and method is None:
            method = line.value.strip().upper()
    return Calendar(method, tuple(events))


# ---------------------------------------------------------------- the message

@dataclass(frozen=True)
class Invite:
    method: str  # REQUEST | CANCEL
    events: tuple[Event, ...]
    body_code: str | None  # a Meet code found in the message text, for events that name none themselves

    def meet_code(self, event: Event) -> str | None:
        return find_meet_code(event.conference, event.location, event.description) or self.body_code


def read_message(raw: bytes) -> EmailMessage:
    return email.message_from_bytes(raw, policy=email.policy.default)


def find_meet_code(*texts: str) -> str | None:
    """The first Google Meet code linked in any of the texts, as ``abc-defg-hij``."""
    for text in texts:
        for match in _MEET_LINK.finditer(text or ""):
            try:
                return parse_meeting_code(match.group(0))
            except MeetCodeError:
                continue
    return None


def _part_text(part: EmailMessage, limit: int) -> str | None:
    try:
        payload = part.get_payload(decode=True)
    except Exception:
        return None
    if not isinstance(payload, bytes) or len(payload) > limit:
        return None
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def read_invite(message: EmailMessage, default_tz: str = "UTC") -> Invite:
    """The invitation a message carries, from its ``text/calendar`` part or an ``.ics`` attachment.

    Raises ``InviteError`` when there is none, or when it is not a REQUEST or a CANCEL.
    """
    chosen: tuple[str, Calendar] | None = None
    failure: InviteError | None = None
    bodies: list[str] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        kind = part.get_content_type()
        try:
            filename = (part.get_filename() or "").casefold()
        except Exception:
            filename = ""
        if kind in _CALENDAR_TYPES or filename.endswith(".ics"):
            if chosen is not None:
                continue
            text = _part_text(part, MAX_CALENDAR_BYTES)
            if text is None:
                failure = failure or InviteError("calendar part too large or unreadable")
                continue
            try:
                calendar = parse_calendar(text, default_tz)
            except InviteError as exc:
                failure = failure or exc
                continue
            if not calendar.events:
                continue
            declared = part.get_param("method")
            method = calendar.method or (declared.strip().upper() if isinstance(declared, str) else "") or "REQUEST"
            chosen = (method, calendar)
        elif kind in ("text/plain", "text/html") and sum(map(len, bodies)) < MAX_BODY_CHARS:
            text = _part_text(part, MAX_BODY_CHARS)
            if text is not None:
                bodies.append(text)
    if chosen is None:
        raise failure or InviteError("no calendar part")
    method, calendar = chosen
    if method not in ("REQUEST", "CANCEL"):
        raise InviteError("not a request or a cancellation")
    return Invite(method, calendar.events, find_meet_code(*bodies))
