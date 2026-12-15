"""Call me back when a long task finishes: results kept past the hang-up and brought back.

No network: the door, the bridge, ElevenLabs, Twilio and the routine's webhook are the fakes
of test_eleven. Calls the switchboard places get the SIDs CAback1, CAback2, ...
"""
import asyncio
import json
import logging
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from switchboard_sdk.voice.eleven import (
    CALLBACK_TOOL_PATH, CHECK_PATH, CONNECT_PATH, RESULT_MISSED_PATH, RESULT_REQUEST_PATH, RESULT_STATUS_PATH,
    RESUME_PATH, TASK_PATH,
)
from switchboard_sdk.voice.results import QuietHours, ResultOptions
from switchboard_sdk.secrets import ElevenLabsCredentials
from switchboard_sdk.auth.tiers import Tier
from switchboard_sdk.auth.totp import totp_code
from test_eleven import (
    ALEX, ALEX_PIN, API_KEY, AUTH, EL_TWIML, FAKE_SECRET, LINE, NONAME, OPERATOR, PUBLIC_URL, ROUTINE_HOST, SAM,
    SAM_PIN, SID, T0, TOOL_SECRET, VOICE, Door, _dialler, hangs_up, ok_json, redirect_of, spoken,
)

STATUS = "/twilio/status"
REQUEST_TEXT = "please rotate the frobnicator quietly"
RESULT_TEXT = "The frobnicator has been rotated seventeen times."
ROUTINE_URL = f"https://{ROUTINE_HOST}/v1/hooks/fake-routine-path"
ROUTINE_SECRET = "fake-routine-webhook-secret"
ROUTINES = [RESULT_REQUEST_PATH, RESULT_STATUS_PATH, RESULT_MISSED_PATH]
NIGHT = datetime(2026, 12, 14, 23, 30, tzinfo=ZoneInfo("America/Guatemala")).timestamp()
NOON = datetime(2026, 12, 14, 12, 0, tzinfo=ZoneInfo("America/Guatemala")).timestamp()


def make(place=_dialler, routine=False, **results) -> Door:
    """A door whose built-in driver retries after hundredths of a second instead of minutes."""
    # The fake clock's instants were written for a UTC-6 zone; the SDK's default zone is UTC.
    results = {"first_delay": 0.0, "retry_delays": (0.03, 0.03), "poll": 0.005,
               "quiet": QuietHours.parse("22:00-07:00", "America/Guatemala"), **results}
    door = Door(place_call=place, results=ResultOptions(**results))
    if routine:
        door.secrets.eleven = ElevenLabsCredentials(
            api_key=API_KEY, tool_secret=TOOL_SECRET, routine_webhook_url=ROUTINE_URL,
            routine_webhook_secret=ROUTINE_SECRET,
        )
    return door


def desk(door):
    return door.app.state.results


def only_result(door):
    (pending,) = list(desk(door).store._items.values())
    return pending


def variables(door, index=-1) -> dict:
    return json.loads(door.outside.registers[index].content)["conversation_initiation_client_data"]["dynamic_variables"]


async def reach_agent(door, sid=SID, number=SAM, target="north"):
    """From the operator to an agent's voice, as a connect and Twilio's resume do it."""
    assert ok_json(await door.tool(CONNECT_PATH, {"target": target}, sid=sid))["status"] == "connecting"
    return await door.post(RESUME_PATH, sid, From=number, To=LINE)


async def start(door, sid=SID, number=SAM, pin=SAM_PIN, mark=False):
    """Ring in, reach north-star, start a job and, if asked, ask to be called back."""
    await door.call_in(number, pin, sid=sid)
    await reach_agent(door, sid, number)
    assert ok_json(await door.tool(TASK_PATH, {"request": REQUEST_TEXT}, sid=sid))["status"] == "started"
    if mark:
        assert ok_json(await door.tool(CALLBACK_TOOL_PATH, sid=sid)) == {"status": "will_call_back"}


async def start_as_admin(door, sid=SID, mark=True):
    await door.post(VOICE, sid, From=ALEX, To=LINE)
    await door.post(AUTH, sid, From=ALEX, To=LINE, Digits=totp_code(FAKE_SECRET, door.now))
    assert door.state(sid).tier == Tier.ADMIN
    await reach_agent(door, sid, ALEX)
    await door.tool(TASK_PATH, {"request": REQUEST_TEXT}, sid=sid)
    if mark:
        assert ok_json(await door.tool(CALLBACK_TOOL_PATH, sid=sid)) == {"status": "will_call_back"}


async def hang_up(door, sid=SID, number=SAM, status="completed", outbound=False):
    params = {"From": LINE, "To": number, "Direction": "outbound-api"} if outbound else {"From": number, "To": LINE}
    response = await door.post(STATUS, sid, CallStatus=status, **params)
    assert response.status_code == 204


async def left_running(door, mark=True, finish=True, **more):
    """A job started, the call hung up, and then the job finished."""
    await start(door, mark=mark, **more)
    await hang_up(door, more.get("sid", SID), more.get("number", SAM))
    if finish:
        door.bridge.finish(RESULT_TEXT)
        await door.settle()


async def answer(door, sid="CAback1", number=SAM):
    return await door.post(VOICE, sid, From=LINE, To=number, Direction="outbound-api")


async def give(door, digits=None, sid="CAback1", number=SAM, **more):
    if digits is not None:
        more["Digits"] = digits
    return await door.post(AUTH, sid, From=LINE, To=number, Direction="outbound-api", **more)


async def until(condition, seconds=1.0):
    for _ in range(int(seconds / 0.005)):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("never happened")


async def routine_post(door, path, body=None, secret=TOOL_SECRET):
    headers = {} if secret is None else {"X-Switchboard-Secret": secret}
    return await door.client.post(path, json={} if body is None else body, headers=headers)


