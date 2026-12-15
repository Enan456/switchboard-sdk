"""The Attendee client and webhook signature, and the fast reply model client. No network."""
import base64
import json

import httpx
import pytest

from switchboard_sdk.agents.fastllm import ChatCompletions, FastLLMError
from switchboard_sdk.meetings.bot import SIGNATURE_HEADER, AttendeeClient, BotError, sign, verified_payload

KEY = "fake-attendee-api-key"
SECRET = base64.b64encode(b"fake-webhook-secret-32-bytes-000").decode()
# The shape of Attendee's documented bot.state_change delivery.
STATE_CHANGE = {
    "idempotency_key": "9a6b3f0e-0000-4000-8000-000000000001",
    "bot_id": "bot_fake0000000001",
    "bot_metadata": {"agent": "north-star"},
    "trigger": "bot.state_change",
    "data": {"new_state": "joined_recording", "old_state": "joining", "created_at": "2026-12-14T10:00:00Z",
             "event_type": "bot_joined_meeting", "event_sub_type": None},
}


class Attendee:
    def __init__(self, answer=None):
        self.requests: list[httpx.Request] = []
        self.answer = answer or httpx.Response(201, json={"id": "bot_fake0000000001", "state": "joining"})
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    async def handle(self, request):
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return httpx.Response(self.answer.status_code, content=self.answer.content, headers=self.answer.headers)


async def test_create_bot_asks_for_captions_only_and_no_recording():
    attendee = Attendee()
    bot = AttendeeClient("http://127.0.0.1:8000/", KEY, attendee.client)
    info = await bot.create_bot("https://meet.google.com/abc-defg-hij", "North Star — AI notetaker", {"agent": "north-star"})
    assert (info.id, info.state) == ("bot_fake0000000001", "joining")
    request = attendee.requests[0]
    assert str(request.url) == "http://127.0.0.1:8000/api/v1/bots"
    assert request.headers["Authorization"] == f"Token {KEY}"
    body = json.loads(request.content)
    assert body["meeting_url"] == "https://meet.google.com/abc-defg-hij"
    assert body["bot_name"] == "North Star — AI notetaker"
    assert body["metadata"] == {"agent": "north-star"}
    assert body["recording_settings"] == {"format": "none"}
    assert list(body["transcription_settings"]) == ["meeting_closed_captions"]  # no third-party speech-to-text
    assert body["automatic_leave_settings"]["waiting_room_timeout_seconds"] == 300


async def test_chat_and_leave_use_the_bot_id_and_chat_is_capped_at_meets_limit():
    attendee = Attendee(httpx.Response(200, json={}))
    bot = AttendeeClient("http://127.0.0.1:8000", KEY, attendee.client)
    await bot.send_chat("bot_fake0000000001", "x" * 900)
    await bot.leave("bot_fake0000000001")
    chat, leave = attendee.requests
    assert chat.url.path == "/api/v1/bots/bot_fake0000000001/send_chat_message"
    assert json.loads(chat.content) == {"to": "everyone", "message": "x" * 500}
    assert leave.url.path == "/api/v1/bots/bot_fake0000000001/leave"


@pytest.mark.parametrize("answer", [
    httpx.Response(400, json={"meeting_url": ["Invalid meeting URL"]}),
    httpx.Response(401, json={"detail": f"bad key {KEY}"}),
    httpx.ConnectError("refused"),
    httpx.Response(201, json={"state": "joining"}),
])
async def test_bot_layer_failures_raise_without_leaking_the_key_or_the_body(answer):
    bot = AttendeeClient("http://127.0.0.1:8000", KEY, Attendee(answer).client)
    with pytest.raises(BotError) as failed:
        await bot.create_bot("https://meet.google.com/abc-defg-hij", "x", {})
    assert KEY not in str(failed.value) and "Invalid" not in str(failed.value)
    assert KEY not in repr(bot)


