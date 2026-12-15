"""The meeting webhook and the voice agents' meeting tools, on the eleven-mode app. No network."""
import asyncio
import base64
import json

import pytest

from switchboard_sdk.voice.eleven import ToolGate
from switchboard_sdk.meetings.manager import MeetingManager, Persona
from switchboard_sdk.meetings.http import JOIN_PATH, LEAVE_PATH, WEBHOOK_PATH, add_meet_routes
from switchboard_sdk.meetings.bot import SIGNATURE_HEADER, sign
from switchboard_sdk.secrets import SecretError
from switchboard_sdk.auth.tiers import Tier
from test_eleven import ALEX, AUTH, CONNECT_PATH, FAKE_SECRET, LINE, SAM, SAM_PIN, T0, VOICE, Door, ok_json, totp_code
from test_meet import BOT, NOTICE, FakeBot, FakeLLM

WEBHOOK_SECRET = base64.b64encode(b"fake-webhook-secret-32-bytes-000").decode()


class MeetBridge:
    """The eleven tests' bridge plus meeting jobs that the test never needs to finish."""

    def __new__(cls):
        from test_eleven import FakeBridge

        bridge = FakeBridge()
        bridge.meeting_jobs = []
        bridge.start_meeting_job = lambda agent, text, meeting_id, tier, source: bridge.meeting_jobs.append(source)
        return bridge


class MeetDoor(Door):
    def __init__(self, tmp_path):
        super().__init__(bridge=MeetBridge())
        self.bot, self.llm = FakeBot(), FakeLLM("Sure.")
        self.webhook_secret: object = WEBHOOK_SECRET
        self.manager = MeetingManager(
            bot=self.bot, bridge=self.bridge, directory=self.app_directory(), llm=self.llm, data_dir=tmp_path / "meetings",
            personas=lambda name: Persona("North Star" if name == "north-star" else None, ""),
        )
        add_meet_routes(self.app, manager=self.manager, directory=self.app_directory(),
                        gate=ToolGate(self.secrets, self.registry), webhook_secret=self.read_secret)

    def app_directory(self):
        from test_eleven import _directory

        if not hasattr(self, "_dir"):
            self._dir = _directory()
        return self._dir

    async def read_secret(self):
        if isinstance(self.webhook_secret, Exception):
            raise self.webhook_secret
        return self.webhook_secret

    async def admin_with(self, target="north star"):
        """Alex rings in with an authenticator code and is connected to an agent."""
        await self.post(VOICE, From=ALEX, To=LINE)
        await self.post(AUTH, From=ALEX, To=LINE, Digits=totp_code(FAKE_SECRET, T0))
        if target is not None:
            assert ok_json(await self.tool(CONNECT_PATH, {"target": target}))["status"] == "connecting"

    async def hook(self, payload, signature="auto", raw=None):
        raw = json.dumps(payload).encode() if raw is None else raw
        headers = {"Content-Type": "application/json"}
        if signature == "auto":
            signature = sign(payload, WEBHOOK_SECRET)
        if signature is not None:
            headers[SIGNATURE_HEADER] = signature
        return await self.client.post(WEBHOOK_PATH, content=raw, headers=headers)


@pytest.fixture
def door(tmp_path):
    return MeetDoor(tmp_path)


def state_change(new="joined_recording", bot_id=BOT):
    # the shape of Attendee's documented bot.state_change delivery
    return {"idempotency_key": f"key-{new}", "bot_id": bot_id, "bot_metadata": {"agent": "north-star"},
            "trigger": "bot.state_change",
            "data": {"new_state": new, "old_state": "joining", "created_at": "2026-12-14T10:00:00.123456Z",
                     "event_type": "bot_joined_meeting", "event_sub_type": None}}


# --- the tools -------------------------------------------------------------------------------


async def test_join_sends_the_calls_current_agent_and_tells_the_caller_to_admit_it(door):
    await door.admin_with("north star")
    answer = ok_json(await door.tool(JOIN_PATH, {"meeting": "a b c dash d e f g dash h i j"}))
    assert answer == {"status": "joining", "meeting": "abc-defg-hij", "note": "Admit North Star when it knocks."}
    url, name, _ = door.bot.created[0]
    assert url == "https://meet.google.com/abc-defg-hij" and name == "North Star — AI notetaker"
    meeting = door.manager.meeting_for("north-star")
    assert meeting.requested_by == "alex.example" and meeting.tier == Tier.ADMIN