# --- 1. results outlive the call --------------------------------------------------------


async def test_a_result_survives_the_hang_up():
    door = make()
    await left_running(door, mark=False)

    pending = only_result(door)
    assert (pending.agent, pending.tier, pending.job_id, pending.number) == ("north-star", Tier.KNOWN, "job-1", SAM)
    assert pending.lock_key == "user:sam.sample" and pending.created == T0
    assert not pending.ring and not pending.delivered
    assert door.state() is None  # the call itself is forgotten as before
    assert door.bridge.job(pending.job_id).text == RESULT_TEXT


async def test_the_task_id_and_caller_ref_are_opaque_and_random():
    door = make()
    await left_running(door, mark=False)
    first = only_result(door)
    desk(door).store._items.clear()
    await left_running(door, mark=False, sid="CAsecond")
    second = only_result(door)

    assert first.task_id != second.task_id and first.caller_ref != second.caller_ref
    for name in (first.task_id, first.caller_ref):
        assert len(name) >= 20 and name != first.job_id
        assert "sam" not in name.casefold() and SAM.lstrip("+") not in name and SID not in name


async def test_a_result_read_out_on_the_call_is_not_kept():
    door = make()
    await start(door, mark=True)
    door.bridge.finish(RESULT_TEXT)
    assert ok_json(await door.tool(CHECK_PATH))["result"] == RESULT_TEXT
    await hang_up(door)
    await door.settle()

    assert len(desk(door).store) == 0 and door.dialled == []


async def test_a_result_that_finished_but_was_never_read_out_is_kept():
    door = make()
    await start(door)
    assert ok_json(await door.tool(CHECK_PATH, {"wait_seconds": 0}))["status"] == "running"  # not delivery
    door.bridge.finish(RESULT_TEXT)
    await hang_up(door)

    assert only_result(door).job_id == "job-1" and not only_result(door).delivered


async def test_a_call_that_started_nothing_leaves_nothing():
    door = make()
    await door.call_in(SAM, SAM_PIN)
    await hang_up(door)
    assert len(desk(door).store) == 0


# --- 2. offer, not surprise -------------------------------------------------------------


async def test_nobody_is_rung_without_the_mark():
    door = make()
    await left_running(door, mark=False)
    await door.settle(0.1)
    assert door.dialled == [] and desk(door).result_calls == {} and door.outside.routines == []


async def test_the_mark_is_refused_while_with_the_operator():
    door = make()
    await door.call_in(SAM, SAM_PIN)
    body = ok_json(await door.tool(CALLBACK_TOOL_PATH))
    assert body["status"] == "refused" and body["reason"]


async def test_the_mark_is_refused_without_a_job_on_this_call():
    door = make()
    await door.call_in(SAM, SAM_PIN)
    await reach_agent(door)
    body = ok_json(await door.tool(CALLBACK_TOOL_PATH))
    assert body["status"] == "refused" and "no task" in body["reason"]


async def test_the_mark_is_refused_once_the_job_is_over():
    door = make()
    await start(door)
    door.bridge.finish(RESULT_TEXT)
    body = ok_json(await door.tool(CALLBACK_TOOL_PATH))
    assert body["status"] == "refused" and "finished" in body["reason"]
    await hang_up(door)
    await door.settle()
    assert door.dialled == []  # kept for the next call-in, but nobody asked to be rung


async def test_the_mark_is_refused_on_a_line_that_cannot_dial():
    door = make(place=None)
    await start(door)
    body = ok_json(await door.tool(CALLBACK_TOOL_PATH))
    assert body["status"] == "refused" and "next call" in body["reason"]


async def test_the_mark_reads_nothing_from_its_body():
    door = make()
    await start(door)
    body = {"number": ALEX, "agent": "vault", "tier": "admin", "task_id": "x"}
    assert ok_json(await door.tool(CALLBACK_TOOL_PATH, body)) == {"status": "will_call_back"}
    await hang_up(door)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()
    assert door.dialled == [SAM] and only_result(door).tier == Tier.KNOWN


# --- 3. the ring ------------------------------------------------------------------------


async def test_a_marked_job_that_finishes_after_the_hang_up_rings_the_caller_once():
    door = make(retry_delays=())
    await left_running(door, finish=False)
    await door.settle()
    assert door.dialled == []  # not before there is something to bring

    door.bridge.finish(RESULT_TEXT)
    await door.settle(0.1)

    assert door.dialled == [SAM]
    pending = only_result(door)
    (sid,) = desk(door).result_calls
    placed = desk(door).result_calls[sid]
    assert sid == "CAback1" and (placed.task_id, placed.number) == (pending.task_id, SAM)
    assert placed.pin_until == T0 + 600 and pending.attempts == 1


async def test_a_marked_job_that_finished_unread_before_the_hang_up_rings_too():
    door = make(retry_delays=())
    await start(door, mark=True)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()
    assert door.dialled == []  # the caller is still on the line
    await hang_up(door)
    await door.settle()
    assert door.dialled == [SAM]


async def test_nobody_is_rung_in_the_quiet_hours():
    door = make()
    door.now = NIGHT
    await left_running(door)
    await door.settle(0.1)

    assert door.dialled == [] and desk(door).result_calls == {}
    assert not only_result(door).delivered  # it waits for the next call-in


async def test_a_retry_that_falls_in_the_quiet_hours_is_not_placed():
    door = make(retry_delays=(0.05, 0.05))
    door.now = NOON
    await left_running(door)
    assert door.dialled == [SAM]
    door.now = NIGHT
    await hang_up(door, "CAback1", status="no-answer", outbound=True)
    await door.settle(0.2)
    assert door.dialled == [SAM]


async def test_quiet_hours_can_be_configured_away():

    door = make(quiet=QuietHours.parse("off", "America/Guatemala"))
    door.now = NIGHT
    await left_running(door)
    assert door.dialled == [SAM]


