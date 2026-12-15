"""Upcoming meeting joins: kept on disk, started about a minute before the meeting begins.

    plan(Planned)      add or replace the join for one calendar event (keyed by its UID)
    cancel(uid, ...)   remove it, or leave out one occurrence of a series
    run()              the loop: join what is due, sleep until the next one

Rules, all enforced here:

- A join is started at most once per meeting code, agent and start time, across restarts and
  across different events that point at the same meeting. The mark is written to disk BEFORE
  the join is attempted, so a crash can lose a join but never repeat one.
- A join that is refused or fails is not retried.
- An event that has already ended is never joined; one that is under way is joined at once.
- Only the person who planned an event may replace or cancel it.
- Permission is checked again when the join is due (``recheck``): an organizer taken off the
  allowlist since the invitation, or an agent that is gone, drops the plan.
- A repeating event holds one upcoming occurrence at a time and moves on to the next.

The file (``invites.json`` in the meetings data directory, mode 0600, written atomically)
holds meeting codes, agent names, organizer addresses and times. Log lines name the agent, a
short tag for the organizer (a hash), the start time and the outcome; never a meeting code,
title or address.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from switchboard_sdk.meetings.inviteallow import who
from switchboard_sdk.meetings.invites import Recurrence

log = logging.getLogger(__name__)

FILE_NAME = "invites.json"
LEAD_SECONDS = 60.0
_KEEP_DONE = 86_400.0  # how long after a meeting's end its "already joined" mark is kept

Join = Callable[[str, str, str], Awaitable[object]]  # (meeting code, agent name, organizer address)


@dataclass
class Planned:
    uid: str
    sequence: int
    code: str
    agent: str
    requested_by: str  # the verified organizer address
    start: float  # epoch seconds, UTC
    end: float
    recurrence: Recurrence | None = None
    occurrence: float | None = None  # set when this replaces one occurrence of a series: its original start
    skipped: list[float] = field(default_factory=list)  # occurrences cancelled or replaced one by one

    @property
    def key(self) -> str:
        return self.uid if self.occurrence is None else f"{self.uid}|{int(self.occurrence)}"

    @property
    def length(self) -> float:
        return self.end - self.start

    def to_dict(self) -> dict:
        return {
            "uid": self.uid, "sequence": self.sequence, "code": self.code, "agent": self.agent,
            "requested_by": self.requested_by, "start": self.start, "end": self.end,
            "recurrence": self.recurrence.to_dict() if self.recurrence is not None else None,
            "occurrence": self.occurrence, "skipped": list(self.skipped),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Planned":
        planned = cls(
            uid=str(data["uid"]), sequence=int(data["sequence"]), code=str(data["code"]), agent=str(data["agent"]),
            requested_by=str(data["requested_by"]), start=float(data["start"]), end=float(data["end"]),
            recurrence=Recurrence.from_dict(data["recurrence"]) if data.get("recurrence") else None,
            occurrence=None if data.get("occurrence") is None else float(data["occurrence"]),
            skipped=[float(x) for x in data.get("skipped", [])],
        )
        if not planned.uid or planned.end <= planned.start:
            raise ValueError("bad entry")
        return planned


def _stamp(when: float) -> str:
    return datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _same(a: float, b: float) -> bool:
    return abs(a - b) < 1.0


class MeetScheduler:
    def __init__(
        self,
        *,
        path: str | Path,
        join: Join,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        lead: float = LEAD_SECONDS,
        idle: float = 30.0,
        max_planned: int = 500,
        recheck: Callable[[Planned], str | None] | None = None,
    ):
        self._recheck = recheck  # asked when a join is due: a reason to drop the plan, or None
        self._path = Path(path).expanduser()
        self._join = join
        self._clock = clock
        self._sleep = sleep or self._wait
        self._lead = lead
        self._idle = idle
        self._max = max_planned
        self._planned: dict[str, Planned] = {}
        self._done: dict[str, float] = {}  # "code|agent|start" -> when the mark may be forgotten
        self._wake = asyncio.Event()
        self._stopped = False
        self._load()

    # --- what the intake asks for ----------------------------------------------------------

    def plan(self, planned: Planned) -> str:
        """Add or replace a join. Returns scheduled, updated, stale, ended, other-organizer or full."""
        now = self._clock()
        existing = self._planned.get(planned.key)
        master = self._planned.get(planned.uid) if planned.occurrence is not None else None
        for other in (existing, master):
            if other is not None and other.requested_by != planned.requested_by:
                return "other-organizer"
        if existing is not None and planned.sequence < existing.sequence:
            return "stale"
        if existing is not None:
            for start in existing.skipped:
                self._skip(planned, start)
        if master is not None:
            self._leave_out(master, planned.occurrence, now)
        if planned.recurrence is not None:
            upcoming = planned.recurrence.next_start(now - planned.length)
            if upcoming is not None:
                planned.start, planned.end = upcoming, upcoming + planned.length
            else:
                planned.end = min(planned.end, now)  # the series is over
        if planned.end <= now:
            self._planned.pop(planned.key, None)
            self._save()
            return "ended"
        if existing is None and len(self._planned) >= self._max:
            self._save()
            return "full"
        self._planned[planned.key] = planned
        self._save()
        self._wake.set()
        return "scheduled" if existing is None else "updated"

    def cancel(self, uid: str, sequence: int, requested_by: str, occurrence: float | None = None) -> str:
        """Remove an event, or one occurrence of it. Returns cancelled, unknown, stale or other-organizer."""
        now = self._clock()
        mine = [p for p in self._planned.values() if p.uid == uid]
        if any(p.requested_by != requested_by for p in mine):
            return "other-organizer"
        master = self._planned.get(uid)
        if occurrence is None:
            if master is not None and sequence < master.sequence:
                return "stale"
            for planned in mine:
                del self._planned[planned.key]
        else:
            mine = [p for p in mine if p.occurrence is not None and _same(p.occurrence, occurrence)]
            for planned in mine:
                del self._planned[planned.key]
            if master is not None and (master.recurrence is not None or _same(master.start, occurrence)):
                mine.append(master)
                self._leave_out(master, occurrence, now)
        if not mine:
            return "unknown"
        self._save()
        self._wake.set()
        return "cancelled"

    def planned(self) -> tuple[Planned, ...]:
        return tuple(sorted(self._planned.values(), key=lambda p: p.start))

    # --- the loop --------------------------------------------------------------------------

    async def tick(self) -> float | None:
        """Start every join that is due. Returns the seconds until the next one, None when nothing is planned."""
        now = self._clock()
        for planned in self.planned():
            if planned.start - self._lead > now or self._planned.get(planned.key) is not planned:
                continue
            code, agent, organizer, start, ended = planned.code, planned.agent, planned.requested_by, planned.start, planned.end <= now
            by = who(organizer)
            mark = f"{code}|{agent}|{int(start)}"
            repeat = mark in self._done
            denied = self._recheck(planned) if self._recheck is not None and not ended else None
            if denied is not None:
                del self._planned[planned.key]  # the whole plan, not just this occurrence
                self._save()
                log.warning("meet schedule: agent=%s by=%s start=%s outcome=dropped (%s)", agent, by, _stamp(start), denied)
                continue
            if not ended:
                self._done[mark] = planned.end + _KEEP_DONE
            self._advance(planned, now)
            self._save()  # before the join: at most once, whatever happens next
            if ended or repeat:
                log.info("meet schedule: agent=%s by=%s start=%s outcome=%s", agent, by, _stamp(start),
                         "missed (already ended)" if ended else "skipped (already joined)")
                continue
            try:
                await self._join(code, agent, organizer)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # MeetError texts are fixed sentences written for callers; anything else is named only
                detail = str(exc) if type(exc).__name__ == "MeetError" else type(exc).__name__
                log.warning("meet schedule: agent=%s by=%s start=%s outcome=not joined (%s)", agent, by, _stamp(start), detail)
            else:
                log.info("meet schedule: agent=%s by=%s start=%s outcome=joining", agent, by, _stamp(start))
        if not self._planned:
            return None
        return max(0.0, min(p.start for p in self._planned.values()) - self._lead - self._clock())

    async def run(self) -> None:
        log.info("meet schedule: %d planned", len(self._planned))
        while not self._stopped:
            try:
                delay = await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("meet schedule: tick failed (%s)", type(exc).__name__)
                delay = None
            await self._sleep(self._idle if delay is None else min(delay, self._idle))

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()

    async def _wait(self, seconds: float) -> None:
        """Sleep, but wake at once when the plan changes."""
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(seconds, 0.05))
        except asyncio.TimeoutError:
            pass

    # --- helpers ---------------------------------------------------------------------------

    @staticmethod
    def _skip(planned: Planned, start: float) -> None:
        if not any(_same(start, s) for s in planned.skipped):
            planned.skipped.append(start)
        if planned.recurrence is not None:
            planned.recurrence = planned.recurrence.without(start)

    def _leave_out(self, master: Planned, occurrence: float, now: float) -> None:
        """One occurrence of ``master`` is cancelled or replaced."""
        self._skip(master, occurrence)
        if _same(master.start, occurrence):
            self._advance(master, now, from_start=occurrence - 1)

    def _advance(self, planned: Planned, now: float, from_start: float | None = None) -> None:
        """Move a repeating event to its next occurrence that has not ended; drop anything else."""
        upcoming = None
        if planned.recurrence is not None:
            after = planned.start if from_start is None else from_start
            upcoming = planned.recurrence.next_start(max(after, now - planned.length))
        if upcoming is None:
            self._planned.pop(planned.key, None)
        else:
            planned.start, planned.end = upcoming, upcoming + planned.length

    def _load(self) -> None:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            log.error("meet schedule: store could not be read (%s); starting empty", type(exc).__name__)
            return
        try:
            data = json.loads(text)
            entries = [Planned.from_dict(item) for item in data["planned"]]
            done = {str(k): float(v) for k, v in data.get("done", {}).items()}
        except Exception as exc:
            aside = self._path.with_name(f"{self._path.name}.unreadable-{int(self._clock())}")
            try:
                os.replace(self._path, aside)
            except OSError:
                pass
            log.error("meet schedule: store is not readable (%s); set aside, starting empty", type(exc).__name__)
            return
        self._planned = {entry.key: entry for entry in entries}
        self._done = done

    def _save(self) -> None:
        now = self._clock()
        self._done = {mark: until for mark, until in self._done.items() if until > now}
        data = {"version": 1, "planned": [p.to_dict() for p in self.planned()], "done": self._done}
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".invites-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=1)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