@pytest.mark.parametrize("path", [JOIN_PATH, LEAVE_PATH])
async def test_the_meeting_tools_use_the_same_header_auth_as_the_other_tools(door, path):
    await door.admin_with("north star")
    body = {"meeting": "abc-defg-hij"}
    assert (await door.tool(path, body, secret=None)).status_code == 401
    assert (await door.tool(path, body, secret="wrong")).status_code == 401
    assert (await door.tool(path, body, token=None)).status_code == 403
    assert (await door.tool(path, body, token="made-up-token")).status_code == 403
    door.registry.end("CAfake01")  # the call is over: its token is dead
    assert (await door.client.post(path, json=body, headers={"X-Switchboard-Secret": "fake-tool-secret-value",
                                                             "X-Call-Token": "anything"})).status_code == 403
    assert door.bot.created == []


async def test_the_tools_answer_503_when_the_tool_secret_cannot_be_read(door):
    await door.admin_with("north star")
    token = door.state().eleven_token
    door.secrets.eleven = SecretError("secret switchboard/elevenlabs: status 500")
    from fastapi import FastAPI
    import httpx

    app = FastAPI()  # with a gate that has never read the secret
    add_meet_routes(app, manager=door.manager, directory=door.app_directory(),
                    gate=ToolGate(door.secrets, door.registry), webhook_secret=door.read_secret)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    response = await client.post(JOIN_PATH, json={"meeting": "abc-defg-hij"},
                                 headers={"X-Switchboard-Secret": "fake-tool-secret-value", "X-Call-Token": token})
    assert response.status_code == 503 and door.bot.created == []


async def test_the_operator_cannot_be_sent_to_a_meeting(door):
    await door.admin_with(target=None)
    for path in (JOIN_PATH, LEAVE_PATH):
        answer = ok_json(await door.tool(path, {"meeting": "abc-defg-hij"}))
        assert answer["status"] == "refused" and "operator" in answer["reason"].lower()
    assert door.bot.created == []


async def test_a_known_tier_caller_is_refused_whatever_the_body_claims(door):
    await door.call_in(SAM, SAM_PIN)
    assert ok_json(await door.tool(CONNECT_PATH, {"target": "north star"}))["status"] == "connecting"
    answer = ok_json(await door.tool(JOIN_PATH, {"meeting": "abc-defg-hij", "tier": "admin", "agent": "vault",
                                                 "requested_by": "alex.example"}))
    assert answer == {"status": "refused", "reason": "Sending an agent to a meeting needs your authenticator code."}
    assert ok_json(await door.tool(LEAVE_PATH))["status"] == "refused"
    assert door.bot.created == []


@pytest.mark.parametrize("body", [{}, {"meeting": ""}, {"meeting": 5}, {"meeting": "not a code"}, {"code": "abc-defg-hij"}])
async def test_a_missing_or_bad_code_is_a_spoken_refusal(door, body):
    await door.admin_with("north star")
    answer = ok_json(await door.tool(JOIN_PATH, body))
    assert answer["status"] == "refused" and answer["reason"].endswith(".") and door.bot.created == []


async def test_leave_takes_the_agent_out_and_a_second_leave_is_refused(door):
    await door.admin_with("north star")
    ok_json(await door.tool(JOIN_PATH, {"meeting": "abc-defg-hij"}))
    assert ok_json(await door.tool(JOIN_PATH, {"meeting": "xyz-abcd-efg"})) == {
        "status": "refused", "reason": "North Star is already in a meeting. Ask it to leave first."}
    assert ok_json(await door.tool(LEAVE_PATH)) == {"status": "left"}
    assert door.bot.left == [BOT] and door.manager.meeting_for("north-star") is None
    assert ok_json(await door.tool(LEAVE_PATH)) == {"status": "refused", "reason": "north star is not in a meeting."}
    await door.manager.drain()


# --- the webhook -----------------------------------------------------------------------------