async def test_unanswered_calls_are_retried_at_most_three_times_in_all():
    door = make(retry_delays=(0.02, 0.02, 0.02, 0.02, 0.02))
    await left_running(door)
    for attempt in (1, 2, 3):
        await until(lambda: len(door.dialled) == attempt)
        await hang_up(door, f"CAback{attempt}", status="no-answer", outbound=True)
    await door.settle(0.2)

    assert door.dialled == [SAM, SAM, SAM] and only_result(door).attempts == 3
    assert desk(door).outcome(only_result(door).task_id) == "no_answer"
    assert not only_result(door).delivered


async def test_the_built_in_driver_waits_between_attempts_and_stops_after_its_delays():
    door = make(retry_delays=(0.25,))
    await left_running(door)
    await hang_up(door, "CAback1", status="busy", outbound=True)
    assert desk(door).outcome(only_result(door).task_id) == "busy"
    await door.settle(0.03)
    assert door.dialled == [SAM]  # not yet
    await until(lambda: len(door.dialled) == 2)
    await hang_up(door, "CAback2", status="no-answer", outbound=True)
    await door.settle(0.2)
    assert door.dialled == [SAM, SAM]  # one delay configured: two attempts


async def test_no_second_call_while_the_first_is_still_ringing():
    door = make(retry_delays=(0.01, 0.01))
    await left_running(door)
    await door.settle(0.15)
    assert door.dialled == [SAM]


async def test_a_call_that_could_not_be_placed_counts_as_an_attempt(caplog):
    def broken(door):
        async def place_call(number):
            door.dialled.append(number)
            raise httpx.ConnectError("no route to api.twilio.example")
        return place_call

    door = make(place=broken)
    with caplog.at_level(logging.INFO):
        await left_running(door)
        await door.settle(0.2)
    assert door.dialled == [SAM, SAM, SAM] and desk(door).result_calls == {}
    assert "api.twilio.example" not in caplog.text


# --- 4. who answers the result call -----------------------------------------------------


async def test_the_result_call_asks_for_the_pin_and_hangs_up_on_silence():
    door = make()
    await left_running(door)

    response = await answer(door)

    root = ET.fromstring(response.text)
    gather = root.find("Gather")
    assert spoken(response) == (
        "This is the switchboard with a result from north star. Enter or say your PIN, then press pound."
    )
    assert gather.get("action") == PUBLIC_URL + AUTH and "dtmf" in gather.get("input")
    assert [child.tag for child in root] == ["Gather", "Hangup"]  # voicemail or nobody: no session follows
    assert len(door.outside.registers) == 2  # the first call's two hand-offs: nothing handed off yet


async def test_the_pin_on_the_result_call_reaches_the_agent_with_the_result_attached():
    door = make()
    await left_running(door)
    await answer(door)

    response = await give(door, SAM_PIN)

    assert response.text == EL_TWIML
    body = json.loads(door.outside.registers[-1].content)
    assert body["agent_id"] == "agent_fake_north" and body["from_number"] == SAM and body["to_number"] == LINE
    state = door.state("CAback1")
    assert variables(door) == {
        "caller_name": "Sam Sample", "caller_tier": "known", "agent_name": "north-star", "pending_result": "yes",
        "secret__call_token": state.eleven_token,
    }
    assert state.agent == "north-star" and state.tier == Tier.KNOWN and state.authenticated
    assert ok_json(await door.tool(CHECK_PATH, sid="CAback1")) == {"status": "done", "result": RESULT_TEXT}


async def test_the_result_counts_as_delivered_only_once_a_check_has_returned_it():
    door = make(retry_delays=(0.03, 0.03))
    await left_running(door)
    await answer(door)
    await give(door, SAM_PIN)
    pending = only_result(door)
    assert not pending.delivered and desk(door).outcome(pending.task_id) == "dialing"

    await door.tool(CHECK_PATH, sid="CAback1")

    assert pending.delivered and desk(door).outcome(pending.task_id) == "delivered"
    await hang_up(door, "CAback1", outbound=True)
    await door.settle(0.15)
    assert door.dialled == [SAM]  # delivered: no further attempt


async def test_a_result_call_that_ends_before_the_check_is_tried_again():
    door = make(retry_delays=(0.03, 0.03))
    await left_running(door)
    await answer(door)
    await give(door, SAM_PIN)  # right PIN, handed to the agent, then the line drops
    await hang_up(door, "CAback1", outbound=True)

    await until(lambda: len(door.dialled) == 2)
    pending = only_result(door)
    assert not pending.delivered and pending.attempts == 2
    await answer(door, "CAback2")
    assert (await give(door, SAM_PIN, sid="CAback2")).text == EL_TWIML
    assert ok_json(await door.tool(CHECK_PATH, sid="CAback2"))["result"] == RESULT_TEXT
    assert pending.delivered


async def test_no_second_call_while_the_caller_is_still_on_the_first():
    door = make(retry_delays=(0.02, 0.02))
    await left_running(door)
    await answer(door)
    await give(door, SAM_PIN)
    door.now += 700  # long past the PIN window, the caller still talking and not yet told
    await door.settle(0.15)
    assert door.dialled == [SAM]


async def test_a_failed_job_is_brought_back_as_failed():
    door = make()
    await start(door, mark=True)
    await hang_up(door)
    door.bridge.finish("", status="failed", error="ConnectError: no route to agent.test")
    await door.settle()
    assert door.dialled == [SAM]
    await answer(door)
    await give(door, SAM_PIN)
    assert ok_json(await door.tool(CHECK_PATH, sid="CAback1"))["status"] == "failed"
    assert only_result(door).delivered


