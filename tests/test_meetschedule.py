"""The join scheduler with a fake clock and a fake join: timing, restart, de-duplication, refusals."""
import json
import stat
from datetime import datetime, timezone

import pytest

from switchboard_sdk.meetings.invites import Recurrence
from switchboard_sdk.meetings.schedule import FILE_NAME, MeetScheduler, Planned

T0 = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc).timestamp()  # one hour before the meeting
START = T0 + 3600
HOUR = 3600.0
DAY = 86_400.0
WEEK = 7 * DAY


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class Joins:
    def __init__(self):
        self.calls = []
        self.fail = None

    async def __call__(self, code, agent, username):
        self.calls.append((code, agent, username))
        if self.fail is not None:
            raise self.fail


def planned(uid="uid-1", start=START, **kw):
    base = dict(uid=uid, sequence=0, code="abc-defg-hij", agent="north-star", requested_by="alex.example",
                start=start, end=start + HOUR)
    base.update(kw)
    return Planned(**base)


def weekly(first=START):
    stamp = datetime.fromtimestamp(first, timezone.utc).replace(tzinfo=None).isoformat()
    return Recurrence(tz="UTC", first=stamp, freq="WEEKLY")


@pytest.fixture
def kit(tmp_path):
    clock, joins = Clock(), Joins()

    def make():
        return MeetScheduler(path=tmp_path / "meetings" / FILE_NAME, join=joins, clock=clock)

    return make, clock, joins, tmp_path / "meetings" / FILE_NAME


# ---------------------------------------------------------------- timing

async def test_a_join_starts_a_minute_before_the_meeting_and_not_earlier(kit):
    make, clock, joins, _ = kit
    s = make()
    assert s.plan(planned()) == "scheduled"
    assert await s.tick() == pytest.approx(3600 - 60)
    clock.now = START - 61
    assert await s.tick() == pytest.approx(1) and joins.calls == []
    clock.now = START - 60
    assert await s.tick() is None
    assert joins.calls == [("abc-defg-hij", "north-star", "alex.example")]
    assert s.planned() == ()


async def test_an_invitation_for_a_meeting_under_way_is_joined_at_once(kit):
    make, clock, joins, _ = kit
    clock.now = START + 600
    s = make()
    assert s.plan(planned()) == "scheduled"
    await s.tick()
    assert len(joins.calls) == 1


async def test_an_event_that_has_ended_is_never_planned_or_joined(kit):
    make, clock, joins, _ = kit
    s = make()
    clock.now = START + HOUR
    assert s.plan(planned()) == "ended" and s.planned() == ()
    clock.now = T0
    s.plan(planned())
    clock.now = START + HOUR + 1  # the service was down for the whole meeting
    assert await s.tick() is None
    assert joins.calls == [] and s.planned() == ()


async def test_joins_happen_in_start_order_and_the_wait_is_until_the_next(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned("late", START + 1800, code="xyz-abcd-efg", agent="quill"))
    s.plan(planned("early"))
    clock.now = START
    assert await s.tick() == pytest.approx(1800 - 60)
    assert [c[1] for c in joins.calls] == ["north-star"]


# ---------------------------------------------------------------- updates and cancels

async def test_a_higher_sequence_replaces_and_a_lower_one_is_stale(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned(sequence=1))
    assert s.plan(planned(sequence=2, start=START + DAY, code="xyz-abcd-efg")) == "updated"
    assert s.plan(planned(sequence=1)) == "stale"
    (entry,) = s.planned()
    assert (entry.start, entry.code, entry.sequence) == (START + DAY, "xyz-abcd-efg", 2)
    clock.now = START
    await s.tick()
    assert joins.calls == []  # the old time no longer counts


async def test_an_update_into_the_past_removes_the_plan(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned())
    assert s.plan(planned(sequence=1, start=T0 - DAY)) == "ended" and s.planned() == ()


async def test_cancel_removes_and_is_checked_for_sequence_and_owner(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned(sequence=3))
    assert s.cancel("uid-1", 2, "alex.example") == "stale"
    assert s.cancel("uid-1", 3, "sam.sample") == "other-organizer"
    assert s.cancel("other", 9, "alex.example") == "unknown"
    assert len(s.planned()) == 1
    assert s.cancel("uid-1", 4, "alex.example") == "cancelled" and s.planned() == ()
    clock.now = START
    await s.tick()
    assert joins.calls == []


