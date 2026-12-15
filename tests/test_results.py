"""Results kept past a hang-up: the quiet hours and the bounded store. No network, no clock."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from switchboard_sdk.voice.results import PendingResult, QuietHours, ResultOptions, ResultStore
from switchboard_sdk.auth.tiers import Tier

ZONE = ZoneInfo("America/Guatemala")


def at(hour, minute=0, tz=ZONE, day=14):
    return datetime(2026, 12, day, hour, minute, tzinfo=tz).timestamp()


def pending(n=1, created=0.0, **more):
    fields = dict(
        task_id=f"task-{n}", caller_ref=f"ref-{n}", lock_key="user:sam.sample", number="+15550100002",
        agent="north-star", tier=Tier.KNOWN, job_id=f"job-{n}", created=created,
    )
    return PendingResult(**{**fields, **more})


# --- quiet hours ----------------------------------------------------------------------


def test_the_default_quiet_hours_are_ten_at_night_to_seven_utc():
    utc = ZoneInfo("UTC")
    quiet = ResultOptions().quiet
    assert quiet == QuietHours.parse("22:00-07:00", "UTC")
    assert quiet.contains(at(22, 0, utc)) and quiet.contains(at(23, 59, utc)) and quiet.contains(at(3, tz=utc))
    assert quiet.contains(at(6, 59, utc))
    assert not quiet.contains(at(7, 0, utc)) and not quiet.contains(at(12, tz=utc)) and not quiet.contains(at(21, 59, utc))


def test_quiet_hours_are_local_to_the_configured_timezone():
    quiet = QuietHours.parse("22:00-07:00", "America/Guatemala")
    assert quiet.contains(at(4, tz=ZoneInfo("UTC")))        # 22:00 the day before in Guatemala
    assert not quiet.contains(at(23, tz=ZoneInfo("UTC")))   # 17:00 in Guatemala
    assert QuietHours.parse("22:00-07:00", "UTC").contains(at(23, tz=ZoneInfo("UTC")))


def test_quiet_hours_within_one_day_and_none_at_all():
    siesta = QuietHours.parse("13:00-15:30", "America/Guatemala")
    assert siesta.contains(at(13)) and siesta.contains(at(15, 29)) and not siesta.contains(at(15, 30))
    for off in ("", "off", "none", " OFF "):
        never = QuietHours.parse(off, "America/Guatemala")
        assert not never.contains(at(3)) and not never.contains(at(23))


@pytest.mark.parametrize("bad", ["22", "22:00", "22:00-", "25:00-07:00", "22:61-07:00", "ten-seven", "22:00-22:00"])
def test_malformed_quiet_hours_are_refused(bad):
    with pytest.raises(ValueError):
        QuietHours.parse(bad, "America/Guatemala")


def test_an_unknown_timezone_is_refused():
    with pytest.raises(ValueError, match="Nowhere"):
        QuietHours.parse("22:00-07:00", "Mars/Nowhere")


# --- the store ------------------------------------------------------------------------


def test_the_store_keeps_at_most_its_limit_and_drops_the_oldest():
    store = ResultStore(limit=3, ttl=1000)
    for n in range(1, 6):
        store.add(pending(n, created=float(n)), now=float(n))
    assert len(store) == 3
    assert store.get("task-1") is None and store.get("task-2") is None
    assert [store.get(f"task-{n}").job_id for n in (3, 4, 5)] == ["job-3", "job-4", "job-5"]


def test_a_delivered_result_is_dropped_before_one_still_waiting():
    store = ResultStore(limit=2, ttl=1000)
    store.add(pending(1, created=1.0), now=1.0)
    store.add(pending(2, created=2.0, delivered=True), now=2.0)
    store.add(pending(3, created=3.0), now=3.0)
    assert store.get("task-2") is None and store.get("task-1") is not None and store.get("task-3") is not None


def test_results_expire():
    store = ResultStore(limit=50, ttl=86400)
    store.add(pending(1, created=100.0), now=100.0)
    store.prune(100.0 + 86399)
    assert store.get("task-1") is not None
    store.prune(100.0 + 86400)
    assert store.get("task-1") is None and len(store) == 0


def test_the_default_bounds_are_fifty_entries_and_a_day():
    options = ResultOptions()
    assert (options.max_entries, options.ttl) == (50, 86400.0)
    assert (options.max_attempts, options.retry_delays, options.pin_window) == (3, (600.0, 1800.0), 600.0)


def test_waiting_picks_the_newest_undelivered_result_the_tier_may_hear():
    store = ResultStore(limit=50, ttl=1000)
    store.add(pending(1, created=1.0), now=1.0)
    store.add(pending(2, created=2.0), now=2.0)
    store.add(pending(3, created=3.0, tier=Tier.ADMIN), now=3.0)
    store.add(pending(4, created=4.0, agent="vault"), now=4.0)
    store.add(pending(5, created=5.0, lock_key="user:someone.else"), now=5.0)
    store.add(pending(6, created=6.0, delivered=True), now=6.0)

    assert store.waiting("user:sam.sample", "north-star", Tier.KNOWN).task_id == "task-2"
    assert store.waiting("user:sam.sample", "north-star", Tier.ADMIN).task_id == "task-3"
    assert store.waiting("user:sam.sample", "finder", Tier.ADMIN) is None


def test_a_pending_result_keeps_the_number_and_the_caller_ref_out_of_its_repr():
    shown = repr(pending(1))
    assert "+15550100002" not in shown and "ref-1" not in shown and "sam.sample" not in shown


# --- the desk, on its own ---------------------------------------------------------------


class _Job:
    status = "done"


class _Bridge:
    def job(self, job_id):
        return _Job()

    async def wait(self, job_id):
        return _Job()


class _Person:
    username = "Sam.Sample"


class _State:
    def __init__(self, call_sid, from_number, outbound=True, person=_Person()):
        self.call_sid, self.from_number, self.outbound, self.person = call_sid, from_number, outbound, person
        self.tier = Tier.KNOWN


def _desk(dialled):
    from switchboard_sdk.voice.results import ResultDesk

    async def place_call(number):
        dialled.append(number)
        return f"CAplaced{len(dialled)}"

    return ResultDesk(bridge=_Bridge(), place_call=place_call, clock=lambda: at(12), options=ResultOptions())


async def test_the_desk_dials_nobody_who_did_not_ask():
    dialled = []
    desk = _desk(dialled)
    unasked = pending(1, created=at(12))
    desk.store.add(unasked, at(12))
    assert await desk.dial(unasked) == "unknown" and dialled == []

    unasked.ring = True
    assert await desk.dial(unasked) == "dialing" and dialled == ["+15550100002"]
    assert await desk.dial(pending(2, created=at(12), ring=True)) == "unknown"  # not one the desk holds


async def test_a_placed_call_counts_only_to_the_number_and_person_it_was_placed_for():
    dialled = []
    desk = _desk(dialled)
    asked = pending(1, created=at(12), ring=True)
    desk.store.add(asked, at(12))
    await desk.dial(asked)

    assert desk.for_call(_State("CAplaced1", "+15550100002")) is asked
    assert desk.for_call(_State("CAplaced1", "+15550100009")) is None  # the same person on another number
    assert desk.for_call(_State("CAplaced1", "+15550100002", outbound=False)) is None
    assert desk.for_call(_State("CAplaced1", "+15550100002", person=None)) is None
    assert desk.for_call(_State("CAother", "+15550100002")) is None
    assert desk.placed("CAplaced1") and not desk.placed("CAother")


async def test_placed_calls_are_forgotten_once_they_are_over_or_overdue():
    dialled, now = [], [at(12)]
    desk = _desk(dialled)
    desk._clock = lambda: now[0]
    asked = pending(1, created=at(12), ring=True)
    desk.store.add(asked, at(12))
    await desk.dial(asked)
    desk.call_ended("CAplaced1", None, "no-answer")
    assert desk.placed("CAplaced1")  # still known inside its window: a replay of the SID is hung up
    await desk.dial(asked)
    assert set(desk.result_calls) == {"CAplaced1", "CAplaced2"}

    now[0] += 601  # the first ended; the second's end was never reported
    desk.call_ended("CAunrelated", None, "completed")
    assert set(desk.result_calls) == {"CAplaced2"}
    now[0] += 3600
    desk.call_ended("CAunrelated", None, "completed")
    assert desk.result_calls == {}