async def test_the_authenticator_code_is_accepted_on_the_result_call():
    door = make()
    await start_as_admin(door)
    await hang_up(door, number=ALEX)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()
    door.now += 90  # a code is good once: a later one than the code that opened the first call
    await answer(door, number=ALEX)

    response = await give(door, totp_code(FAKE_SECRET, door.now), number=ALEX)

    assert response.text == EL_TWIML and door.state("CAback1").tier == Tier.ADMIN
    assert variables(door)["pending_result"] == "yes"


async def test_a_pin_on_the_result_call_grants_the_tier_the_job_ran_at():
    door = make()
    await start_as_admin(door)
    await hang_up(door, number=ALEX)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()
    assert only_result(door).tier == Tier.ADMIN and door.dialled == [ALEX]
    await answer(door, number=ALEX)

    response = await give(door, ALEX_PIN, number=ALEX)

    assert response.text == EL_TWIML and door.state("CAback1").tier == Tier.ADMIN
    assert variables(door)["caller_tier"] == "admin" and variables(door)["pending_result"] == "yes"
    assert door.dialled == [ALEX]  # the result call is the proof of the phone: no second call-back
    assert ok_json(await door.tool(CHECK_PATH, sid="CAback1"))["result"] == RESULT_TEXT


async def _known_job_of_an_admin(door):
    """Alex on a call the switchboard placed, PIN only: a known-tier session, and a job run at it."""
    await door.post(VOICE, "CAout", From=LINE, To=ALEX, Direction="outbound-api")
    await door.post(AUTH, "CAout", From=LINE, To=ALEX, Direction="outbound-api", Digits=ALEX_PIN)
    assert door.state("CAout").tier == Tier.KNOWN
    await reach_agent(door, "CAout", ALEX)
    await door.tool(TASK_PATH, {"request": REQUEST_TEXT}, sid="CAout")
    await door.tool(CALLBACK_TOOL_PATH, sid="CAout")
    await hang_up(door, "CAout", ALEX, outbound=True)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()
    assert only_result(door).tier == Tier.KNOWN and door.dialled == [ALEX]


@pytest.mark.parametrize("proof", ["pin", "code"])
async def test_the_result_call_never_grants_more_than_the_job_ran_at(proof):
    door = make()
    await _known_job_of_an_admin(door)
    await answer(door, number=ALEX)

    digits = ALEX_PIN if proof == "pin" else totp_code(FAKE_SECRET, door.now)
    response = await give(door, digits, number=ALEX)

    assert response.text == EL_TWIML
    assert door.state("CAback1").tier == Tier.KNOWN and variables(door)["caller_tier"] == "known"
    assert ok_json(await door.tool(CONNECT_PATH, {"target": "vault"}, sid="CAback1"))["status"] == "refused"


async def test_another_outbound_call_does_not_get_the_result_calls_grant():
    door = make()
    await start_as_admin(door)
    await hang_up(door, number=ALEX)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()
    assert "CAback1" in desk(door).result_calls

    # an outbound call to the same person that the switchboard did not place for this result
    other = await answer(door, "CAother", ALEX)
    assert "result" not in spoken(other)
    await give(door, ALEX_PIN, sid="CAother", number=ALEX)

    state = door.state("CAother")
    assert state.tier == Tier.KNOWN and state.agent is None  # the ordinary rule: a PIN alone is not admin
    assert variables(door)["pending_result"] == "no" and variables(door)["caller_tier"] == "known"
    # and the admin-tier result is not handed to that known-tier call when it reaches the agent
    await reach_agent(door, "CAother", ALEX)
    assert variables(door)["pending_result"] == "no"
    assert ok_json(await door.tool(CHECK_PATH, sid="CAother")) == {"status": "none"}
    assert not only_result(door).delivered


async def test_the_result_call_is_bound_to_the_number_it_was_placed_to():
    door = make()
    await start_as_admin(door)
    await hang_up(door, number=ALEX)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()

    # the placed SID, but the call claims to be with someone else
    assert hangs_up(await answer(door, "CAback1", SAM)) and spoken(await answer(door, "CAback1", SAM)) == ""
    response = await give(door, SAM_PIN, number=SAM)
    assert hangs_up(response) and not door.state("CAback1").authenticated
    # or with a number nobody in the directory holds: no session of any kind
    stranger = "+15550109999"
    assert hangs_up(await answer(door, "CAback1", stranger))
    assert hangs_up(await give(door, ALEX_PIN, number=stranger)) and door.state("CAback1").person is None
    assert len(door.outside.registers) == 2  # the two hand-offs of the first call, none since


async def test_an_inbound_call_reusing_the_sid_gets_nothing():
    door = make()
    await start_as_admin(door)
    await hang_up(door, number=ALEX)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()

    assert hangs_up(await door.post(VOICE, "CAback1", From=ALEX, To=LINE))
    response = await door.post(AUTH, "CAback1", From=ALEX, To=LINE, Digits=ALEX_PIN)
    assert hangs_up(response) and door.state("CAback1").tier < Tier.KNOWN


async def test_the_result_call_takes_a_pin_only_for_ten_minutes():
    door = make(retry_delays=())
    await start_as_admin(door)
    await hang_up(door, number=ALEX)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()
    await answer(door, number=ALEX)
    door.now += 601

    response = await give(door, ALEX_PIN, number=ALEX)

    assert hangs_up(response) and not door.state("CAback1").authenticated
    assert hangs_up(await answer(door, number=ALEX))


async def test_a_result_call_takes_one_pin_and_is_spent_when_it_ends():
    door = make(retry_delays=())
    await left_running(door)
    await answer(door)
    await give(door, SAM_PIN)
    await hang_up(door, "CAback1", outbound=True)

    assert hangs_up(await answer(door))  # the same SID again
    assert hangs_up(await give(door, SAM_PIN)) and not door.state("CAback1").authenticated