async def test_a_signed_webhook_reaches_the_manager(door):
    await door.admin_with("north star")
    ok_json(await door.tool(JOIN_PATH, {"meeting": "abc-defg-hij"}))
    response = await door.hook(state_change("joined_recording"))
    assert response.status_code == 200 and response.json() == {"ok": True}
    await door.manager.drain()
    assert door.bot.said == [NOTICE]


async def test_recorded_sample_payloads_from_the_bot_layers_docs_are_handled_end_to_end(door):
    await door.admin_with("north star")
    ok_json(await door.tool(JOIN_PATH, {"meeting": "abc-defg-hij"}))
    samples = [
        state_change("joined_recording"),
        {"idempotency_key": "k-t1", "bot_id": BOT, "bot_metadata": {}, "trigger": "transcript.update",
         "data": {"speaker_name": "Robin Sample", "speaker_uuid": "16778240", "speaker_user_uuid": None,
                  "speaker_is_host": True, "timestamp_ms": 1079, "duration_ms": 7710,
                  "transcription": {"transcript": "You can totally record this."}}},
        {"idempotency_key": "k-c1", "bot_id": BOT, "bot_metadata": {}, "trigger": "chat_messages.update",
         "data": {"id": "msg_abc", "to": "everyone", "text": "@north-star what did Robin say?", "timestamp": 1797000000,
                  "sender_name": "Sam Sample", "sender_uuid": "16778241", "timestamp_ms": 1797000000000,
                  "additional_data": {}, "sender_user_uuid": None}},
        {"idempotency_key": "k-p1", "bot_id": BOT, "bot_metadata": {}, "trigger": "participant_events.join_leave",
         "data": {"id": "pe_1", "participant_name": "Sam Sample", "event_type": "join", "timestamp_ms": 5}},
        {"idempotency_key": "k-e1", "bot_id": BOT, "bot_metadata": {}, "trigger": "bot.state_change",
         "data": {"new_state": "ended", "old_state": "post_processing", "created_at": "2023-07-15T14:30:45.123456Z",
                  "event_type": "post_processing_completed", "event_sub_type": None}},
    ]
    for sample in samples[:4]:
        assert (await door.hook(sample)).status_code == 200
    for _ in range(100):
        if len(door.bot.said) == 2:
            break
        await asyncio.sleep(0.002)
    assert door.bot.said == [NOTICE, "Sure."] and "You can totally record this." in door.llm.calls[0][1]
    assert (await door.hook(samples[4])).status_code == 200
    await door.manager.drain()
    assert door.manager.meeting_for("north-star") is None and door.bridge.meeting_jobs == ["notes"]


@pytest.mark.parametrize("signature", [None, "", "AAAA", sign({"other": 1}, WEBHOOK_SECRET),
                                       sign(state_change(), base64.b64encode(b"another secret").decode())])
async def test_an_unsigned_or_wrongly_signed_webhook_is_refused_and_changes_nothing(door, signature):
    await door.admin_with("north star")
    ok_json(await door.tool(JOIN_PATH, {"meeting": "abc-defg-hij"}))
    response = await door.hook(state_change("joined_recording"), signature=signature)
    assert response.status_code == 401
    await door.manager.drain()
    assert door.bot.chat == [] and door.manager.meeting_for("north-star").state == "joining"


async def test_a_body_changed_after_signing_is_refused(door):
    signed = state_change("joined_recording")
    tampered = json.dumps({**signed, "bot_id": "bot_other"}).encode()
    assert (await door.hook(signed, raw=tampered)).status_code == 401
    assert (await door.hook(signed, raw=b"not json")).status_code == 401
    assert (await door.hook(signed, raw=b"x" * 300_000)).status_code == 413


async def test_the_webhook_answers_503_when_its_secret_cannot_be_read_and_200_for_unknown_bots(door):
    assert (await door.hook(state_change(bot_id="bot_unknown"))).status_code == 200
    door.webhook_secret = SecretError("secret switchboard/meet: status 500")
    assert (await door.hook(state_change())).status_code == 503
    door.webhook_secret = ""
    assert (await door.hook(state_change())).status_code == 401


async def test_webhook_logs_carry_no_payload(door, caplog):
    import logging

    with caplog.at_level(logging.DEBUG):
        await door.hook({"trigger": "chat_messages.update", "data": {"text": "confidential words"}}, signature="bad")
    assert "refused" in caplog.text and "confidential" not in caplog.text