async def test_only_the_person_who_planned_an_event_may_replace_it(kit):
    make, _, _, _ = kit
    s = make()
    s.plan(planned())
    assert s.plan(planned(sequence=5, requested_by="sam.sample", code="xyz-abcd-efg")) == "other-organizer"
    assert s.planned()[0].code == "abc-defg-hij"


async def test_the_plan_is_bounded(kit, tmp_path):
    clock, joins = Clock(), Joins()
    s = MeetScheduler(path=tmp_path / "x.json", join=joins, clock=clock, max_planned=2)
    assert [s.plan(planned(f"uid-{i}")) for i in range(3)] == ["scheduled", "scheduled", "full"]
    assert s.plan(planned("uid-0", sequence=1)) == "updated"


# ---------------------------------------------------------------- at most once

async def test_the_same_meeting_is_not_joined_twice_for_one_agent_even_under_two_uids(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned("uid-1"))
    s.plan(planned("uid-2"))  # the same Meet, forwarded or duplicated
    s.plan(planned("uid-3", agent="quill"))  # another agent may join the same Meet
    clock.now = START
    await s.tick()
    assert sorted(c[1] for c in joins.calls) == ["north-star", "quill"]


async def test_an_update_that_arrives_after_the_join_does_not_join_again(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned())
    clock.now = START - 30
    await s.tick()
    assert s.plan(planned(sequence=1)) == "scheduled"  # same time, new description
    await s.tick()
    assert len(joins.calls) == 1 and s.planned() == ()
    s.plan(planned(sequence=2, start=START + 2 * HOUR))  # moved to later: a different occurrence
    clock.now = START + 2 * HOUR
    await s.tick()
    assert len(joins.calls) == 2


async def test_a_refused_or_failed_join_is_not_retried(kit):
    make, clock, joins, _ = kit

    class MeetError(Exception):
        pass

    for failure in (MeetError("North Star is already in a meeting. Ask it to leave first."), RuntimeError("secret detail")):
        joins.fail = failure
        s = make()
        s.plan(planned(uid=f"uid-{type(failure).__name__}", start=clock.now + 30))
        await s.tick()
        calls = len(joins.calls)
        clock.now += 5
        assert await s.tick() is None and len(joins.calls) == calls and s.planned() == ()
        clock.now += 2 * HOUR


async def test_log_lines_name_no_meeting_code_and_no_exception_text(kit, caplog):
    make, clock, joins, _ = kit
    caplog.set_level("INFO")
    joins.fail = RuntimeError("secret detail abc-defg-hij")
    s = make()
    s.plan(planned())
    clock.now = START
    await s.tick()
    assert "not joined (RuntimeError)" in caplog.text
    assert "abc-defg-hij" not in caplog.text and "secret detail" not in caplog.text


# ---------------------------------------------------------------- restarts

async def test_the_plan_survives_a_restart_and_the_file_is_private(kit):
    make, clock, joins, path = kit
    make().plan(planned())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == [FILE_NAME]  # no temporary file left behind
    s = make()
    assert [p.uid for p in s.planned()] == ["uid-1"]
    clock.now = START
    await s.tick()
    assert len(joins.calls) == 1


async def test_a_restart_right_after_a_join_does_not_join_again(kit):
    make, clock, joins, path = kit
    s = make()
    s.plan(planned())
    clock.now = START
    await s.tick()
    again = make()
    again.plan(planned(sequence=1))  # the invitation is delivered again
    await again.tick()
    assert len(joins.calls) == 1


async def test_the_mark_is_on_disk_before_the_join_is_attempted(kit):
    make, clock, joins, path = kit
    seen = {}

    async def join(code, agent, username):
        seen.update(json.loads(path.read_text()))

    s = MeetScheduler(path=path, join=join, clock=clock)
    s.plan(planned())
    clock.now = START
    await s.tick()
    assert seen["planned"] == [] and list(seen["done"]) == [f"abc-defg-hij|north-star|{int(START)}"]


async def test_marks_are_forgotten_a_day_after_the_meeting(kit):
    make, clock, joins, path = kit
    s = make()
    s.plan(planned())
    clock.now = START
    await s.tick()
    clock.now = START + HOUR + DAY + 1
    s.plan(planned("later", start=clock.now + HOUR))
    assert json.loads(path.read_text())["done"] == {}


async def test_an_unreadable_store_is_set_aside_not_deleted(kit):
    make, clock, joins, path = kit
    path.parent.mkdir(parents=True)
    path.write_text('{"planned": [{"uid": "x"}]}')
    s = make()
    assert s.planned() == ()
    assert [p.name for p in path.parent.iterdir()] == [f"{FILE_NAME}.unreadable-{int(T0)}"]
    assert s.plan(planned()) == "scheduled"