async def test_an_older_attempts_call_is_worth_nothing_once_a_newer_one_is_placed():
    door = make(retry_delays=(0.02,))
    await start_as_admin(door)
    await hang_up(door, number=ALEX)
    door.bridge.finish(RESULT_TEXT)
    await door.settle()
    desk(door).result_calls["CAback1"].pin_until = door.now  # unanswered and lapsed
    await until(lambda: len(door.dialled) == 2)

    desk(door).result_calls["CAback1"].pin_until = door.now + 600
    assert hangs_up(await answer(door, "CAback1", ALEX))
    assert "result" in spoken(await answer(door, "CAback2", ALEX))


async def test_wrong_pins_on_the_result_call_count_against_the_normal_lockout():
    door = make(retry_delays=(0.02, 0.02))
    await left_running(door)
    await answer(door)

    first = await give(door, "0000")
    assert spoken(first) == "That was not accepted. Enter or say your PIN, then press pound."
    assert [child.tag for child in ET.fromstring(first.text)] == ["Gather", "Hangup"]
    await give(door, "1111")
    third = await give(door, "2222")
    assert hangs_up(third) and spoken(third) == ""  # three on one call: over
    assert hangs_up(await give(door, SAM_PIN)) and not door.state("CAback1").authenticated

    await hang_up(door, "CAback1", outbound=True)
    assert desk(door).outcome(only_result(door).task_id) == "auth_failed"
    await until(lambda: len(door.dialled) == 2)
    await answer(door, "CAback2")
    await give(door, "3333", sid="CAback2")
    fifth = await give(door, "4444", sid="CAback2")
    assert hangs_up(fifth)  # five in the hour: the person is locked, whatever call it is
    assert hangs_up(await give(door, SAM_PIN, sid="CAback2")) and not door.state("CAback2").authenticated
    await hang_up(door, "CAback2", outbound=True)

    # the lock is the ordinary one: a call-in is not even asked for a PIN
    ringing_in = await door.post(VOICE, "CAin", From=SAM, To=LINE)
    assert redirect_of(ringing_in) == OPERATOR and ET.fromstring(ringing_in.text).find("Gather") is None
    # and the next result call is hung up on before any prompt
    await until(lambda: len(door.dialled) == 3)
    assert hangs_up(await answer(door, "CAback3")) and spoken(await answer(door, "CAback3")) == ""


async def test_a_voicemail_greeting_is_not_a_wrong_pin():
    door = make(retry_delays=())
    await left_running(door)
    await answer(door)

    again = await give(door, SpeechResult="Hi you have reached Sam, leave a message after the tone")
    assert [child.tag for child in ET.fromstring(again.text)] == ["Gather", "Hangup"]
    over = await give(door, SpeechResult="please leave a message for 555 0100")
    assert hangs_up(over) and spoken(over) == ""

    # nothing was counted against the person, and the attempt ends as not answered
    assert door.lockout._number_failures == {} and door.lockout._call_failures == {}
    assert not door.state("CAback1").authenticated
    await hang_up(door, "CAback1", outbound=True)
    assert desk(door).outcome(only_result(door).task_id) == "no_answer"


async def test_a_spoken_pin_is_taken_on_the_result_call():
    door = make()
    await left_running(door)
    await answer(door)
    wrong = await give(door, SpeechResult="one two three four")
    assert "not accepted" in spoken(wrong) and len(door.lockout._number_failures["user:sam.sample"]) == 1
    assert (await give(door, SpeechResult="four oh four oh four.")).text == EL_TWIML


async def test_no_input_ends_the_attempt_as_not_answered():
    door = make(retry_delays=())
    await left_running(door)
    await answer(door)
    await hang_up(door, "CAback1", outbound=True)  # the Gather ran out and the call was hung up
    pending = only_result(door)
    assert desk(door).outcome(pending.task_id) == "no_answer" and not pending.delivered and pending.attempts == 1


async def test_a_result_already_picked_up_makes_the_result_call_hang_up():
    door = make(retry_delays=())
    await left_running(door)
    only_result(door).delivered = True
    assert hangs_up(await answer(door)) and spoken(await answer(door)) == ""


# --- 5. picking a result up on the next call-in -----------------------------------------


async def test_the_next_call_in_that_reaches_the_agent_gets_the_result():
    door = make()
    await left_running(door, mark=False)

    assert (await door.call_in(SAM, SAM_PIN, sid="CAnext")).text == EL_TWIML
    assert variables(door)["pending_result"] == "no" and variables(door)["agent_name"] == "operator"
    assert ok_json(await door.tool(CHECK_PATH, sid="CAnext")) == {"status": "none"}
    await reach_agent(door, "CAnext")

    assert variables(door)["pending_result"] == "yes" and variables(door)["agent_name"] == "north-star"
    assert not only_result(door).delivered
    assert ok_json(await door.tool(CHECK_PATH, sid="CAnext")) == {"status": "done", "result": RESULT_TEXT}
    assert only_result(door).delivered and door.dialled == []

    # once delivered it is not announced again
    await hang_up(door, "CAnext")
    await door.call_in(SAM, SAM_PIN, sid="CAthird")
    await reach_agent(door, "CAthird")
    assert variables(door)["pending_result"] == "no"
    assert ok_json(await door.tool(CHECK_PATH, sid="CAthird")) == {"status": "none"}


async def test_a_job_still_running_is_attached_and_minded_on_the_next_call_in():
    door = make()
    await left_running(door, mark=False, finish=False)
    await door.call_in(SAM, SAM_PIN, sid="CAnext")
    await reach_agent(door, "CAnext")

    assert variables(door)["pending_result"] == "yes"
    assert ok_json(await door.tool(CHECK_PATH, {"wait_seconds": 0}, sid="CAnext"))["status"] == "running"
    assert ok_json(await door.tool(TASK_PATH, {"request": "another"}, sid="CAnext"))["status"] == "busy"
    assert not only_result(door).delivered
    door.bridge.finish(RESULT_TEXT)
    assert ok_json(await door.tool(CHECK_PATH, sid="CAnext"))["result"] == RESULT_TEXT
    assert only_result(door).delivered