def test_signature_matches_attendees_documented_scheme_and_verifies():
    import hashlib
    import hmac

    canonical = json.dumps(STATE_CHANGE, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    documented = base64.b64encode(
        hmac.new(base64.b64decode(SECRET), canonical.encode(), hashlib.sha256).digest()).decode()
    assert sign(STATE_CHANGE, SECRET) == documented
    # Key order and spacing on the wire do not matter: the signature is over the canonical form.
    raw = json.dumps(STATE_CHANGE, indent=2).encode()
    assert verified_payload(raw, documented, SECRET) == STATE_CHANGE
    assert SIGNATURE_HEADER == "X-Webhook-Signature"


def test_unicode_in_a_payload_is_signed_as_utf8_not_escaped():
    payload = {"trigger": "chat_messages.update", "data": {"text": "café — ok"}}
    raw = json.dumps(payload).encode()  # escaped on the wire, as Python's requests sends it
    assert verified_payload(raw, sign(payload, SECRET), SECRET) == payload


@pytest.mark.parametrize("raw,signature,secret", [
    (json.dumps(STATE_CHANGE).encode(), None, SECRET),
    (json.dumps(STATE_CHANGE).encode(), "", SECRET),
    (json.dumps(STATE_CHANGE).encode(), "AAAA", SECRET),
    (json.dumps({**STATE_CHANGE, "bot_id": "bot_other"}).encode(), sign(STATE_CHANGE, SECRET), SECRET),
    (json.dumps(STATE_CHANGE).encode(), sign(STATE_CHANGE, base64.b64encode(b"another").decode()), SECRET),
    (b"not json", sign(STATE_CHANGE, SECRET), SECRET),
    (b"[1, 2]", sign([1, 2], SECRET), SECRET),
    (json.dumps(STATE_CHANGE).encode(), sign(STATE_CHANGE, SECRET), ""),
    (json.dumps(STATE_CHANGE).encode(), "x", "not base64!"),
])
def test_a_webhook_that_does_not_verify_is_none(raw, signature, secret):
    assert verified_payload(raw, signature, secret) is None


class Model:
    def __init__(self, answer=None):
        self.requests: list[httpx.Request] = []
        self.answer = answer or httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "Paris."}}]})
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    async def handle(self, request):
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return httpx.Response(self.answer.status_code, content=self.answer.content, headers=self.answer.headers)


async def test_fast_model_sends_system_and_user_apart_and_returns_the_text():
    model = Model()
    llm = ChatCompletions("http://llm.test/v1/", "small", client=model.client)
    assert await llm.complete("the rules", "the question") == "Paris."
    request = model.requests[0]
    assert str(request.url) == "http://llm.test/v1/chat/completions"
    assert "Authorization" not in request.headers
    body = json.loads(request.content)
    assert body["model"] == "small" and body["stream"] is False and body["max_tokens"] == 400
    assert body["messages"] == [{"role": "system", "content": "the rules"}, {"role": "user", "content": "the question"}]


async def test_fast_model_key_is_a_bearer_token_and_stays_out_of_repr():
    model = Model()
    llm = ChatCompletions("http://llm.test/v1", "small", api_key="fake-llm-key", client=model.client)
    await llm.complete("s", "u")
    assert model.requests[0].headers["Authorization"] == "Bearer fake-llm-key"
    assert "fake-llm-key" not in repr(llm)


@pytest.mark.parametrize("answer", [
    httpx.Response(500, text="fake-llm-key exploded"), httpx.ReadTimeout("slow"),
    httpx.Response(200, json={"choices": []}), httpx.Response(200, text="<html>"),
])
async def test_fast_model_failures_raise_a_loggable_error(answer):
    llm = ChatCompletions("http://llm.test/v1", "small", api_key="fake-llm-key", client=Model(answer).client)
    with pytest.raises(FastLLMError) as failed:
        await llm.complete("s", "u")
    assert "fake-llm-key" not in str(failed.value)


async def test_fast_model_null_content_is_an_empty_answer():
    answer = httpx.Response(200, json={"choices": [{"message": {"content": None}}]})
    assert await ChatCompletions("http://x.test/v1", "m", client=Model(answer).client).complete("s", "u") == ""


async def test_a_webhook_url_makes_the_bot_deliver_its_own_events_there():
    attendee = Attendee()
    bot = AttendeeClient("http://127.0.0.1:8000", KEY, attendee.client, webhook_url="http://127.0.0.1:8080/meet/webhook")
    await bot.create_bot("https://meet.google.com/abc-defg-hij", "x", {})
    assert json.loads(attendee.requests[0].content)["webhooks"] == [{
        "url": "http://127.0.0.1:8080/meet/webhook",
        "triggers": ["bot.state_change", "transcript.update", "chat_messages.update"],
    }]
    plain = Attendee()
    await AttendeeClient("http://127.0.0.1:8000", KEY, plain.client).create_bot("https://meet.google.com/abc-defg-hij", "x", {})
    assert "webhooks" not in json.loads(plain.requests[0].content)


async def test_keys_may_be_read_lazily_and_a_failed_read_is_a_plain_error():
    async def key():
        return KEY

    async def broken():
        raise RuntimeError("secret store says fake-attendee-api-key")

    attendee = Attendee()
    await AttendeeClient("http://127.0.0.1:8000", key, attendee.client).leave("bot_1")
    assert attendee.requests[0].headers["Authorization"] == f"Token {KEY}"
    with pytest.raises(BotError) as failed:
        await AttendeeClient("http://127.0.0.1:8000", broken, attendee.client).leave("bot_1")
    assert KEY not in str(failed.value)

    async def no_key():
        return None

    model = Model()
    await ChatCompletions("http://x.test/v1", "m", api_key=no_key, client=model.client).complete("s", "u", max_tokens=900)
    assert "Authorization" not in model.requests[0].headers and json.loads(model.requests[0].content)["max_tokens"] == 900
    with pytest.raises(FastLLMError):
        await ChatCompletions("http://x.test/v1", "m", api_key=broken, client=model.client).complete("s", "u")