# ---------------------------------------------------------------- repeating events

async def test_a_weekly_event_is_joined_each_week_one_occurrence_at_a_time(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned(recurrence=weekly()))
    clock.now = START - 60
    assert await s.tick() == pytest.approx(WEEK)
    assert [p.start for p in s.planned()] == [START + WEEK]
    clock.now = START + WEEK - 60
    await make().tick()  # after a restart
    assert len(joins.calls) == 2


async def test_a_series_invited_mid_way_starts_at_its_next_occurrence(kit):
    make, clock, joins, _ = kit
    clock.now = START + 3 * WEEK + 2 * HOUR  # three weeks in, today's occurrence is over
    s = make()
    assert s.plan(planned(recurrence=weekly())) == "scheduled"
    assert s.planned()[0].start == START + 4 * WEEK
    finished = Recurrence(tz="UTC", first=weekly().first, freq="WEEKLY", count=2)
    assert s.plan(planned("uid-2", recurrence=finished)) == "ended"


async def test_occurrences_missed_while_down_are_skipped_not_joined_late(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned(recurrence=weekly()))
    clock.now = START + 2 * WEEK + 2 * HOUR
    await s.tick()
    assert joins.calls == [] and s.planned()[0].start == START + 3 * WEEK


async def test_cancelling_one_occurrence_skips_it_and_keeps_the_series(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned(recurrence=weekly()))
    assert s.cancel("uid-1", 1, "alex.example", occurrence=START) == "cancelled"
    assert s.planned()[0].start == START + WEEK
    assert s.cancel("uid-1", 1, "alex.example", occurrence=START + 2 * WEEK) == "cancelled"
    clock.now = START + WEEK
    await s.tick()
    assert s.planned()[0].start == START + 3 * WEEK and len(joins.calls) == 1
    # a later update of the whole series does not bring the cancelled occurrences back
    s.plan(planned(sequence=2, recurrence=weekly()))
    clock.now = START + 2 * WEEK
    await s.tick()
    assert len(joins.calls) == 1 and s.planned()[0].start == START + 3 * WEEK


async def test_moving_one_occurrence_replaces_just_that_one(kit):
    make, clock, joins, _ = kit
    s = make()
    s.plan(planned(recurrence=weekly()))
    moved = planned(start=START + WEEK + 2 * HOUR, occurrence=START + WEEK, sequence=1)
    assert s.plan(moved) == "scheduled"
    assert sorted(p.start for p in s.planned()) == [START, START + WEEK + 2 * HOUR]
    clock.now = START
    await s.tick()
    assert sorted(p.start for p in s.planned()) == [START + WEEK + 2 * HOUR, START + 2 * WEEK]
    assert s.cancel("uid-1", 2, "alex.example", occurrence=START + WEEK) == "cancelled"
    assert [p.start for p in s.planned()] == [START + 2 * WEEK]
    assert s.cancel("uid-1", 3, "alex.example") == "cancelled" and s.planned() == ()


async def test_a_single_event_cancelled_by_its_occurrence_is_removed(kit):
    make, _, _, _ = kit
    s = make()
    s.plan(planned())
    assert s.cancel("uid-1", 0, "alex.example", occurrence=START + DAY) == "unknown"
    assert s.cancel("uid-1", 0, "alex.example", occurrence=START) == "cancelled" and s.planned() == ()


# ---------------------------------------------------------------- the loop

async def test_run_sleeps_until_the_next_join_but_never_longer_than_the_idle_time(kit):
    make, clock, joins, path = kit
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        clock.now += seconds
        if joins.calls:
            s.stop()

    s = MeetScheduler(path=path, join=joins, clock=clock, sleep=sleep, idle=1000.0)
    s.plan(planned())
    await s.run()
    assert slept == [1000.0, 1000.0, 1000.0, pytest.approx(540.0), 1000.0]
    assert len(joins.calls) == 1


async def test_a_new_plan_wakes_the_sleeping_loop(kit):
    import asyncio

    make, clock, joins, path = kit
    s = make()
    task = asyncio.create_task(s.run())
    await asyncio.sleep(0.01)
    clock.now = START
    s.plan(planned())  # due now: the loop must not sit out its 30 seconds
    await asyncio.sleep(0.05)
    s.stop()
    await asyncio.wait_for(task, 1)
    assert len(joins.calls) == 1