async def test_a_pick_up_that_ends_unread_leaves_the_result_waiting():
    door = make()
    await left_running(door, mark=False)
    await door.call_in(SAM, SAM_PIN, sid="CAnext")
    await reach_agent(door, "CAnext")
    await hang_up(door, "CAnext")

    assert len(desk(door).store) == 1 and not only_result(door).delivered
    await door.call_in(SAM, SAM_PIN, sid="CAthird")
    await reach_agent(door, "CAthird")
    assert variables(door)["pending_result"] == "yes"


async def test_asking_again_on_the_pick_up_call_arms_the_ring():
    door = make(retry_delays=())
    await left_running(door, mark=False, finish=False)
    await door.call_in(SAM, SAM_PIN, sid="CAnext")
    await reach_agent(door, "CAnext")
    assert ok_json(await door.tool(CALLBACK_TOOL_PATH, sid="CAnext")) == {"status": "will_call_back"}
    await hang_up(door, "CAnext")
    door.bridge.finish(RESULT_TEXT)
    await door.settle()
    assert door.dialled == [SAM] and len(desk(door).store) == 1


async def test_someone_elses_result_is_never_attached():
    door = make()
    await left_running(door, mark=False)
    await door.call_in(NONAME, SAM_PIN, sid="CAother")  # another person, as it happens with the same PIN
    await reach_agent(door, "CAother", NONAME)

    assert variables(door)["pending_result"] == "no"
    assert ok_json(await door.tool(CHECK_PATH, sid="CAother")) == {"status": "none"}
    assert not only_result(door).delivered


async def test_a_result_is_attached_only_at_the_agent_it_was_left_with():
    door = make()
    await start_as_admin(door, mark=False)
    await hang_up(door, number=ALEX)
    door.bridge.finish(RESULT_TEXT)

    door.now += 90
    await door.post(VOICE, "CAnext", From=ALEX, To=LINE)
    await door.post(AUTH, "CAnext", From=ALEX, To=LINE, Digits=totp_code(FAKE_SECRET, door.now))
    await reach_agent(door, "CAnext", ALEX, target="vault")
    assert variables(door)["agent_name"] == "vault" and variables(door)["pending_result"] == "no"
    assert ok_json(await door.tool(CHECK_PATH, sid="CAnext")) == {"status": "none"}
    await reach_agent(door, "CAnext", ALEX, target="north")
    assert variables(door)["pending_result"] == "yes"


async def test_a_job_the_call_started_itself_is_not_displaced_by_an_older_result():
    door = make()
    await left_running(door, mark=False)
    await start(door, sid="CAnext")  # reaching the agent attached the old one; a new job replaces it
    door.bridge.finish("The second answer.")
    assert ok_json(await door.tool(CHECK_PATH, sid="CAnext"))["result"] == "The second answer."


async def test_an_expired_result_is_gone():
    door = make()
    await left_running(door, mark=False)
    door.now += 86400
    await door.call_in(SAM, SAM_PIN, sid="CAnext")
    await reach_agent(door, "CAnext")
    assert variables(door)["pending_result"] == "no" and len(desk(door).store) == 0


async def test_the_store_is_bounded():
    door = make(max_entries=2)
    for n in range(3):
        door.now += 1
        await left_running(door, mark=False, sid=f"CAcall{n}")
    assert len(desk(door).store) == 2
    assert sorted(p.job_id for p in desk(door).store._items.values()) == ["job-2", "job-3"]


async def test_nobody_is_rung_while_the_caller_has_the_result_on_another_call():
    door = make(retry_delays=(0.02, 0.02))
    await left_running(door, finish=False)
    await door.call_in(SAM, SAM_PIN, sid="CAnext")  # rings in again before the job is done
    await reach_agent(door, "CAnext")
    door.bridge.finish(RESULT_TEXT)
    await door.settle(0.15)
    assert door.dialled == []  # on the line with that agent: about to hear it

    await hang_up(door, "CAnext")  # but gone before the check
    await until(lambda: len(door.dialled) == 1)
    await hang_up(door, "CAback1", status="no-answer", outbound=True)
    await until(lambda: len(door.dialled) == 2)
    await hang_up(door, "CAback2", status="no-answer", outbound=True)
    await until(lambda: len(door.dialled) == 3)  # the wait cost no attempt


# --- 6. the ElevenLabs routine as the driver --------------------------------------------


async def test_routine_mode_fires_the_routine_once_and_does_not_dial_itself():
    door = make(routine=True)
    await left_running(door)
    await door.settle(0.15)

    (fired,) = door.outside.routines
    pending = only_result(door)
    assert str(fired.url) == ROUTINE_URL and fired.method == "POST"
    assert fired.headers["X-Webhook-Secret"] == ROUTINE_SECRET
    assert json.loads(fired.content) == {
        "task_id": pending.task_id, "agent": "north-star", "caller_ref": pending.caller_ref,
    }
    assert "xi-api-key" not in fired.headers and "X-Switchboard-Secret" not in fired.headers
    assert door.dialled == [] and pending.attempts == 0


async def test_the_routine_is_not_fired_without_the_mark_or_in_the_quiet_hours():
    door = make(routine=True)
    await left_running(door, mark=False)
    door.now = NIGHT
    await left_running(door, sid="CAnight")
    await door.settle(0.1)
    assert door.outside.routines == [] and door.dialled == []


