"""Eleven mode: hand-off to an ElevenLabs voice agent and the tool endpoints it calls.

No network: ElevenLabs and Twilio's REST API are an httpx MockTransport, secrets are fake.
"""
import asyncio
import base64
import json
import logging
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest

from switchboard_sdk.agents.bridge import AgentBridge, Job
from switchboard_sdk.directory import Directory
from switchboard_sdk.voice.eleven import (
    CALLBACK_TOOL_PATH, CHECK_PATH, CONNECT_PATH, REGISTER_URL, RESULT_LIMIT, RESULT_MISSED_PATH,
    RESULT_REQUEST_PATH, RESULT_STATUS_PATH, RESUME_PATH, TASK_PATH, ElevenConfig, ElevenConfigError, ElevenOptions, wait_seconds,
)
from switchboard_sdk.telephony.frontdoor import CallRegistry, create_front_door
from switchboard_sdk.auth.lockout import Lockout
from switchboard_sdk.auth.pin import hash_pin
from switchboard_sdk.secrets import AgentEndpoint, ElevenLabsCredentials, SecretError, TwilioCredentials
from switchboard_sdk.auth.tiers import Tier
from switchboard_sdk.auth.totp import TotpVerifier, totp_code
from switchboard_sdk.telephony.signature import compute_signature

AUTH_TOKEN = "fake-twilio-auth-token"
PUBLIC_URL = "https://voice.example.test"
STREAM_URL = "wss://voice.example.test/twilio/stream"
VOICE, AUTH, OPERATOR, TURN = "/twilio/voice", "/twilio/auth", "/twilio/operator", "/twilio/turn"
TOOLS = [CONNECT_PATH, TASK_PATH, CHECK_PATH, CALLBACK_TOOL_PATH]

LINE = "+15550100000"    # the switchboard's own number
ALEX = "+15550100001"    # admin, PIN and TOTP
SAM = "+15550100002"     # known, PIN
RILEY = "+15550100003"   # known, no PIN
NONAME = "+15550100005"  # known, PIN, no display name
ALEX_PIN = "4826"        # fake
SAM_PIN = "40404"        # fake
FAKE_SECRET = base64.b32encode(b"fake-totp-seed-00001").decode()
T0 = 1_700_000_000.0
FAST = 1000

API_KEY = "fake-elevenlabs-api-key"
TOOL_SECRET = "fake-tool-secret-value"
TWILIO_SID = "ACfake000000000000000000000000000"
TWILIO_REST_TOKEN = "fake-twilio-rest-token"
EL_TWIML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<Response><Connect>'
    '<Stream url="wss://api.elevenlabs.example/twilio/inbound"><Parameter name="conversation_id" '
    'value="conv_fake" /></Stream></Connect></Response>\n'
)
CONFIG = ElevenConfig(operator="agent_fake_operator", agents={"north-star": "agent_fake_north", "vault": "agent_fake_vault"})
SID = "CAfake01"
ROUTINE_HOST = "hooks.elevenlabs.example"


def _agent(name, ext, known_ok, capabilities, aliases=()):
    return {
        "name": name, "extension": ext, "voice_id": f"voice-{ext}", "persona": "", "chat_username": name,
        "known_tier_allowed": known_ok, "capabilities": capabilities, "aliases": list(aliases),
    }


def _directory(operator_known_ok: bool = True) -> Directory:
    return Directory.from_dict({
        "agents": [
            _agent("Operator", "0", operator_known_ok, "Connects calls.", ["switchboard"]),
            _agent("north-star", "101", True, "Runs the GPU box.", ["north"]),
            _agent("vault", "102", False, "Keeps secrets."),
            _agent("finder", "103", True, "Looks things up."),  # no ElevenLabs agent configured
        ],
        "people": [
            {"username": "alex.example", "display_name": "Alex", "phone": ALEX, "tier": "admin",
             "pin_hash": hash_pin(ALEX_PIN, iterations=FAST)},
            {"username": "sam.sample", "display_name": "Sam Sample", "phone": SAM, "tier": "known",
             "pin_hash": hash_pin(SAM_PIN, iterations=FAST)},
            {"username": "riley.sample", "display_name": "Riley", "phone": RILEY, "tier": "known"},
            {"username": "no.name", "display_name": "", "phone": NONAME, "tier": "known",
             "pin_hash": hash_pin(SAM_PIN, iterations=FAST)},
        ],
    })


class FakeSecrets:
    def __init__(self):
        self.totp = {"alex.example": FAKE_SECRET}
        self.eleven: object = ElevenLabsCredentials(api_key=API_KEY, tool_secret=TOOL_SECRET)
        self.no_endpoint: dict[str, Exception] = {}  # agent name -> what reading its endpoint raises
        self.endpoint_reads: list[str] = []

    async def agent_endpoint(self, agent):
        self.endpoint_reads.append(agent)
        if agent in self.no_endpoint:
            raise self.no_endpoint[agent]
        return AgentEndpoint(url="http://agent.test:8080", gateway_token="fake-gateway-token")

    async def totp_secret(self, username):
        return self.totp.get(username)

    async def elevenlabs(self):
        if isinstance(self.eleven, Exception):
            raise self.eleven
        return self.eleven

    async def twilio_credentials(self):
        return TwilioCredentials(account_sid=TWILIO_SID, from_number=LINE, auth_token=TWILIO_REST_TOKEN)


class FakeBridge:
    """Stands in for AgentBridge: same tier rule, jobs finished by the test."""

    def __init__(self):
        self.jobs: dict[str, Job] = {}
        self.started: list[tuple[str, str, str, Tier]] = []

    def authorize(self, tier, agent, in_conference=False):
        return AgentBridge.authorize(self, tier, agent, in_conference)

    def start_job(self, agent, text, call_sid, tier, in_conference=False):
        self.authorize(tier, agent, in_conference)
        job = Job(id=f"job-{len(self.jobs) + 1}", agent=agent.name, status="running", text="", error=None)
        self.jobs[job.id] = job
        self.started.append((agent.name, text, call_sid, tier))
        return job

    def job(self, job_id):
        return self.jobs.get(job_id)

    async def wait(self, job_id):
        job = self.jobs[job_id]
        while job.status == "running":
            await asyncio.sleep(0.002)
        return job

    def finish(self, text, status="done", error=None):
        job = list(self.jobs.values())[-1]
        job.text, job.status, job.error = text, status, error
        return job


