"""Results that outlive the call that asked for them, and the call that brings them back.

    call ends, its job unfinished or its result never read out -> a PendingResult is kept
    the caller asked for it (``mark``) and the job finishes    -> the switchboard rings them
    /twilio/voice for that very call -> PIN -> the agent's voice, with the job attached
    a later call-in that reaches the same agent                -> the job attached there too

Nobody is rung who did not ask, and nobody between the quiet hours. A result counts
as delivered only once a ``check`` has returned it on a call. Everything is in memory
and bounded: a restart forgets it.

The ``ResultDesk`` only keeps the books and dials. Who the person at the far end is
stays with the front door (the PIN), and what the result says stays with the bridge.

Log lines name the task id, agent, attempt, outcome and durations. Numbers, names,
PINs, tokens, caller refs and request or result text are never logged.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, time as clock_time
from secrets import token_urlsafe
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

from switchboard_sdk.auth.tiers import Tier

if TYPE_CHECKING:  # frontdoor imports this module
    from switchboard_sdk.telephony.calls import CallState

log = logging.getLogger(__name__)

DEFAULT_QUIET_HOURS = "22:00-07:00"
DEFAULT_TZ = "UTC"
ANSWERED_FOR = 3600.0  # how long an answered result call is taken to be still going, its end unreported


def lock_key(person: Any) -> str:
    """Failures count against the person, not the number: every number they hold shares one budget."""
    return "user:" + person.username.casefold()


@dataclass(frozen=True)
class QuietHours:
    """A daily window, in one timezone, in which nobody is rung. ``start == end`` means never."""

    start: clock_time = clock_time(22, 0)
    end: clock_time = clock_time(7, 0)
    tz: ZoneInfo = ZoneInfo(DEFAULT_TZ)

    @classmethod
    def parse(cls, hours: str, tz: str) -> "QuietHours":
        """``"22:00-07:00"`` in the named timezone; ``""``, ``"off"`` or ``"none"`` for no quiet hours."""
        try:
            zone = ZoneInfo(tz.strip())
        except Exception:
            raise ValueError(f"unknown timezone: {tz!r}") from None
        text = hours.strip().casefold()
        if text in ("", "off", "none"):
            return cls(clock_time(0, 0), clock_time(0, 0), zone)
        try:
            first, last = text.split("-")
            start, end = (datetime.strptime(part.strip(), "%H:%M").time() for part in (first, last))
        except ValueError:
            raise ValueError(f"quiet hours must look like 22:00-07:00, not {hours!r}") from None
        if start == end:
            raise ValueError('quiet hours that start and end together are empty: say "off" instead')
        return cls(start, end, zone)

    def contains(self, at: float) -> bool:
        local = datetime.fromtimestamp(at, self.tz).time()
        if self.start == self.end:
            return False
        if self.start < self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end  # the window runs over midnight


@dataclass
class ResultOptions:
    quiet: QuietHours = field(default_factory=QuietHours)
    max_attempts: int = 3
    retry_delays: tuple[float, ...] = (600.0, 1800.0)  # built-in driver: between one attempt and the next
    first_delay: float = 5.0  # built-in driver: lets the line clear before the first ring
    pin_window: float = 600.0  # how long a placed result call may still be answered with a PIN
    max_entries: int = 50
    ttl: float = 86400.0
    poll: float = 30.0  # built-in driver: how often it looks whether a call it placed is over


@dataclass
class PendingResult:
    """One job whose call ended before its result was read out."""

    task_id: str  # opaque and random; the only name this result has outside the switchboard
    caller_ref: str = field(repr=False)  # opaque: stands for the person towards the routine
    lock_key: str = field(repr=False)
    number: str = field(repr=False)  # the number the call was with
    agent: str
    tier: Tier  # the tier the job ran at; the result is never given to a call below it
    job_id: str
    created: float
    ring: bool = False  # the caller asked to be called back
    attempts: int = 0
    delivered: bool = False
    missed: bool = False  # the routine gave up: no more ringing, the result waits for a call-in
    outcome: str = "unknown"  # of the latest attempt: dialing, no_answer, busy, auth_failed, delivered
    call_sid: str | None = field(default=None, repr=False)  # the latest result call placed
    driver: str = "none"  # who places the attempts: none, builtin or routine
    routine_fired: bool = False
    driving: bool = False


@dataclass
class ResultCall:
    """A call the switchboard placed to bring a result back. Only these SIDs take a PIN for it."""

    task_id: str
    lock_key: str = field(repr=False)
    number: str = field(repr=False)
    pin_until: float
    placed: float
    answered: bool = False  # a PIN or code was accepted on it
    auth_failed: bool = False
    ended: bool = False


@dataclass
class _Live:
    """A job on a call that is still up."""

    job_id: str
    tier: Tier
    ring: bool = False
    delivered: bool = False
    task_id: str | None = None  # set when the job came from a pending result


class ResultStore:
    """In memory, task id -> PendingResult. Bounded in count and in age."""

    def __init__(self, limit: int = 50, ttl: float = 86400.0):
        self._limit = max(1, limit)
        self._ttl = ttl
        self._items: dict[str, PendingResult] = {}

    def __len__(self) -> int:
        return len(self._items)

    def get(self, task_id: str) -> PendingResult | None:
        return self._items.get(task_id)

    def prune(self, now: float) -> None:
        for task_id in [t for t, p in self._items.items() if now - p.created >= self._ttl]:
            del self._items[task_id]

    def add(self, pending: PendingResult, now: float) -> None:
        self.prune(now)
        while len(self._items) >= self._limit:
            # One that was delivered is only kept for the record; else the oldest goes.
            oldest = min(self._items.values(), key=lambda p: (not p.delivered, p.created))
            del self._items[oldest.task_id]
        self._items[pending.task_id] = pending

    def waiting(self, key: str, agent: str, tier: Tier) -> PendingResult | None:
        """The newest undelivered result this person left with this agent that this tier may hear."""
        found = [
            p for p in self._items.values()
            if p.lock_key == key and p.agent == agent and not p.delivered and p.tier <= tier
        ]
        return max(found, key=lambda p: p.created) if found else None


class _Bridge(Protocol):
    def job(self, job_id: str) -> Any: ...

    async def wait(self, job_id: str) -> Any: ...


class ResultDesk:
    """Keeps undelivered results and places the calls that bring them back."""

    def __init__(
        self,
        *,
        bridge: _Bridge,
        place_call: Callable[[str], Awaitable[str]] | None,
        clock: Callable[[], float],
        options: ResultOptions | None = None,
    ):
        self._bridge = bridge
        self._place_call = place_call
        self._clock = clock
        self._options = options or ResultOptions()
        self.store = ResultStore(self._options.max_entries, self._options.ttl)
        self.result_calls: dict[str, ResultCall] = {}  # placed call SID -> what it was placed for
        self._live: dict[tuple[str, str], _Live] = {}  # (call sid, agent name) -> job on a call still up
        self._answered: dict[str, str] = {}  # result call SID -> the task its PIN was accepted for
        self._tasks: set[asyncio.Task] = set()
        self._dialling = asyncio.Lock()
        # Set by eleven mode: fires the ElevenLabs routine for a task, True if it took it.
        self.routine: Callable[[PendingResult], Awaitable[bool]] | None = None

    # --- a call in progress -----------------------------------------------------------

    def started(self, call_sid: str, agent: str, job_id: str, tier: Tier) -> None:
        self._live[(call_sid, agent)] = _Live(job_id=job_id, tier=tier)

    def mark(self, call_sid: str, agent: str) -> str:
        """The caller asked to be rung when this call's job with ``agent`` is done.

        ``ok``, or why not: ``unavailable`` (this line cannot dial), ``none`` (no such job),
        ``finished`` (it is already over: read it out instead).
        """
        if self._place_call is None:
            return "unavailable"
        live = self._live.get((call_sid, agent))
        if live is None or live.delivered:
            return "none"
        job = self._bridge.job(live.job_id)
        if job is None:
            return "none"
        if job.status != "running":
            return "finished"
        live.ring = True
        return "ok"

    def checked(self, call_sid: str, job_id: str) -> None:
        """A check has just returned this job's outcome on this call: that is delivery."""
        for (sid, _agent), live in self._live.items():
            if sid != call_sid or live.job_id != job_id or live.delivered:
                continue
            live.delivered = True
            pending = self.store.get(live.task_id) if live.task_id else None
            if pending is not None and not pending.delivered:
                pending.delivered, pending.outcome = True, "delivered"
                log.info(
                    "result delivered: task=%s agent=%s attempt=%d outcome=delivered waited=%.0fs",
                    pending.task_id, pending.agent, pending.attempts, self._clock() - pending.created,
                )

    def claim(self, state: "CallState", agent: str) -> PendingResult | None:
        """The result to attach as this call is handed to ``agent``, if one is waiting for this caller.

        The call must be the person's own and at a tier no lower than the job ran at. A job
        the call started itself and has not yet heard comes first: nothing is attached over it.
        """
        if state.person is None:
            return None
        self.store.prune(self._clock())
        live = self._live.get((state.call_sid, agent))
        if live is not None and not live.delivered:
            if live.task_id is None:
                return None
            pending = self.store.get(live.task_id)  # handed to the same agent again
            return pending if pending is not None and not pending.delivered else None
        key = lock_key(state.person)
        answered = self.store.get(self._answered.get(state.call_sid, ""))
        if (
            answered is not None and not answered.delivered and answered.agent == agent
            and answered.lock_key == key and answered.tier <= state.tier
        ):
            pending = answered
        else:
            pending = self.store.waiting(key, agent, state.tier)
        if pending is None:
            return None
        self._live[(state.call_sid, agent)] = _Live(job_id=pending.job_id, tier=pending.tier, task_id=pending.task_id)
        return pending

    # --- a call that ended ------------------------------------------------------------

    def call_ended(self, call_sid: str, state: "CallState | None", call_status: str) -> None:
        now = self._clock()
        self.store.prune(now)
        placed = self.result_calls.get(call_sid)
        if placed is not None and not placed.ended:
            placed.ended = True
            pending = self.store.get(placed.task_id)
            if pending is not None and not pending.delivered and pending.call_sid == call_sid:
                if call_status == "busy":
                    pending.outcome = "busy"
                else:  # rang out, voicemail, hung up, or answered and gone before the result was read
                    pending.outcome = "auth_failed" if placed.auth_failed else "no_answer"
                log.info(
                    "result call-back: task=%s agent=%s attempt=%d outcome=%s duration=%.0fs",
                    pending.task_id, pending.agent, pending.attempts, pending.outcome, now - placed.placed,
                )
        self._answered.pop(call_sid, None)
        self._forget_old_calls(now)
        for key in [key for key in self._live if key[0] == call_sid]:
            live = self._live.pop(key)
            if live.delivered or state is None or state.person is None:
                continue
            if live.task_id is not None:  # it was waiting already and still is
                pending = self.store.get(live.task_id)
                if pending is not None and live.ring and not pending.delivered:
                    pending.ring, pending.missed = True, False
                    self._drive(pending)
                continue
            pending = PendingResult(
                task_id=token_urlsafe(16), caller_ref=token_urlsafe(16), lock_key=lock_key(state.person),
                number=state.from_number, agent=key[1], tier=live.tier, job_id=live.job_id, created=now,
                ring=live.ring,
            )
            self.store.add(pending, now)
            log.info("result kept: task=%s agent=%s call_back=%s", pending.task_id, pending.agent,
                     "yes" if pending.ring else "no")
            if pending.ring:
                self._drive(pending)

    def _forget_old_calls(self, now: float) -> None:
        """Placed calls past their PIN window: gone once ended, or once their end is overdue."""
        for sid, call in list(self.result_calls.items()):
            if call.pin_until <= now and (call.ended or call.placed + ANSWERED_FOR <= now):
                del self.result_calls[sid]
                self._answered.pop(sid, None)

    # --- the result call --------------------------------------------------------------

    def placed(self, call_sid: str) -> bool:
        """Whether the switchboard placed this call to bring a result back (still good or not)."""
        return call_sid in self.result_calls

    def for_call(self, state: "CallState") -> PendingResult | None:
        """The result this call may be answered for with a PIN, or None.

        Only the very call the switchboard placed counts: its SID, outbound, to the number
        it dialled, for the person it dialled, inside the window, not yet answered, and
        only while the result is still undelivered.
        """
        placed = self.result_calls.get(state.call_sid)
        if placed is None or placed.ended or placed.answered or not state.outbound or state.person is None:
            return None
        if lock_key(state.person) != placed.lock_key or state.from_number != placed.number:
            return None
        if placed.pin_until <= self._clock():
            return None
        pending = self.store.get(placed.task_id)
        if pending is None or pending.delivered or pending.call_sid != state.call_sid:
            return None
        return pending

    def auth_failed(self, call_sid: str) -> None:
        placed = self.result_calls.get(call_sid)
        if placed is not None:
            placed.auth_failed = True

    def answered(self, call_sid: str) -> None:
        """A PIN or code was accepted on this result call: it takes no second one."""
        placed = self.result_calls.get(call_sid)
        if placed is not None:
            placed.answered, placed.auth_failed = True, False
            self._answered[call_sid] = placed.task_id

    def agent_for(self, call_sid: str) -> str | None:
        """The agent an answered result call goes to."""
        pending = self.store.get(self._answered.get(call_sid, ""))
        return None if pending is None else pending.agent

    # --- placing attempts -------------------------------------------------------------

    def _in_flight(self, pending: PendingResult, now: float) -> bool:
        """Whether ringing now would interrupt: a result call is out, or the caller has it on a live call."""
        if any(live.task_id == pending.task_id and not live.delivered for live in self._live.values()):
            return now < pending.created + self._options.ttl  # a call whose end was never reported does not block for ever
        placed = self.result_calls.get(pending.call_sid or "")
        if placed is None or placed.ended:
            return False
        return now < placed.pin_until or (placed.answered and now < placed.placed + ANSWERED_FOR)

    async def dial(self, pending: PendingResult) -> str:
        """Place the next attempt unless one is in flight: dialing, delivered, unknown, quiet_hours or exhausted."""
        async with self._dialling:
            now = self._clock()
            self.store.prune(now)
            self._forget_old_calls(now)
            if self.store.get(pending.task_id) is not pending:
                return "unknown"
            if pending.delivered:
                return "delivered"
            job = self._bridge.job(pending.job_id)
            if not pending.ring or self._place_call is None or job is None or job.status == "running":
                return "unknown"  # nobody asked to be rung, or there is nothing to bring yet
            if self._in_flight(pending, now):
                return "dialing"
            if pending.missed or pending.attempts >= self._options.max_attempts:
                return "exhausted"
            if self._options.quiet.contains(now):
                log.info("result call-back: task=%s agent=%s attempt=%d outcome=quiet_hours",
                         pending.task_id, pending.agent, pending.attempts + 1)
                return "quiet_hours"
            pending.attempts += 1
            try:
                sid = await self._place_call(pending.number)
                if not sid:
                    raise ValueError("no call SID")
            except Exception as exc:
                pending.outcome = "no_answer"
                log.error("result call-back: task=%s agent=%s attempt=%d outcome=not_placed (%s)",
                          pending.task_id, pending.agent, pending.attempts, type(exc).__name__)
                return "dialing"  # the attempt is spent; its outcome reads no_answer
            self.result_calls[sid] = ResultCall(
                task_id=pending.task_id, lock_key=pending.lock_key, number=pending.number,
                pin_until=now + self._options.pin_window, placed=now,
            )
            pending.call_sid, pending.outcome = sid, "dialing"
            log.info("result call-back: task=%s agent=%s attempt=%d outcome=dialing",
                     pending.task_id, pending.agent, pending.attempts)
            return "dialing"

    def _drive(self, pending: PendingResult) -> None:
        if pending.driving:
            return
        pending.driving = True
        task = asyncio.create_task(self._driven(pending))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _driven(self, pending: PendingResult) -> None:
        try:
            try:
                job = await self._bridge.wait(pending.job_id)
            except Exception as exc:
                log.warning("result call-back: task=%s agent=%s outcome=unknown (%s)", pending.task_id,
                            pending.agent, type(exc).__name__)
                return
            now = self._clock()
            log.info("result ready: task=%s agent=%s outcome=%s after=%.0fs", pending.task_id, pending.agent,
                     job.status, now - pending.created)
            if pending.delivered or not pending.ring or self.store.get(pending.task_id) is not pending:
                return
            if self._options.quiet.contains(now):
                # Finished in the quiet hours: it waits for the caller's next call.
                log.info("result call-back: task=%s agent=%s attempt=%d outcome=quiet_hours",
                         pending.task_id, pending.agent, pending.attempts + 1)
                return
            if self.routine is not None and not pending.routine_fired:
                try:
                    fired = await self.routine(pending)
                except Exception as exc:
                    fired = False
                    log.error("result routine: task=%s agent=%s outcome=failed (%s); retrying from here",
                              pending.task_id, pending.agent, type(exc).__name__)
                if fired:
                    pending.routine_fired, pending.driver = True, "routine"
                    log.info("result routine: task=%s agent=%s outcome=fired", pending.task_id, pending.agent)
                    return
            pending.driver = "builtin"
            await asyncio.sleep(self._options.first_delay)
            delays = iter(self._options.retry_delays)
            while True:
                while self._in_flight(pending, self._clock()):
                    await asyncio.sleep(self._options.poll)
                before = pending.attempts
                if await self.dial(pending) != "dialing":
                    return  # delivered, out of attempts, quiet hours, or gone
                if pending.attempts == before:
                    continue  # something else got on the line first: wait for it
                delay = next(delays, None)
                if delay is None:
                    return
                await asyncio.sleep(delay)
        finally:
            pending.driving = False

    # --- what the routine asks --------------------------------------------------------

    def _known(self, task_id: object) -> PendingResult | None:
        self.store.prune(self._clock())
        return self.store.get(task_id) if isinstance(task_id, str) and len(task_id) <= 64 else None

    async def request(self, task_id: object, caller_ref: object) -> str:
        """The routine asks for the next attempt. Only for a task it was fired for, by its caller ref."""
        pending = self._known(task_id)
        if (
            pending is None or not isinstance(caller_ref, str)
            or not hmac.compare_digest(caller_ref.encode("utf-8"), pending.caller_ref.encode("utf-8"))
        ):
            return "unknown"
        if pending.delivered:
            return "delivered"
        if pending.driver != "routine":
            return "unknown"
        return await self.dial(pending)

    def outcome(self, task_id: object) -> str:
        pending = self._known(task_id)
        if pending is None:
            return "unknown"
        if pending.delivered:
            return "delivered"
        if pending.outcome == "dialing" and not self._in_flight(pending, self._clock()):
            return "no_answer"  # the call's end was never reported
        return pending.outcome

    def note_missed(self, task_id: object) -> None:
        """The routine gave up. The result stays for the next call-in; nothing more is dialled."""
        pending = self._known(task_id)
        if pending is None or pending.delivered:
            return
        if not pending.missed:
            pending.missed = True
            log.warning("result call-back: task=%s agent=%s attempt=%d outcome=missed", pending.task_id,
                        pending.agent, pending.attempts)