@pytest.mark.parametrize("failure", [httpx.Response(500), httpx.Response(404), httpx.ConnectError("refused")])
async def test_a_routine_that_cannot_be_fired_falls_back_to_the_built_in_driver(failure):
    door = make(routine=True, retry_delays=(0.02,))
    door.outside.routine = failure
    await left_running(door)
    assert len(door.outside.routines) == 1 and door.dialled == [SAM]
    await hang_up(door, "CAback1", status="no-answer", outbound=True)
    await until(lambda: len(door.dialled) == 2)
    assert len(door.outside.routines) == 1


@pytest.mark.parametrize("missing", ["routine_webhook_url", "routine_webhook_secret"])
async def test_half_a_routine_setup_means_the_built_in_driver(missing):
    door = make(retry_delays=())
    creds = {"routine_webhook_url": ROUTINE_URL, "routine_webhook_secret": ROUTINE_SECRET, missing: None}
    door.secrets.eleven = ElevenLabsCredentials(api_key=API_KEY, tool_secret=TOOL_SECRET, **creds)
    await left_running(door)
    assert door.outside.routines == [] and door.dialled == [SAM]


async def test_request_places_one_attempt_and_is_idempotent():
    door = make(routine=True)
    await left_running(door)
    pending = only_result(door)
    body = {"task_id": pending.task_id, "caller_ref": pending.caller_ref}

    first = await routine_post(door, RESULT_REQUEST_PATH, body)
    second = await routine_post(door, RESULT_REQUEST_PATH, body)
    both = await asyncio.gather(*(routine_post(door, RESULT_REQUEST_PATH, body) for _ in range(3)))

    assert [ok_json(r) for r in (first, second, *both)] == [{"status": "dialing"}] * 5
    assert door.dialled == [SAM] and pending.attempts == 1
    assert ok_json(await routine_post(door, RESULT_STATUS_PATH, {"task_id": pending.task_id})) == {"outcome": "dialing"}


async def test_the_routine_drives_the_attempts_and_reads_their_outcomes():
    door = make(routine=True)
    await left_running(door)
    pending = only_result(door)
    body = {"task_id": pending.task_id, "caller_ref": pending.caller_ref}

    async def status():
        return ok_json(await routine_post(door, RESULT_STATUS_PATH, {"task_id": pending.task_id}))["outcome"]

    async def request():
        return ok_json(await routine_post(door, RESULT_REQUEST_PATH, body))["status"]

    assert await status() == "unknown"  # nothing placed yet
    assert await request() == "dialing"
    await hang_up(door, "CAback1", status="no-answer", outbound=True)
    assert await status() == "no_answer" and await status() == "no_answer"
    assert await request() == "dialing"
    await hang_up(door, "CAback2", status="busy", outbound=True)
    assert await status() == "busy"
    assert await request() == "dialing"
    await answer(door, "CAback3")
    await give(door, "0000", sid="CAback3")
    await hang_up(door, "CAback3", outbound=True)
    assert await status() == "auth_failed"
    assert await request() == "exhausted" and await request() == "exhausted"
    assert door.dialled == [SAM, SAM, SAM]
    await door.settle(0.1)
    assert door.dialled == [SAM, SAM, SAM] and len(door.outside.routines) == 1  # the switchboard adds none


async def test_request_and_status_report_a_delivered_result():
    door = make(routine=True)
    await left_running(door)
    pending = only_result(door)
    body = {"task_id": pending.task_id, "caller_ref": pending.caller_ref}
    await routine_post(door, RESULT_REQUEST_PATH, body)
    await answer(door)
    await give(door, SAM_PIN)
    assert ok_json(await routine_post(door, RESULT_REQUEST_PATH, body)) == {"status": "dialing"}  # in flight
    await door.tool(CHECK_PATH, sid="CAback1")

    assert ok_json(await routine_post(door, RESULT_REQUEST_PATH, body)) == {"status": "delivered"}
    assert ok_json(await routine_post(door, RESULT_STATUS_PATH, {"task_id": pending.task_id})) == {
        "outcome": "delivered"
    }
    assert door.dialled == [SAM]


async def test_request_is_refused_in_the_quiet_hours_without_spending_an_attempt():
    door = make(routine=True)
    door.now = NOON
    await left_running(door)
    pending = only_result(door)
    body = {"task_id": pending.task_id, "caller_ref": pending.caller_ref}
    door.now = NIGHT

    assert ok_json(await routine_post(door, RESULT_REQUEST_PATH, body)) == {"status": "quiet_hours"}
    assert door.dialled == [] and pending.attempts == 0
    door.now = NOON + 20 * 3600  # eight the next morning
    assert ok_json(await routine_post(door, RESULT_REQUEST_PATH, body)) == {"status": "dialing"}


async def test_request_needs_the_tasks_own_caller_ref():
    door = make(routine=True)
    await left_running(door)
    pending = only_result(door)
    for body in (
        {"task_id": pending.task_id, "caller_ref": "guess"}, {"task_id": pending.task_id},
        {"task_id": pending.task_id, "caller_ref": SAM}, {"task_id": "no-such-task", "caller_ref": pending.caller_ref},
        {"task_id": 5, "caller_ref": pending.caller_ref}, {"task_id": pending.task_id, "caller_ref": ["x"]}, {},
    ):
        assert ok_json(await routine_post(door, RESULT_REQUEST_PATH, body)) == {"status": "unknown"}, body
    assert ok_json(await routine_post(door, RESULT_STATUS_PATH, {"task_id": "no-such-task"})) == {"outcome": "unknown"}
    assert ok_json(await routine_post(door, RESULT_STATUS_PATH, {})) == {"outcome": "unknown"}
    assert door.dialled == []