class Outside:
    """ElevenLabs and Twilio's REST API, as one mock transport that records what it was sent."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.register: object = httpx.Response(200, text=EL_TWIML, headers={"content-type": "text/xml"})
        self.update: object = httpx.Response(200, json={"sid": SID, "status": "in-progress"})
        self.routine: object = httpx.Response(200, json={"ok": True})  # the ElevenLabs routine's webhook
        self.register_delay = 0.0
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url) == REGISTER_URL:
            if self.register_delay:
                await asyncio.sleep(self.register_delay)
            answer = self.register
        elif request.url.host == "api.twilio.com":
            answer = self.update
        elif request.url.host == ROUTINE_HOST:
            answer = self.routine
        else:
            raise AssertionError(f"unexpected outbound request to {request.url.host}")
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer.status_code, content=answer.content, headers=answer.headers)

    @property
    def registers(self):
        return [r for r in self.requests if str(r.url) == REGISTER_URL]

    @property
    def updates(self):
        return [r for r in self.requests if r.url.host == "api.twilio.com"]

    @property
    def routines(self):
        return [r for r in self.requests if r.url.host == ROUTINE_HOST]


class Door:
    def __init__(self, bridge=None, config=CONFIG, directory=None, **options):
        self.secrets = FakeSecrets()
        self.registry = CallRegistry()
        self.bridge = bridge if bridge is not None else FakeBridge()
        self.outside = Outside()
        self.now = T0
        options.setdefault("connect_delay", 0.01)
        options.setdefault("register_timeout", 0.5)
        options.setdefault("default_wait", 0.03)
        self.dialled = []
        place_call = options.pop("place_call", None)
        callback_pin = options.pop("callback_pin", True)
        self.lockout = Lockout()
        self.app = create_front_door(
            place_call=place_call(self) if place_call else None, callback_delay=0.0, callback_pin=callback_pin,
            auth_token=AUTH_TOKEN, public_url=PUBLIC_URL, stream_url=STREAM_URL, directory=directory or _directory(),
            secrets=self.secrets, verifier=TotpVerifier(), lockout=self.lockout, registry=self.registry,
            clock=lambda: self.now, mode="eleven", bridge=self.bridge, wait_slice=0.02,
            eleven=ElevenOptions(config=config, http=self.outside.client, **options),
        )
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=PUBLIC_URL)

    async def post(self, path, sid=SID, signature="auto", **params):
        params = {"CallSid": sid, **params}
        headers = {}
        if signature == "auto":
            signature = compute_signature(AUTH_TOKEN, PUBLIC_URL + path, params)
        if signature is not None:
            headers["X-Twilio-Signature"] = signature
        return await self.client.post(path, data=params, headers=headers)

    def state(self, sid=SID):
        return self.registry.get(sid)

    async def call_in(self, number=SAM, pin=SAM_PIN, sid=SID):
        """Ring in and give the PIN; the answer is whatever the hand-off produced."""
        await self.post(VOICE, sid, From=number, To=LINE)
        return await self.post(AUTH, sid, From=number, To=LINE, Digits=pin)

    async def tool(self, path, body=None, sid=SID, secret=TOOL_SECRET, token="auto"):
        headers = {}
        if secret is not None:
            headers["X-Switchboard-Secret"] = secret
        if token == "auto":
            token = self.state(sid).eleven_token
        if token is not None:
            headers["X-Call-Token"] = token
        return await self.client.post(path, json={} if body is None else body, headers=headers)

    async def settle(self, seconds=0.05):
        await asyncio.sleep(seconds)


@pytest.fixture
def door():
    return Door()


def redirect_of(response) -> str | None:
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "application/xml"
    found = ET.fromstring(response.text).findall("Redirect")
    return found[0].text[len(PUBLIC_URL):] if found else None


def spoken(response) -> str:
    return " ".join(e.text for e in ET.fromstring(response.text).iter("Say"))


def ok_json(response) -> dict:
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, dict)
    return body


# --- config ---------------------------------------------------------------------------


def test_config_example_file_loads():
    example = Path(__file__).resolve().parents[1] / "examples" / "config" / "elevenlabs.example.json"
    config = ElevenConfig.load(example)
    assert config.agent_id(None) and config.agents


def test_config_looks_agents_up_by_directory_name_and_the_operator_by_none():
    assert CONFIG.agent_id(None) == "agent_fake_operator"
    assert CONFIG.agent_id("north-star") == "agent_fake_north"
    assert CONFIG.agent_id("finder") is None
    assert ElevenConfig.from_dict({"agents": {}}).agent_id(None) is None


@pytest.mark.parametrize("bad", [
    [], {"operator": 5, "agents": {}}, {"operator": "a"}, {"operator": "a", "agents": []},
    {"operator": "a", "agents": {"x": 1}}, {"operator": "a", "agents": {"x": ""}},
])
def test_config_refuses_malformed_data(bad):
    with pytest.raises(ElevenConfigError):
        ElevenConfig.from_dict(bad)


def test_config_load_names_the_file_on_bad_json(tmp_path):
    path = tmp_path / "elevenlabs.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ElevenConfigError, match="elevenlabs.json"):
        ElevenConfig.load(path)


def test_eleven_mode_needs_a_bridge_and_its_options():
    common = dict(
        auth_token=AUTH_TOKEN, public_url=PUBLIC_URL, stream_url=STREAM_URL, directory=_directory(),
        secrets=FakeSecrets(), verifier=TotpVerifier(), lockout=Lockout(), registry=CallRegistry(), mode="eleven",
    )
    with pytest.raises(ValueError):
        create_front_door(**common, bridge=FakeBridge())
    with pytest.raises(ValueError):
        create_front_door(**common, eleven=ElevenOptions(config=CONFIG))


# --- hand-off -------------------------------------------------------------------------


async def test_a_verified_caller_is_handed_to_the_elevenlabs_operator(door):
    response = await door.call_in(SAM, SAM_PIN)

    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "application/xml"
    assert response.text == EL_TWIML  # verbatim
    (request,) = door.outside.registers
    assert request.method == "POST"
    assert request.headers["xi-api-key"] == API_KEY
    state = door.state()
    assert state.to_number == LINE and state.agent is None
    assert len(state.eleven_token) >= 32
    assert door.registry.by_token(state.eleven_token) is state
    assert json.loads(request.content) == {
        "agent_id": "agent_fake_operator",
        "from_number": SAM,
        "to_number": LINE,
        "direction": "inbound",
        "conversation_initiation_client_data": {
            "dynamic_variables": {
                "caller_name": "Sam Sample",
                "caller_tier": "known",
                "agent_name": "operator",
                "pending_result": "no",
                "secret__call_token": state.eleven_token,
            }
        },
    }


async def test_an_admin_by_code_is_announced_as_admin(door):
    await door.post(VOICE, From=ALEX, To=LINE)
    await door.post(AUTH, From=ALEX, To=LINE, Digits=totp_code(FAKE_SECRET, T0))
    variables = json.loads(door.outside.registers[0].content)["conversation_initiation_client_data"]["dynamic_variables"]
    assert variables["caller_tier"] == "admin" and variables["caller_name"] == "Alex"
    assert door.state().tier == Tier.ADMIN


async def test_a_caller_without_a_display_name_goes_by_username(door):
    await door.call_in(NONAME, SAM_PIN)
    variables = json.loads(door.outside.registers[0].content)["conversation_initiation_client_data"]["dynamic_variables"]
    assert variables["caller_name"] == "no.name"


async def test_each_call_gets_its_own_token(door):
    await door.call_in(SAM, SAM_PIN, sid="CAone")
    await door.call_in(ALEX, ALEX_PIN, sid="CAtwo")
    one, two = door.state("CAone").eleven_token, door.state("CAtwo").eleven_token
    assert one != two
    assert door.registry.by_token(one).call_sid == "CAone" and door.registry.by_token(two).call_sid == "CAtwo"


async def test_a_wrong_pin_is_not_handed_off(door):
    await door.post(VOICE, From=SAM, To=LINE)
    response = await door.post(AUTH, From=SAM, To=LINE, Digits="00000")
    assert "Gather" in response.text
    assert door.outside.requests == [] and door.state().eleven_token is None


async def test_a_caller_known_only_by_number_stays_on_the_turns_flow(door):
    response = await door.post(VOICE, From=RILEY, To=LINE)
    assert redirect_of(response) == OPERATOR
    assert door.outside.requests == [] and door.state().eleven_token is None


@pytest.mark.parametrize("failure", [
    httpx.Response(500, text="upstream exploded"),
    httpx.Response(401, json={"detail": "bad key"}),
    httpx.Response(200, text=""),
    httpx.Response(200, json={"detail": "not twiml"}),
    httpx.ReadTimeout("timed out"),
    httpx.ConnectError("no route"),
])
async def test_a_failed_register_call_falls_back_to_the_turns_operator(door, failure, caplog):
    door.outside.register = failure
    with caplog.at_level(logging.INFO):
        response = await door.call_in(SAM, SAM_PIN)

    assert redirect_of(response) == OPERATOR
    state = door.state()
    assert state.authenticated and state.eleven_token is None
    assert any("hand-off" in r.getMessage() and r.levelno >= logging.ERROR for r in caplog.records)
    assert API_KEY not in caplog.text and "upstream exploded" not in caplog.text
    sent = json.loads(door.outside.registers[0].content)["conversation_initiation_client_data"]["dynamic_variables"]
    assert sent["secret__call_token"] not in caplog.text and SAM not in caplog.text
    assert door.registry.by_token(sent["secret__call_token"]) is None
    # the turns flow carries on from there
    assert "Who would you like to speak to" in spoken(await door.post(OPERATOR, From=SAM))


async def test_a_register_call_that_takes_too_long_falls_back():
    door = Door(register_timeout=0.05)
    door.outside.register_delay = 0.5
    started = time.monotonic()
    response = await door.call_in(SAM, SAM_PIN)
    assert time.monotonic() - started < 0.4
    assert redirect_of(response) == OPERATOR and door.state().eleven_token is None


async def test_no_operator_in_the_config_falls_back_without_calling_out():
    door = Door(config=ElevenConfig(operator=None, agents={"north-star": "agent_fake_north"}))
    response = await door.call_in(SAM, SAM_PIN)
    assert redirect_of(response) == OPERATOR
    assert door.outside.requests == [] and door.state().eleven_token is None


async def test_unreadable_elevenlabs_secret_falls_back(door):
    door.secrets.eleven = SecretError("secret switchboard/elevenlabs: status 500")
    response = await door.call_in(SAM, SAM_PIN)
    assert redirect_of(response) == OPERATOR and door.outside.requests == []


async def test_register_timeout_defaults_to_six_seconds():
    assert ElevenOptions(config=CONFIG).register_timeout == 6.0
    assert ElevenOptions(config=CONFIG).connect_delay == 1.5


# --- /twilio/eleven/resume ------------------------------------------------------------


async def test_unsigned_resume_is_refused(door):
    await door.call_in(SAM, SAM_PIN)
    before = len(door.outside.requests)
    assert (await door.post(RESUME_PATH, signature=None)).status_code == 403
    assert (await door.post(RESUME_PATH, signature="bm90IGEgc2lnbmF0dXJl")).status_code == 403
    assert len(door.outside.requests) == before


async def test_resume_for_an_unknown_or_unverified_call_is_not_handed_off(door):
    assert redirect_of(await door.post(RESUME_PATH, sid="CAnever-seen", From=SAM)) == OPERATOR
    await door.post(VOICE, sid="CAriley", From=RILEY, To=LINE)
    assert redirect_of(await door.post(RESUME_PATH, sid="CAriley", From=RILEY)) == OPERATOR
    assert door.outside.requests == []
    assert door.state("CAnever-seen").tier == Tier.ANONYMOUS


async def test_resume_hands_the_call_to_the_current_target_with_a_fresh_token(door):
    await door.call_in(SAM, SAM_PIN)
    old = door.state().eleven_token
    door.state().agent = "north-star"

    response = await door.post(RESUME_PATH, From=SAM, To=LINE)

    assert response.text == EL_TWIML
    body = json.loads(door.outside.registers[-1].content)
    new = door.state().eleven_token
    assert body["agent_id"] == "agent_fake_north"
    assert body["from_number"] == SAM and body["to_number"] == LINE
    assert body["conversation_initiation_client_data"]["dynamic_variables"] == {
        "caller_name": "Sam Sample", "caller_tier": "known", "agent_name": "north-star", "pending_result": "no",
        "secret__call_token": new,
    }
    assert new != old and door.registry.by_token(old) is None
    assert (await door.tool(CHECK_PATH, token=old)).status_code == 403


async def test_resume_never_hands_a_caller_to_an_agent_above_their_tier(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "vault"  # however it got there, the tier rule is checked again
    await door.post(RESUME_PATH, From=SAM, To=LINE)
    body = json.loads(door.outside.registers[-1].content)
    assert body["agent_id"] == "agent_fake_operator" and door.state().agent is None


async def test_resume_falls_back_to_the_turns_agent_when_register_fails(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    door.outside.register = httpx.Response(503)
    response = await door.post(RESUME_PATH, From=SAM, To=LINE)
    assert redirect_of(response) == TURN
    assert spoken(response)  # never dead air
    assert door.state().agent == "north-star" and door.state().eleven_token is None


# --- tool endpoints: who may call -----------------------------------------------------


@pytest.mark.parametrize("path", TOOLS)
async def test_tools_need_the_shared_secret(door, path):
    await door.call_in(SAM, SAM_PIN)
    for secret in (None, "", "wrong", TOOL_SECRET + "x", TOOL_SECRET[:-1], "sécret".encode()):
        response = await door.tool(path, {"target": "north", "request": "x"}, secret=secret)
        assert response.status_code == 401, secret
    assert door.outside.updates == [] and door.bridge.started == []


@pytest.mark.parametrize("path", TOOLS)
async def test_tools_need_a_live_call_token(door, path):
    await door.call_in(SAM, SAM_PIN)
    for token in (None, "", "not-a-token", door.state().eleven_token + "x", SID):
        response = await door.tool(path, {"target": "north", "request": "x"}, token=token)
        assert response.status_code == 403, token
    await door.settle()
    assert door.outside.updates == [] and door.bridge.started == []


@pytest.mark.parametrize("path", TOOLS)
async def test_a_token_for_a_call_that_is_not_verified_is_refused(door, path):
    await door.call_in(SAM, SAM_PIN)
    token = door.state().eleven_token
    door.state().authenticated = False
    assert (await door.tool(path, {"target": "north", "request": "x"}, token=token)).status_code == 403
    # and a token put on a call that never gave a PIN is worth nothing either
    await door.post(VOICE, sid="CAriley", From=RILEY, To=LINE)
    door.registry.set_token(door.state("CAriley"), "planted-token")
    response = await door.tool(path, {"target": "north", "request": "x"}, sid="CAriley", token="planted-token")
    assert response.status_code == 403


@pytest.mark.parametrize("path", TOOLS)
async def test_tools_are_gone_after_a_fallback_to_turns(door, path):
    await door.call_in(SAM, SAM_PIN)
    token = door.state().eleven_token
    door.outside.register = httpx.Response(500)
    await door.post(RESUME_PATH, From=SAM, To=LINE)
    assert (await door.tool(path, {"target": "north", "request": "x"}, token=token)).status_code == 403


@pytest.mark.parametrize("path", TOOLS)
async def test_tools_answer_503_when_the_secret_cannot_be_read(door, path):
    door.secrets.eleven = SecretError("secret switchboard/elevenlabs: status 500")
    await door.call_in(SAM, SAM_PIN)  # falls back; nothing is cached
    door.registry.set_token(door.state(), "planted-token")
    assert (await door.tool(path, token="planted-token")).status_code == 503


@pytest.mark.parametrize("path", TOOLS)
async def test_tools_put_up_with_a_body_that_is_not_a_json_object(door, path):
    await door.call_in(SAM, SAM_PIN)
    headers = {"X-Switchboard-Secret": TOOL_SECRET, "X-Call-Token": door.state().eleven_token}
    for content in (b"", b"not json", b"[1, 2]", b'"text"'):
        response = await door.client.post(path, content=content, headers=headers)
        assert ok_json(response)["status"] in ("refused", "none")


# --- connect --------------------------------------------------------------------------


async def test_connect_to_an_unknown_target_is_refused(door):
    await door.call_in(SAM, SAM_PIN)
    for target in ("nobody at all", "999", "", None, 7):
        body = ok_json(await door.tool(CONNECT_PATH, {"target": target}))
        assert body["status"] == "refused" and body["reason"]
    await door.settle()
    assert door.outside.updates == [] and door.state().agent is None


async def test_connect_refuses_an_agent_the_known_tier_may_not_reach(door):
    await door.call_in(SAM, SAM_PIN)
    for target in ("vault", "102"):
        body = ok_json(await door.tool(CONNECT_PATH, {"target": target}))
        assert body == {"status": "refused", "reason": "You are not permitted to reach vault."}
    await door.settle()
    assert door.outside.updates == [] and door.state().agent is None


async def test_connect_ignores_any_tier_or_identity_in_the_body(door):
    await door.call_in(SAM, SAM_PIN)
    body = ok_json(await door.tool(CONNECT_PATH, {
        "target": "vault", "tier": "admin", "caller_tier": "admin", "caller_name": "Alex",
        "authenticated": True, "call_sid": "CAother", "agent": "north-star",
    }))
    assert body["status"] == "refused"
    assert door.state().tier == Tier.KNOWN and door.state().agent is None


async def test_connect_refuses_an_agent_with_no_elevenlabs_agent(door):
    await door.call_in(SAM, SAM_PIN)
    body = ok_json(await door.tool(CONNECT_PATH, {"target": "finder"}))
    assert body["status"] == "refused" and "finder" in body["reason"]
    await door.settle()
    assert door.outside.updates == [] and door.state().agent is None


@pytest.mark.parametrize("target", ["north-star", "North Star", "north", "101", "one zero one", "put me through to north please"])
async def test_connect_sets_the_target_and_schedules_one_twilio_redirect(door, target):
    await door.call_in(SAM, SAM_PIN)

    body = ok_json(await door.tool(CONNECT_PATH, {"target": target}))

    assert body == {"status": "connecting", "target": "north star"}
    assert door.state().agent == "north-star"
    assert door.outside.updates == []  # not before the voice agent has had time to say so
    await door.settle()
    (update,) = door.outside.updates
    assert update.method == "POST"
    assert str(update.url) == f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_SID}/Calls/{SID}.json"
    assert dict(httpx.QueryParams(update.content.decode())) == {
        "Url": PUBLIC_URL + RESUME_PATH, "Method": "POST",
    }
    basic = base64.b64encode(f"{TWILIO_SID}:{TWILIO_REST_TOKEN}".encode()).decode()
    assert update.headers["Authorization"] == "Basic " + basic


async def test_the_twilio_redirect_waits_for_the_voice_agent_to_finish_speaking():
    door = Door(connect_delay=0.2)
    await door.call_in(SAM, SAM_PIN)
    await door.tool(CONNECT_PATH, {"target": "north"})
    await door.settle(0.08)
    assert door.outside.updates == []
    await door.settle(0.25)
    assert len(door.outside.updates) == 1


async def test_a_second_connect_before_the_redirect_replaces_the_first():
    door = Door(connect_delay=0.1)
    await door.call_in(ALEX, ALEX_PIN)
    door.state().tier = Tier.ADMIN
    await door.tool(CONNECT_PATH, {"target": "north"})
    await door.tool(CONNECT_PATH, {"target": "vault"})
    door.outside.update = httpx.Response(500)
    await door.settle(0.3)
    assert len(door.outside.updates) == 1
    assert door.state().agent is None  # back with the voice the caller never left


async def test_an_admin_may_connect_to_an_admin_only_agent(door):
    await door.call_in(ALEX, ALEX_PIN)  # pin_tier is KNOWN: the PIN alone is not enough
    assert ok_json(await door.tool(CONNECT_PATH, {"target": "vault"}))["status"] == "refused"
    await door.post(VOICE, sid="CAadmin", From=ALEX, To=LINE)
    await door.post(AUTH, sid="CAadmin", From=ALEX, To=LINE, Digits=totp_code(FAKE_SECRET, T0))
    body = ok_json(await door.tool(CONNECT_PATH, {"target": "vault"}, sid="CAadmin"))
    assert body == {"status": "connecting", "target": "vault"}
    assert door.state("CAadmin").agent == "vault"


@pytest.mark.parametrize("target", ["operator", "the operator", "0", "switchboard", "back to the operator"])
async def test_connect_back_to_the_operator(door, target):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    body = ok_json(await door.tool(CONNECT_PATH, {"target": target}))
    assert body == {"status": "connecting", "target": "the operator"}
    assert door.state().agent is None
    await door.settle()
    assert len(door.outside.updates) == 1


async def test_connect_to_where_the_caller_already_is_does_nothing(door):
    await door.call_in(SAM, SAM_PIN)
    assert ok_json(await door.tool(CONNECT_PATH, {"target": "operator"}))["status"] == "refused"
    door.state().agent = "north-star"
    assert ok_json(await door.tool(CONNECT_PATH, {"target": "north"}))["status"] == "refused"
    await door.settle()
    assert door.outside.updates == []


async def test_a_failed_twilio_redirect_puts_the_target_back(door, caplog):
    await door.call_in(SAM, SAM_PIN)
    door.outside.update = httpx.Response(404, json={"message": "call not found"})
    with caplog.at_level(logging.INFO):
        assert ok_json(await door.tool(CONNECT_PATH, {"target": "north"}))["status"] == "connecting"
        await door.settle()
    assert door.state().agent is None
    assert any("redirect" in r.getMessage() and r.levelno >= logging.ERROR for r in caplog.records)
    assert TWILIO_REST_TOKEN not in caplog.text


async def test_connect_then_resume_reaches_the_agents_voice(door):
    await door.call_in(SAM, SAM_PIN)
    await door.tool(CONNECT_PATH, {"target": "north"})
    await door.settle()
    response = await door.post(RESUME_PATH, From=SAM, To=LINE)
    assert response.text == EL_TWIML
    assert json.loads(door.outside.registers[-1].content)["agent_id"] == "agent_fake_north"


# --- task -----------------------------------------------------------------------------


NO_SECRET = SecretError("secret switchboard/agents/Operator not found")


@pytest.mark.parametrize("failure", [NO_SECRET, SecretError("secret switchboard/agents/Operator: status 500"),
                                     RuntimeError("store is down")])
async def test_task_with_the_operator_is_refused_when_the_operator_has_no_endpoint(door, failure):
    door.secrets.no_endpoint["Operator"] = failure
    await door.call_in(SAM, SAM_PIN)
    body = ok_json(await door.tool(TASK_PATH, {"request": "restart the GPU box"}))
    assert body == {"status": "refused",
                    "reason": "The operator does not take requests. Ask to be connected to an agent first."}
    assert door.bridge.started == []
    assert ok_json(await door.tool(CHECK_PATH)) == {"status": "none"}


async def test_task_with_the_operator_goes_to_the_operators_own_agent(door):
    await door.call_in(SAM, SAM_PIN)
    assert door.state().agent is None  # the call is with the operator
    body = ok_json(await door.tool(TASK_PATH, {
        "request": "  find me a florist  ", "agent": "vault", "target": "vault", "tier": "admin",
    }))
    assert body == {"status": "started"}
    # the directory's operator agent, at the call's own tier; nothing in the body is believed
    assert door.bridge.started == [("Operator", "find me a florist", SID, Tier.KNOWN)]
    assert "Operator" in door.secrets.endpoint_reads
    assert door.state().agent is None  # the caller stays with the operator's voice
    door.bridge.finish("Three florists deliver tomorrow.")
    assert ok_json(await door.tool(CHECK_PATH)) == {"status": "done", "result": "Three florists deliver tomorrow."}


async def test_the_operators_agent_is_closed_to_tier_known_unless_the_directory_opens_it():
    door = Door(directory=_directory(operator_known_ok=False))
    await door.call_in(SAM, SAM_PIN)
    body = ok_json(await door.tool(TASK_PATH, {"request": "what does juniper do", "tier": "admin"}))
    assert body == {"status": "refused", "reason": "You are not permitted to reach the operator."}
    assert door.bridge.started == []
    # an admin (authenticator code on this call) may use it either way
    await door.post(VOICE, sid="CAadmin", From=ALEX, To=LINE)
    await door.post(AUTH, sid="CAadmin", From=ALEX, To=LINE, Digits=totp_code(FAKE_SECRET, T0))
    assert ok_json(await door.tool(TASK_PATH, {"request": "book a table"}, sid="CAadmin")) == {"status": "started"}
    assert door.bridge.started == [("Operator", "book a table", "CAadmin", Tier.ADMIN)]


async def test_a_second_operator_task_while_one_is_running_is_busy(door):
    await door.call_in(SAM, SAM_PIN)
    assert ok_json(await door.tool(TASK_PATH, {"request": "first"}))["status"] == "started"
    body = ok_json(await door.tool(TASK_PATH, {"request": "second"}))
    assert body == {"status": "busy", "detail": "the operator is still working on the last request."}
    assert len(door.bridge.started) == 1


async def test_an_operator_task_needs_a_request(door):
    await door.call_in(SAM, SAM_PIN)
    for request in (None, "", "   ", 5):
        assert ok_json(await door.tool(TASK_PATH, {"request": request}))["status"] == "refused"
    assert door.bridge.started == []


async def test_a_task_with_an_agent_never_goes_to_the_operators_agent(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    assert ok_json(await door.tool(TASK_PATH, {"request": "restart the GPU box"}))["status"] == "started"
    assert [name for name, _, _, _ in door.bridge.started] == ["north-star"]
    assert "Operator" not in door.secrets.endpoint_reads


async def test_an_operator_task_uses_the_same_system_message_and_session_key_shape_as_any_agent(caplog):
    seen: list[dict] = []

    async def gateway(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        chunk = json.dumps({"choices": [{"delta": {"content": "Juniper handles media."}}]})
        return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")

    secrets = FakeSecrets()
    door = Door(bridge=AgentBridge(secrets, client=httpx.AsyncClient(transport=httpx.MockTransport(gateway))))
    await door.call_in(SAM, SAM_PIN)
    with caplog.at_level(logging.INFO, logger="switchboard_sdk.voice.eleven"):
        assert ok_json(await door.tool(TASK_PATH, {"request": "who handles media"}))["status"] == "started"
        assert ok_json(await door.tool(CHECK_PATH, {"wait_seconds": 2})) == {
            "status": "done", "result": "Juniper handles media."}
        await door.settle()

    reference: list[dict] = []

    async def reference_gateway(request: httpx.Request) -> httpx.Response:
        reference.append(json.loads(request.content))
        return httpx.Response(200, text="data: [DONE]\n\n")

    plain = AgentBridge(secrets, client=httpx.AsyncClient(transport=httpx.MockTransport(reference_gateway)))
    job = plain.start_job(_directory().operator(), "who handles media", SID, Tier.KNOWN)
    await plain.wait(job.id)
    assert seen == reference
    assert seen[0]["user"] == f"phone:{SID}:Operator:known"
    assert seen[0]["messages"][0]["role"] == "system" and "Caller tier: known." in seen[0]["messages"][0]["content"]
    assert seen[0]["messages"][1] == {"role": "user", "content": "who handles media"}
    lines = [r.getMessage() for r in caplog.records if "eleven task" in r.getMessage()]
    assert any("task start" in line and "agent=operator" in line and "outcome=started" in line for line in lines)
    assert any("task finish" in line and "agent=operator" in line and "outcome=done" in line for line in lines)
    assert not any("who handles media" in line or "Juniper handles" in line for line in lines)


async def test_task_is_refused_when_the_tier_may_not_reach_the_agent(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "vault"
    body = ok_json(await door.tool(TASK_PATH, {"request": "read me the secrets", "tier": "admin"}))
    assert body == {"status": "refused", "reason": "You are not permitted to reach vault."}
    assert door.bridge.started == []


async def test_task_needs_a_request(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    for request in (None, "", "   ", 5, ["x"]):
        assert ok_json(await door.tool(TASK_PATH, {"request": request}))["status"] == "refused"
    assert door.bridge.started == []


async def test_task_starts_a_job_for_the_current_agent_at_the_calls_tier(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    body = ok_json(await door.tool(TASK_PATH, {
        "request": "  restart the GPU box  ", "agent": "vault", "target": "vault", "tier": "admin", "call_sid": "CAother",
    }))
    assert body == {"status": "started"}
    assert door.bridge.started == [("north-star", "restart the GPU box", SID, Tier.KNOWN)]


async def test_a_second_task_while_one_is_running_is_busy(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    assert ok_json(await door.tool(TASK_PATH, {"request": "first"}))["status"] == "started"
    body = ok_json(await door.tool(TASK_PATH, {"request": "second"}))
    assert body["status"] == "busy" and body["detail"]
    assert len(door.bridge.started) == 1
    door.bridge.finish("done with the first")
    assert ok_json(await door.tool(TASK_PATH, {"request": "third"}))["status"] == "started"
    assert [text for _, text, _, _ in door.bridge.started] == ["first", "third"]


async def test_task_uses_the_same_system_message_and_session_key_as_the_turns_flow():
    seen: list[dict] = []
    release = asyncio.Event()

    async def gateway(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        await release.wait()
        chunk = json.dumps({"choices": [{"delta": {"content": "All done."}}]})
        return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")

    secrets = FakeSecrets()
    bridge = AgentBridge(secrets, client=httpx.AsyncClient(transport=httpx.MockTransport(gateway)))
    door = Door(bridge=bridge)
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"

    assert ok_json(await door.tool(TASK_PATH, {"request": "restart the GPU box"}))["status"] == "started"
    # the wait ending must not end the job
    assert ok_json(await door.tool(CHECK_PATH, {"wait_seconds": 0.02}))["status"] == "running"
    release.set()
    assert ok_json(await door.tool(CHECK_PATH, {"wait_seconds": 2})) == {"status": "done", "result": "All done."}

    # exactly what AgentBridge.start_job sends for a turns call by the same caller to the same agent
    reference: list[dict] = []

    async def reference_gateway(request: httpx.Request) -> httpx.Response:
        reference.append(json.loads(request.content))
        return httpx.Response(200, text="data: [DONE]\n\n")

    turns_bridge = AgentBridge(secrets, client=httpx.AsyncClient(transport=httpx.MockTransport(reference_gateway)))
    job = turns_bridge.start_job(_directory().agent_by_name("north-star"), "restart the GPU box", SID, Tier.KNOWN)
    await turns_bridge.wait(job.id)
    assert seen == reference
    assert seen[0]["user"] == f"phone:{SID}:north-star:known"
    assert seen[0]["messages"][0]["role"] == "system" and "Caller tier: known." in seen[0]["messages"][0]["content"]
    assert seen[0]["messages"][1] == {"role": "user", "content": "restart the GPU box"}


# --- task/check -----------------------------------------------------------------------


async def test_check_with_no_job_is_none(door):
    await door.call_in(SAM, SAM_PIN)
    assert ok_json(await door.tool(CHECK_PATH)) == {"status": "none"}


async def test_check_reports_running_with_whole_elapsed_seconds(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    await door.tool(TASK_PATH, {"request": "go"})
    body = ok_json(await door.tool(CHECK_PATH, {"wait_seconds": 0.02}))
    assert body == {"status": "running", "elapsed_seconds": 0}
    assert isinstance(body["elapsed_seconds"], int)


async def test_check_returns_as_soon_as_the_job_finishes(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    await door.tool(TASK_PATH, {"request": "go"})
    asyncio.get_running_loop().call_later(0.03, door.bridge.finish, "The **GPU** box is back.\n\n- all good")
    started = time.monotonic()
    body = ok_json(await door.tool(CHECK_PATH, {"wait_seconds": 5}))
    assert time.monotonic() - started < 2
    assert body == {"status": "done", "result": "The GPU box is back. all good."}


async def test_a_finished_result_stays_retrievable(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    await door.tool(TASK_PATH, {"request": "go"})
    door.bridge.finish("It is done.")
    first = ok_json(await door.tool(CHECK_PATH))
    assert first == {"status": "done", "result": "It is done."}
    assert ok_json(await door.tool(CHECK_PATH)) == first
    # also after the caller has gone back to the operator
    door.state().agent = None
    assert ok_json(await door.tool(CHECK_PATH)) == first


@pytest.mark.parametrize("status,error", [("failed", "ConnectError: http://agent.test:8080 refused"), ("timeout", None)])
async def test_check_reports_a_failed_job_without_the_reason(door, status, error):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    await door.tool(TASK_PATH, {"request": "go"})
    door.bridge.finish("half an ans", status=status, error=error)
    body = ok_json(await door.tool(CHECK_PATH))
    assert body == {"status": "failed", "detail": "the agent did not answer"}


async def test_check_says_so_when_the_agent_had_nothing_to_say(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    await door.tool(TASK_PATH, {"request": "go"})
    door.bridge.finish("")
    body = ok_json(await door.tool(CHECK_PATH))
    assert body["status"] == "done" and body["result"]


async def test_a_long_result_is_cut_at_a_sentence_and_says_it_was_shortened(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    await door.tool(TASK_PATH, {"request": "go"})
    sentences = [f"Sentence number {i} is here." for i in range(200)]
    door.bridge.finish(" ".join(sentences))
    result = ok_json(await door.tool(CHECK_PATH))["result"]
    assert RESULT_LIMIT == 1500 and len(result) <= RESULT_LIMIT
    assert "shortened" in result
    assert result.startswith("Sentence number 0 is here.")
    body = result[: result.rindex("is here.") + len("is here.")]
    assert body == " ".join(sentences[: body.count("is here.")])  # whole sentences only
    assert len(body) > 1300


async def test_a_result_of_exactly_the_limit_is_not_touched(door):
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    await door.tool(TASK_PATH, {"request": "go"})
    text = ("word " * 400)[: RESULT_LIMIT - 1] + "."
    door.bridge.finish(text)
    assert ok_json(await door.tool(CHECK_PATH))["result"] == text


async def test_the_wait_is_capped():
    door = Door(max_wait=0.05, default_wait=0.03)
    await door.call_in(SAM, SAM_PIN)
    door.state().agent = "north-star"
    await door.tool(TASK_PATH, {"request": "go"})
    for body in ({"wait_seconds": 9999}, {"wait_seconds": 1e12}, {}):
        started = time.monotonic()
        assert ok_json(await door.tool(CHECK_PATH, body))["status"] == "running"
        assert time.monotonic() - started < 1


def test_wait_seconds_defaults_to_fifteen_and_is_capped_at_twenty():
    options = ElevenOptions(config=CONFIG)
    assert (options.default_wait, options.max_wait) == (15.0, 20.0)
    assert wait_seconds({}, 15.0, 20.0) == 15.0
    assert wait_seconds({"wait_seconds": 5}, 15.0, 20.0) == 5.0
    assert wait_seconds({"wait_seconds": 2.5}, 15.0, 20.0) == 2.5
    assert wait_seconds({"wait_seconds": 9999}, 15.0, 20.0) == 20.0
    assert wait_seconds({"wait_seconds": float("inf")}, 15.0, 20.0) == 20.0
    assert wait_seconds({"wait_seconds": -3}, 15.0, 20.0) == 0.0
    for odd in ("7", None, True, [], float("nan")):
        assert wait_seconds({"wait_seconds": odd}, 15.0, 20.0) == 15.0


async def test_check_reads_the_calls_own_job_only(door):
    await door.call_in(SAM, SAM_PIN, sid="CAone")
    await door.call_in(ALEX, ALEX_PIN, sid="CAtwo")
    door.state("CAone").agent = "north-star"
    await door.tool(TASK_PATH, {"request": "go"}, sid="CAone")
    door.bridge.finish("For the first caller only.")
    assert ok_json(await door.tool(CHECK_PATH, sid="CAtwo")) == {"status": "none"}
    assert ok_json(await door.tool(CHECK_PATH, sid="CAone"))["status"] == "done"


# --- logs -----------------------------------------------------------------------------


async def test_one_log_line_per_event_and_nothing_secret_in_any_of_them(door, caplog):
    request_text = "please rotate the frobnicator quietly"
    result_text = "The frobnicator has been rotated seventeen times."
    with caplog.at_level(logging.DEBUG):
        await door.call_in(SAM, SAM_PIN)
        first_token = door.state().eleven_token
        await door.tool(CONNECT_PATH, {"target": "north"})
        await door.settle()
        await door.post(RESUME_PATH, From=SAM, To=LINE)
        second_token = door.state().eleven_token
        await door.tool(TASK_PATH, {"request": request_text})
        await door.tool(CHECK_PATH, {"wait_seconds": 0.01})
        door.bridge.finish(result_text)
        await door.tool(CHECK_PATH)
        await door.settle()
        await door.tool(CHECK_PATH, secret="wrong-secret-guess")
        await door.tool(CHECK_PATH, token="wrong-token-guess")

    messages = [r.getMessage() for r in caplog.records if r.name.startswith("switchboard")]
    everything = "\n".join(r.getMessage() for r in caplog.records) + caplog.text
    for secret in (
        API_KEY, TOOL_SECRET, TWILIO_REST_TOKEN, AUTH_TOKEN, first_token, second_token, SAM_PIN,
        SAM, LINE, SAM.lstrip("+"), LINE.lstrip("+"), request_text, "frobnicator", result_text,
        "wrong-secret-guess", "wrong-token-guess",
    ):
        assert secret not in everything, secret

    def lines(marker):
        return [m for m in messages if marker in m]

    hand_offs = lines("eleven hand-off")
    assert len(hand_offs) == 2
    assert "agent=operator" in hand_offs[0] and "agent=north-star" in hand_offs[1]
    assert all("tier=known" in line and "outcome=ok" in line and "duration=" in line for line in hand_offs)
    (connect,) = lines("eleven connect")
    assert "agent=north-star" in connect and "tier=known" in connect and "outcome=connecting" in connect
    (start,) = lines("eleven task start")
    assert "agent=north-star" in start and "tier=known" in start
    (finish,) = lines("eleven task finish")
    assert "agent=north-star" in finish and "tier=known" in finish and "outcome=done" in finish and "duration=" in finish


async def test_refusals_are_logged_with_their_outcome(door, caplog):
    await door.call_in(SAM, SAM_PIN)
    with caplog.at_level(logging.INFO):
        await door.tool(CONNECT_PATH, {"target": "vault"})
    assert any("eleven connect" in r.getMessage() and "outcome=refused" in r.getMessage() for r in caplog.records)


# --- other modes ----------------------------------------------------------------------


def test_turns_mode_has_no_eleven_routes():
    app = create_front_door(
        auth_token=AUTH_TOKEN, public_url=PUBLIC_URL, stream_url=STREAM_URL, directory=_directory(),
        secrets=FakeSecrets(), verifier=TotpVerifier(), lockout=Lockout(), registry=CallRegistry(),
        mode="turns", bridge=FakeBridge(),
    )
    paths = {route.path for route in app.routes}
    assert not any(path.startswith("/twilio/eleven") for path in paths)


def test_every_eleven_path_is_under_the_public_prefix():
    for path in (RESUME_PATH, CONNECT_PATH, TASK_PATH, CHECK_PATH, CALLBACK_TOOL_PATH, RESULT_REQUEST_PATH,
                 RESULT_STATUS_PATH, RESULT_MISSED_PATH):
        assert path.startswith("/twilio/eleven/")
    # the routine's three calls come through the public proxy, which forwards /twilio/ only
    assert (CALLBACK_TOOL_PATH, RESULT_REQUEST_PATH, RESULT_STATUS_PATH, RESULT_MISSED_PATH) == (
        "/twilio/eleven/task/callback", "/twilio/eleven/callback/request", "/twilio/eleven/callback/status",
        "/twilio/eleven/callback/missed",
    )
    assert (CONNECT_PATH, TASK_PATH, CHECK_PATH) == (
        "/twilio/eleven/connect", "/twilio/eleven/task", "/twilio/eleven/task/check",
    )


# --- hang-up --------------------------------------------------------------------------


async def test_a_finished_call_loses_its_token_and_state(door):
    await door.call_in(SAM, SAM_PIN)
    token = door.state().eleven_token

    response = await door.post("/twilio/status", From=SAM, To=LINE, CallStatus="completed")

    assert response.status_code == 204
    assert door.state() is None and door.registry.by_token(token) is None
    assert (await door.tool(CHECK_PATH, token=token)).status_code == 403


async def test_a_call_still_in_progress_keeps_its_token(door):
    await door.call_in(SAM, SAM_PIN)
    token = door.state().eleven_token

    await door.post("/twilio/status", From=SAM, To=LINE, CallStatus="in-progress")

    assert door.registry.by_token(token) is door.state()


async def test_an_unsigned_status_callback_ends_nothing(door):
    await door.call_in(SAM, SAM_PIN)

    response = await door.post("/twilio/status", signature="forged", From=SAM, To=LINE, CallStatus="completed")

    assert response.status_code == 403 and door.state() is not None


# --- calls the switchboard places -----------------------------------------------------


async def test_a_call_placed_to_a_person_treats_them_as_the_caller(door):
    await door.post(VOICE, From=LINE, To=SAM, Direction="outbound-api")
    response = await door.post(AUTH, From=LINE, To=SAM, Direction="outbound-api", Digits=SAM_PIN)

    assert response.text == EL_TWIML
    body = json.loads(door.outside.registers[-1].content)
    assert body["from_number"] == SAM and body["to_number"] == LINE
    assert door.state().person.username == "sam.sample"


# --- call-backs -----------------------------------------------------------------------


def _dialler(door):
    async def place_call(number):
        door.dialled.append(number)
        return "CAback%d" % len(door.dialled)
    return place_call


def hangs_up(response) -> bool:
    return ET.fromstring(response.text).find("Hangup") is not None


async def ring_back(door, sid="CAback1", number=ALEX):
    return await door.post(VOICE, sid, From=LINE, To=number, Direction="outbound-api")


async def press(door, sid="CAback1", number=ALEX, **more):
    return await door.post("/twilio/callback", sid, From=LINE, To=number, Direction="outbound-api", **more)


async def pin_then_wait(door, sid=SID):
    response = await door.call_in(ALEX, ALEX_PIN, sid=sid)
    await door.settle()
    return response


async def test_an_admins_pin_gets_a_call_back_instead_of_a_known_session():
    door = Door(place_call=_dialler)
    response = await pin_then_wait(door)

    assert hangs_up(response) and "call you" in spoken(response)
    assert door.dialled == [ALEX] and door.outside.registers == []


async def test_answering_the_call_back_and_pressing_a_key_is_admin():
    door = Door(place_call=_dialler)
    await pin_then_wait(door)
    assert "calling you back" in spoken(await ring_back(door))

    response = await press(door, Digits="1")

    assert response.text == EL_TWIML and door.state("CAback1").tier == Tier.ADMIN
    variables = json.loads(door.outside.registers[-1].content)["conversation_initiation_client_data"]["dynamic_variables"]
    assert variables["caller_tier"] == "admin"


async def test_a_call_back_counts_once_and_only_for_a_while():
    door = Door(place_call=_dialler)
    await pin_then_wait(door)
    door.now += 121
    assert "calling you back" not in spoken(await ring_back(door))
    assert hangs_up(await press(door, Digits="1")) and door.state("CAback1").tier < Tier.ADMIN

    door.now = T0
    await pin_then_wait(door, sid="CAagain")  # places CAback2
    await ring_back(door, "CAback2")
    assert (await press(door, "CAback2", Digits="1")).text == EL_TWIML
    await ring_back(door, "CAback2")
    assert hangs_up(await press(door, "CAback2", Digits="1"))


async def test_only_the_call_the_switchboard_placed_counts():
    door = Door(place_call=_dialler)
    await pin_then_wait(door)

    # another outbound call to the same person, not the one placed for this PIN
    other = await ring_back(door, "CAother")
    assert "calling you back" not in spoken(other)
    assert hangs_up(await press(door, "CAother", Digits="1")) and door.state("CAother").tier < Tier.ADMIN
    # the placed SID but claiming a different number
    await ring_back(door, "CAback1", number=SAM)
    assert hangs_up(await press(door, "CAback1", number=SAM, Digits="1"))


async def test_the_call_back_route_gives_nothing_without_a_pin_first_or_on_an_inbound_call():
    door = Door(place_call=_dialler)
    await ring_back(door, "CAcold")
    assert hangs_up(await press(door, "CAcold", Digits="1")) and not door.state("CAcold").authenticated

    await pin_then_wait(door, sid="CApin")
    await door.post(VOICE, "CAback1", From=ALEX, To=LINE)  # inbound call reusing the SID is still inbound
    forged = await door.post("/twilio/callback", "CAback1", From=ALEX, To=LINE, Digits="1")
    assert hangs_up(forged) and door.state("CAback1").tier < Tier.ADMIN
    unsigned = await door.post("/twilio/callback", "CAback1", signature="forged", From=ALEX, To=LINE, Digits="1")
    assert unsigned.status_code == 403


async def test_no_key_on_the_call_back_hangs_up():
    door = Door(place_call=_dialler)
    await pin_then_wait(door)
    await ring_back(door)
    assert hangs_up(await press(door)) and not door.state("CAback1").authenticated


async def test_a_known_person_is_not_called_back():
    door = Door(place_call=_dialler)
    response = await door.call_in(SAM, SAM_PIN)
    assert response.text == EL_TWIML and door.dialled == []


async def test_a_pin_alone_on_an_outbound_call_is_not_admin(door):
    await door.post(VOICE, From=LINE, To=ALEX, Direction="outbound-api")
    await door.post(AUTH, From=LINE, To=ALEX, Direction="outbound-api", Digits=ALEX_PIN)
    assert door.state().tier == Tier.KNOWN


# ---------------------------------------------------------------- call-back without a PIN

async def test_without_the_pin_an_admins_number_is_rung_straight_back():
    door = Door(place_call=_dialler, callback_pin=False)
    response = await door.post(VOICE, SID, From=ALEX, To=LINE)
    await door.settle()

    assert hangs_up(response) and "call you" in spoken(response) and "PIN" not in spoken(response)
    assert door.dialled == [ALEX] and door.outside.registers == []
    await ring_back(door)
    answered = await press(door, Digits="1")
    assert answered.text == EL_TWIML and door.state("CAback1").tier == Tier.ADMIN


async def test_without_the_pin_the_inbound_call_itself_earns_nothing():
    door = Door(place_call=_dialler, callback_pin=False)
    await door.post(VOICE, SID, From=ALEX, To=LINE)
    await door.settle()

    assert door.state(SID).tier < Tier.ADMIN and not door.state(SID).authenticated
    forged = await door.post("/twilio/callback", SID, From=ALEX, To=LINE, Digits="1")
    assert hangs_up(forged)


async def test_pin_free_rings_are_limited_per_person():
    door = Door(place_call=_dialler, callback_pin=False)
    for n in range(6):
        await door.post(VOICE, f"CAin{n:030d}", From=ALEX, To=LINE)
        await door.settle()

    assert len(door.dialled) == 4  # the fifth and sixth forged calls ring nobody