async def test_request_rings_nobody_who_did_not_ask_or_whom_the_switchboard_drives_itself():
    door = make(routine=True)
    await left_running(door, mark=False)
    unmarked = only_result(door)
    body = {"task_id": unmarked.task_id, "caller_ref": unmarked.caller_ref}
    assert ok_json(await routine_post(door, RESULT_REQUEST_PATH, body)) == {"status": "unknown"}

    built_in = make(retry_delays=())
    await left_running(built_in)
    pending = only_result(built_in)
    await hang_up(built_in, "CAback1", status="no-answer", outbound=True)
    body = {"task_id": pending.task_id, "caller_ref": pending.caller_ref}
    assert ok_json(await routine_post(built_in, RESULT_REQUEST_PATH, body)) == {"status": "unknown"}
    assert door.dialled == [] and built_in.dialled == [SAM]


async def test_missed_is_noted_and_leaves_the_result_for_the_next_call_in(caplog):
    door = make(routine=True)
    await left_running(door)
    pending = only_result(door)
    body = {"task_id": pending.task_id, "caller_ref": pending.caller_ref}

    with caplog.at_level(logging.INFO):
        for _ in range(2):
            assert ok_json(await routine_post(door, RESULT_MISSED_PATH, {"task_id": pending.task_id})) == {
                "status": "noted"
            }
    assert ok_json(await routine_post(door, RESULT_MISSED_PATH, {"task_id": "no-such-task"})) == {"status": "noted"}
    assert len([r for r in caplog.records if "outcome=missed" in r.getMessage()]) == 1

    assert ok_json(await routine_post(door, RESULT_REQUEST_PATH, body)) == {"status": "exhausted"}
    assert door.dialled == []
    await door.call_in(SAM, SAM_PIN, sid="CAnext")
    await reach_agent(door, "CAnext")
    assert variables(door)["pending_result"] == "yes"
    assert ok_json(await door.tool(CHECK_PATH, sid="CAnext"))["result"] == RESULT_TEXT


@pytest.mark.parametrize("path", ROUTINES)
async def test_the_routine_endpoints_need_the_shared_secret(path):
    door = make(routine=True)
    await left_running(door)
    pending = only_result(door)
    body = {"task_id": pending.task_id, "caller_ref": pending.caller_ref}
    for secret in (None, "", "wrong", TOOL_SECRET + "x", TOOL_SECRET[:-1], ROUTINE_SECRET, "sécret".encode()):
        response = await routine_post(door, path, body, secret=secret)
        assert response.status_code == 401, secret
    assert door.dialled == [] and not pending.missed


@pytest.mark.parametrize("path", ROUTINES)
async def test_the_routine_endpoints_need_no_call_token_and_put_up_with_any_body(path):
    door = make(routine=True)
    headers = {"X-Switchboard-Secret": TOOL_SECRET}
    for content in (b"", b"[]", b"not json", b'"text"', b"{" * 20_000):
        response = await door.client.post(path, content=content, headers=headers)
        assert response.status_code == 200, content[:10]


def test_turns_mode_has_no_result_routes():
    from test_eleven import (
        AUTH_TOKEN, STREAM_URL, CallRegistry, FakeBridge, FakeSecrets, Lockout, TotpVerifier, _directory, create_front_door,
    )

    app = create_front_door(
        auth_token=AUTH_TOKEN, public_url=PUBLIC_URL, stream_url=STREAM_URL, directory=_directory(),
        secrets=FakeSecrets(), verifier=TotpVerifier(), lockout=Lockout(), registry=CallRegistry(),
        mode="turns", bridge=FakeBridge(),
    )
    assert not any("callback/" in route.path for route in app.routes)


# --- 7. logs ----------------------------------------------------------------------------


async def test_the_log_names_task_agent_attempt_and_outcome_and_nothing_private(caplog):
    door = make(routine=True, retry_delays=(0.02,))
    door.outside.routine = httpx.Response(500)  # so the same run shows the routine line and the built-in driver
    with caplog.at_level(logging.DEBUG):
        await left_running(door)
        pending = only_result(door)
        await answer(door)
        await give(door, "0000")
        await hang_up(door, "CAback1", outbound=True)
        await until(lambda: len(door.dialled) == 2)
        await answer(door, "CAback2")
        await give(door, SAM_PIN, sid="CAback2")
        token = door.state("CAback2").eleven_token
        await door.tool(CHECK_PATH, sid="CAback2")
        await hang_up(door, "CAback2", outbound=True)
        await routine_post(door, RESULT_STATUS_PATH, {"task_id": pending.task_id})
        await routine_post(door, RESULT_MISSED_PATH, {"task_id": pending.task_id}, secret="wrong-secret-guess")

    # httpx's own request lines are left out: the service runs with that logger at WARNING
    everything = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("switchboard"))
    for private in (
        SAM, SAM.lstrip("+"), LINE, "Sam Sample", SAM_PIN, "0000", token, pending.caller_ref, REQUEST_TEXT,
        "frobnicator", RESULT_TEXT, TOOL_SECRET, ROUTINE_SECRET, ROUTINE_URL, "fake-routine-path", API_KEY,
        "wrong-secret-guess",
    ):
        assert private not in everything, private
    ours = [r.getMessage() for r in caplog.records if r.name in ("switchboard_sdk.voice.results", "switchboard_sdk.voice.eleven")]
    assert not any("sam.sample" in line for line in ours)

    def lines(*markers):
        return [m for m in ours if all(marker in m for marker in markers)]

    task = f"task={pending.task_id}"
    assert len(lines("result kept", task, "agent=north-star", "call_back=yes")) == 1
    assert len(lines("result ready", task, "outcome=done", "after=")) == 1
    assert len(lines("result routine", task, "agent=north-star", "outcome=refused")) == 1
    assert len(lines("result call-back", task, "attempt=1", "outcome=dialing")) == 1
    assert len(lines("result call-back", task, "attempt=1", "outcome=auth_failed", "duration=")) == 1
    assert len(lines("result call-back", task, "attempt=2", "outcome=dialing")) == 1
    assert len(lines("result delivered", task, "agent=north-star", "attempt=2", "outcome=delivered", "waited=")) == 1
