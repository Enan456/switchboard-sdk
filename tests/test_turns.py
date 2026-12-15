"""The turn-based call loop and the PIN / code step in front of it. No network, only fake secrets."""
import asyncio
import base64
import json
import logging
import xml.etree.ElementTree as ET

import httpx
import pytest
from fastapi.testclient import TestClient

from switchboard_sdk.agents.bridge import AgentBridge, BridgeDenied, Job
from switchboard_sdk.directory import Directory
from switchboard_sdk.telephony.frontdoor import CallRegistry, create_front_door
from switchboard_sdk.auth.lockout import Lockout
from switchboard_sdk.auth.pin import hash_pin
from switchboard_sdk.secrets import AgentEndpoint
from switchboard_sdk.auth.tiers import Tier
from switchboard_sdk.auth.totp import TotpVerifier, totp_code
from switchboard_sdk.telephony.turns import VOICES, match_agent, speakable, voice_for
from switchboard_sdk.telephony.signature import compute_signature

AUTH_TOKEN = "fake-twilio-auth-token"
PUBLIC_URL = "https://voice.example.test"
STREAM_URL = "wss://voice.example.test/twilio/stream"
VOICE, AUTH, TOTP = "/twilio/voice", "/twilio/auth", "/twilio/totp"
OPERATOR, ROUTE, TURN, SAID, WAIT = (
    "/twilio/operator", "/twilio/route", "/twilio/turn", "/twilio/said", "/twilio/wait",
)
TURN_ROUTES = [OPERATOR, ROUTE, TURN, SAID, WAIT]

ALEX = "+15550100001"    # admin, PIN and TOTP
SAM = "+15550100002"     # known, PIN
RILEY = "+15550100003"   # known, no PIN
CASEY = "+15550100004"   # admin, TOTP, no PIN
STRANGER = "+15550100099"

ALEX_PIN = "4826"        # fake
SAM_PIN = "40404"        # fake
FAKE_SECRET = base64.b32encode(b"fake-totp-seed-00001").decode()
CASEY_SECRET = base64.b32encode(b"fake-totp-seed-00002").decode()
T0 = 1_700_000_000.0
FAST = 1000  # PBKDF2 iterations, for test speed only


def _agent(name, ext, known_ok, capabilities, aliases=()):
    return {
        "name": name, "extension": ext, "voice_id": f"voice-{ext}", "persona": "", "chat_username": name,
        "known_tier_allowed": known_ok, "capabilities": capabilities, "aliases": list(aliases),
    }


def _directory() -> Directory:
    return Directory.from_dict({
        "agents": [
            _agent("Operator", "0", True, "Connects calls.", ["switchboard"]),
            _agent("north-star", "101", True, "Runs the **GPU** box.", ["north"]),
            _agent("vault", "102", False, "Keeps secrets."),
            _agent("finder", "103", True, "Looks things up."),
        ],
        "people": [
            {"username": "alex.example", "display_name": "Alex", "phone": ALEX, "tier": "admin",
             "pin_hash": hash_pin(ALEX_PIN, iterations=FAST)},
            {"username": "sam.sample", "display_name": "Sam", "phone": SAM, "tier": "known",
             "pin_hash": hash_pin(SAM_PIN, iterations=FAST)},
            {"username": "riley.sample", "display_name": "Riley", "phone": RILEY, "tier": "known"},
            {"username": "casey.sample", "display_name": "Casey", "phone": CASEY, "tier": "admin"},
        ],
    })


class FakeSecrets:
    def __init__(self):
        self.totp = {"alex.example": FAKE_SECRET, "casey.sample": CASEY_SECRET}

    async def agent_endpoint(self, agent):
        return AgentEndpoint(url="http://agent.test:8080", gateway_token="fake-gateway-token")

    async def totp_secret(self, username):
        return self.totp.get(username)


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


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


class Door:
    def __init__(self, mode="turns", bridge=None, **kwargs):
        self.secrets = FakeSecrets()
        self.clock = Clock()
        self.registry = CallRegistry()
        self.lockout = Lockout()
        self.bridge = bridge if bridge is not None else FakeBridge()
        self.directory = _directory()
        self.bodies: list[str] = []
        kwargs.setdefault("wait_slice", 0.02)
        self.app = create_front_door(
            auth_token=AUTH_TOKEN, public_url=PUBLIC_URL, stream_url=STREAM_URL, directory=self.directory,
            secrets=self.secrets, verifier=TotpVerifier(), lockout=self.lockout, registry=self.registry,
            clock=self.clock, mode=mode, bridge=self.bridge if mode == "turns" else None, **kwargs,
        )
        self.client = TestClient(self.app)

    def post(self, path, sid="CAfake01", signature="auto", **params):
        params = {"CallSid": sid, **params}
        headers = {}
        if signature == "auto":
            signature = compute_signature(AUTH_TOKEN, PUBLIC_URL + path, params)
        if signature is not None:
            headers["X-Twilio-Signature"] = signature
        response = self.client.post(path, data=params, headers=headers)
        self.bodies.append(response.text)
        return response

    def tier(self, sid="CAfake01"):
        return self.registry.get(sid).tier

    def state(self, sid="CAfake01"):
        return self.registry.get(sid)

    def code(self, secret=FAKE_SECRET):
        return totp_code(secret, self.clock.now)

    def spoken_code(self, secret=FAKE_SECRET):
        words = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
        return " ".join(words[int(d)] for d in self.code(secret))

    def call_in(self, number=RILEY, sid="CAfake01", pin=None):
        """Ring in and reach the operator, giving the PIN by keypad if there is one."""
        self.post(VOICE, sid, From=number)
        if pin is not None:
            self.post(AUTH, sid, From=number, Digits=pin)
        return self.post(OPERATOR, sid, From=number)

    def connect(self, number=RILEY, sid="CAfake01", pin=None, extension="101"):
        self.call_in(number, sid, pin)
        self.post(ROUTE, sid, Digits=extension)
        return self.post(TURN, sid)


@pytest.fixture
def door():
    return Door()


def root_of(response) -> ET.Element:
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "application/xml"
    root = ET.fromstring(response.text)
    assert root.tag == "Response"
    lowered = response.text.lower()
    for tier in Tier:
        assert tier.name.lower() not in lowered  # the tier never travels in TwiML
    return root


def tags(response):
    return [e.tag for e in root_of(response).iter()][1:]


def spoken(response) -> str:
    return " ".join(e.text for e in root_of(response).iter("Say"))


def redirect_of(response) -> str | None:
    found = root_of(response).findall("Redirect")
    assert len(found) <= 1
    if not found:
        return None
    assert found[0].attrib.get("method", "POST") == "POST"
    assert found[0].text.startswith(PUBLIC_URL)
    return found[0].text[len(PUBLIC_URL):]


def gather_of(response) -> ET.Element:
    (gather,) = root_of(response).findall("Gather")
    return gather


def assert_auth_prompt(response, falls_to=OPERATOR):
    gather = gather_of(response)
    assert gather.attrib["input"] == "dtmf speech"
    assert gather.attrib["finishOnKey"] == "#"
    assert gather.attrib["speechTimeout"] == "auto"
    assert gather.attrib["action"] == PUBLIC_URL + AUTH
    assert "nine" in gather.attrib["hints"]
    assert redirect_of(response) == falls_to


def assert_refused(response):
    assert tags(response) == ["Say", "Hangup"]


def assert_operator_prompt(response):
    gather = gather_of(response)
    assert set(gather.attrib["input"].split()) == {"speech", "dtmf"}
    assert gather.attrib["finishOnKey"] == "#"
    assert gather.attrib["action"] == PUBLIC_URL + ROUTE
    assert all(s.attrib["voice"] == VOICES[0] for s in gather.iter("Say"))
    assert redirect_of(response) == ROUTE


def assert_turn_prompt(response):
    gather = gather_of(response)
    assert set(gather.attrib["input"].split()) == {"speech", "dtmf"}
    assert gather.attrib["speechTimeout"] == "auto"
    assert gather.attrib["action"] == PUBLIC_URL + SAID
    assert redirect_of(response) == SAID


# --- setup ----------------------------------------------------------------------------


def test_turns_mode_needs_a_bridge():
    with pytest.raises(ValueError):
        create_front_door(
            auth_token=AUTH_TOKEN, public_url=PUBLIC_URL, stream_url=STREAM_URL, directory=_directory(),
            secrets=FakeSecrets(), verifier=TotpVerifier(), lockout=Lockout(), registry=CallRegistry(),
            mode="turns",
        )


def test_unknown_mode_and_bad_pin_tier_are_refused():
    common = dict(
        auth_token=AUTH_TOKEN, public_url=PUBLIC_URL, stream_url=STREAM_URL, directory=_directory(),
        secrets=FakeSecrets(), verifier=TotpVerifier(), lockout=Lockout(), registry=CallRegistry(),
    )
    with pytest.raises(ValueError):
        create_front_door(**common, mode="conference")
    with pytest.raises(ValueError):
        create_front_door(**common, pin_tier=Tier.ANONYMOUS)


def test_stream_mode_is_the_default_and_has_no_turn_routes():
    door = Door(mode="stream")
    response = door.post(VOICE, From=RILEY)
    assert tags(response) == ["Connect", "Stream", "Parameter"]
    for path in TURN_ROUTES:
        assert door.post(path).status_code == 404


@pytest.mark.parametrize("path", TURN_ROUTES)
def test_turn_routes_check_the_signature(door, path):
    door.call_in(RILEY)
    params = {"CallSid": "CAfake01", "From": RILEY, "Digits": "101", "SpeechResult": "finder"}
    assert door.post(path, signature=None, **params).status_code == 403
    assert door.post(path, signature="AAAA", **params).status_code == 403
    other = compute_signature(AUTH_TOKEN, PUBLIC_URL + VOICE, params)
    assert door.post(path, signature=other, **params).status_code == 403
    assert door.state().agent is None
    assert door.bridge.started == []
    assert door.client.post(path, data={"From": RILEY}, headers={
        "X-Twilio-Signature": compute_signature(AUTH_TOKEN, PUBLIC_URL + path, {"From": RILEY}),
    }).status_code == 400


# --- the PIN / code step --------------------------------------------------------------


def test_pin_holder_is_prompted_and_is_nobody_until_the_pin_is_given(door):
    assert_auth_prompt(door.post(VOICE, From=SAM))
    assert door.tier() is Tier.ANONYMOUS
    assert door.state().person.username == "sam.sample"


def test_pin_by_keypad(door):
    door.post(VOICE, From=SAM)
    response = door.post(AUTH, From=SAM, Digits=SAM_PIN)
    assert tags(response) == ["Redirect"] and redirect_of(response) == OPERATOR
    assert door.tier() is Tier.KNOWN
    assert_operator_prompt(door.post(OPERATOR, From=SAM))


@pytest.mark.parametrize("speech", ["4 0 4 0 4", "40404.", "four oh four zero four", "Four, zero, for, oh, four."])
def test_pin_by_speech(door, speech):
    door.post(VOICE, From=SAM)
    assert redirect_of(door.post(AUTH, From=SAM, SpeechResult=speech)) == OPERATOR
    assert door.tier() is Tier.KNOWN


def test_pin_by_speech_with_double(door):
    door.post(VOICE, From=ALEX)
    assert redirect_of(door.post(AUTH, From=ALEX, SpeechResult="four eight two six")) == OPERATOR
    assert door.tier() is Tier.KNOWN  # an admin's PIN gives the PIN tier, not admin


def test_keypad_digits_win_over_speech(door):
    door.post(VOICE, From=SAM)
    door.post(AUTH, From=SAM, Digits="0000", SpeechResult="four oh four zero four")
    assert door.tier() is Tier.ANONYMOUS


def test_totp_by_keypad_and_by_speech_give_admin(door):
    door.post(VOICE, "CAcall1", From=ALEX)
    assert redirect_of(door.post(AUTH, "CAcall1", From=ALEX, Digits=door.code())) == OPERATOR
    assert door.tier("CAcall1") is Tier.ADMIN
    door.clock.now += 30
    door.post(VOICE, "CAcall2", From=ALEX)
    assert redirect_of(door.post(AUTH, "CAcall2", From=ALEX, SpeechResult=door.spoken_code())) == OPERATOR
    assert door.tier("CAcall2") is Tier.ADMIN


def test_totp_route_is_an_alias_of_auth(door):
    door.post(VOICE, From=SAM)
    assert redirect_of(door.post(TOTP, From=SAM, Digits=SAM_PIN)) == OPERATOR
    assert door.tier() is Tier.KNOWN


def test_admin_code_does_not_work_for_a_known_person_even_with_a_secret_on_file(door):
    door.secrets.totp["sam.sample"] = FAKE_SECRET
    door.post(VOICE, From=SAM)
    assert_auth_prompt(door.post(AUTH, From=SAM, Digits=door.code()))
    assert door.tier() is Tier.ANONYMOUS


def test_pin_tier_is_configurable_but_never_above_the_persons_maximum():
    door = Door(pin_tier=Tier.ADMIN)
    door.post(VOICE, "CAalex", From=ALEX)
    door.post(AUTH, "CAalex", From=ALEX, Digits=ALEX_PIN)
    assert door.tier("CAalex") is Tier.ADMIN
    door.post(VOICE, "CAsam", From=SAM)
    door.post(AUTH, "CAsam", From=SAM, Digits=SAM_PIN)
    assert door.tier("CAsam") is Tier.KNOWN


def test_someone_elses_pin_does_not_work(door):
    door.post(VOICE, From=SAM)
    assert_auth_prompt(door.post(AUTH, From=SAM, Digits=ALEX_PIN))
    assert door.tier() is Tier.ANONYMOUS


def test_wrong_pin_three_times_ends_anonymous_and_the_operator_refuses(door):
    door.post(VOICE, From=SAM)
    assert_auth_prompt(door.post(AUTH, From=SAM, Digits="0000"))
    assert_auth_prompt(door.post(AUTH, From=SAM, SpeechResult="one two three four"))
    final = door.post(AUTH, From=SAM, Digits="1111")
    assert tags(final) == ["Redirect"] and redirect_of(final) == OPERATOR
    # The call is spent: the right PIN now changes nothing.
    assert tags(door.post(AUTH, From=SAM, Digits=SAM_PIN)) == ["Redirect"]
    assert door.tier() is Tier.ANONYMOUS
    assert_refused(door.post(OPERATOR, From=SAM))


def test_unintelligible_speech_counts_as_a_failure(door):
    door.post(VOICE, From=SAM)
    assert_auth_prompt(door.post(AUTH, From=SAM, SpeechResult="let me in please"))
    assert door.tier() is Tier.ANONYMOUS
    door.post(AUTH, From=SAM, SpeechResult="open up")
    door.post(AUTH, From=SAM, SpeechResult="")
    assert not door.lockout.allowed("user:sam.sample", "CAfake01", door.clock.now)


def test_pin_holder_who_says_nothing_ends_anonymous_and_is_refused(door):
    response = door.post(VOICE, From=SAM)
    # No input: Twilio follows the Redirect after the Gather; /twilio/auth is never called.
    assert redirect_of(response) == OPERATOR
    assert_refused(door.post(OPERATOR, From=SAM))
    assert door.tier() is Tier.ANONYMOUS
    assert door.lockout.allowed("user:sam.sample", "CAfake01", door.clock.now)


def test_registered_number_without_a_pin_keeps_known_and_is_not_prompted(door):
    response = door.post(VOICE, From=RILEY)
    assert tags(response) == ["Redirect"] and redirect_of(response) == OPERATOR
    assert door.tier() is Tier.KNOWN
    assert_operator_prompt(door.post(OPERATOR, From=RILEY))


def test_admin_without_a_pin_keeps_known_on_a_wrong_code_and_admin_on_the_right_one(door):
    assert_auth_prompt(door.post(VOICE, From=CASEY))
    assert door.tier() is Tier.KNOWN
    assert_auth_prompt(door.post(AUTH, From=CASEY, Digits="000000"))
    assert door.tier() is Tier.KNOWN
    door.post(AUTH, From=CASEY, SpeechResult=door.spoken_code(CASEY_SECRET))
    assert door.tier() is Tier.ADMIN


def test_pin_failures_lock_the_number_across_calls_and_the_lock_is_not_prompted(door):
    for i, sid in enumerate(["CAcall1", "CAcall1", "CAcall1", "CAcall2", "CAcall2"]):
        door.post(VOICE, sid, From=SAM) if i in (0, 3) else None
        door.post(AUTH, sid, From=SAM, Digits="0000")
    assert door.lockout.locked_until("user:sam.sample", door.clock.now) is not None
    door.clock.now += 60
    response = door.post(VOICE, "CAcall3", From=SAM)
    assert tags(response) == ["Redirect"]  # no prompt
    assert tags(door.post(AUTH, "CAcall3", From=SAM, Digits=SAM_PIN)) == ["Redirect"]
    assert door.tier("CAcall3") is Tier.ANONYMOUS
    assert_refused(door.post(OPERATOR, "CAcall3", From=SAM))
    door.clock.now += 86400
    door.post(VOICE, "CAcall4", From=SAM)
    door.post(AUTH, "CAcall4", From=SAM, Digits=SAM_PIN)
    assert door.tier("CAcall4") is Tier.KNOWN


def test_a_repeated_webhook_after_success_costs_nothing_and_cannot_lower_the_tier(door):
    door.post(VOICE, From=ALEX)
    door.post(AUTH, From=ALEX, Digits=door.code())
    assert door.tier() is Tier.ADMIN
    for _ in range(6):
        assert tags(door.post(AUTH, From=ALEX, Digits="0000")) == ["Redirect"]
    assert door.tier() is Tier.ADMIN
    assert door.lockout.allowed("user:alex.example", "CAother", door.clock.now)


def test_auth_from_a_different_number_cannot_borrow_an_identity(door):
    door.post(VOICE, From=STRANGER)
    door.post(AUTH, From=SAM, Digits=SAM_PIN)
    assert door.tier() is Tier.ANONYMOUS
    assert_refused(door.post(OPERATOR, From=SAM))


def test_pin_in_stream_mode_falls_through_to_the_stream():
    door = Door(mode="stream")
    response = door.post(VOICE, From=SAM)
    assert [c.tag for c in root_of(response)] == ["Gather", "Connect"]
    assert door.tier() is Tier.ANONYMOUS
    assert tags(door.post(AUTH, From=SAM, Digits=SAM_PIN)) == ["Connect", "Stream", "Parameter"]
    assert door.tier() is Tier.KNOWN


async def test_concurrent_wrong_pins_cannot_exceed_the_hourly_limit(monkeypatch):
    import switchboard_sdk.telephony.frontdoor as frontdoor

    door = Door()
    checks = []
    real = frontdoor.verify_pin

    def counting(pin_hash, candidate):
        checks.append(True)
        return real(pin_hash, candidate)

    monkeypatch.setattr(frontdoor, "verify_pin", counting)

    def signed(path, params):
        return {"X-Twilio-Signature": compute_signature(AUTH_TOKEN, PUBLIC_URL + path, params)}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=door.app), base_url=PUBLIC_URL) as client:
        sids = [f"CAfake-race-{i}" for i in range(12)]
        for sid in sids:
            params = {"CallSid": sid, "From": SAM}
            await client.post(VOICE, data=params, headers=signed(VOICE, params))

        async def guess(i, sid):
            params = {"CallSid": sid, "From": SAM, "Digits": f"{i:04d}"}
            return await client.post(AUTH, data=params, headers=signed(AUTH, params))

        await asyncio.gather(*(guess(i, sid) for i, sid in enumerate(sids)))

    assert len(checks) == 5
    assert door.lockout.locked_until("user:sam.sample", door.clock.now) is not None
    assert all(door.tier(sid) is Tier.ANONYMOUS for sid in sids)


# --- operator -------------------------------------------------------------------------


@pytest.mark.parametrize("number", ["anonymous", STRANGER, ""])
def test_anonymous_caller_is_refused_by_the_operator(door, number):
    response = door.post(VOICE, From=number)
    assert tags(response) == ["Redirect"] and redirect_of(response) == OPERATOR
    assert_refused(door.post(OPERATOR, From=number))
    # ...and cannot skip the operator by posting at the later steps.
    for path in (ROUTE, TURN, SAID, WAIT):
        response = door.post(path, From=number, Digits="101", SpeechResult="finder")
        assert tags(response) == ["Redirect"] and redirect_of(response) == OPERATOR
    assert door.bridge.started == []
    assert door.state().agent is None


@pytest.mark.parametrize("path", TURN_ROUTES)
def test_unknown_call_sid_is_a_fresh_anonymous_call_even_from_a_registered_number(door, path):
    response = door.post(path, "CAnever-seen", From=RILEY, Digits="101", SpeechResult="finder")
    if path == OPERATOR:
        assert_refused(response)
    else:
        assert redirect_of(response) == OPERATOR
    assert door.tier("CAnever-seen") is Tier.ANONYMOUS
    assert door.bridge.started == []


def test_operator_silence_twice_says_goodbye_and_hangs_up(door):
    assert_operator_prompt(door.call_in(RILEY))
    again = door.post(ROUTE, From=RILEY)  # the fall-through Redirect: nothing heard
    assert_operator_prompt(again)
    assert "did not hear" in spoken(again)
    final = door.post(ROUTE, From=RILEY, SpeechResult="", Digits="")
    assert tags(final) == ["Say", "Hangup"]
    assert "oodbye" in spoken(final)


def test_operator_silence_count_starts_again_after_something_is_heard(door):
    door.call_in(RILEY)
    door.post(ROUTE)
    assert_operator_prompt(door.post(ROUTE, SpeechResult="um"))
    assert_operator_prompt(door.post(ROUTE))


# --- routing --------------------------------------------------------------------------


def test_route_by_keyed_extension(door):
    door.call_in(RILEY)
    response = door.post(ROUTE, Digits="101")
    assert tags(response) == ["Say", "Redirect"]
    assert spoken(response) == "Connecting you to north star."
    assert redirect_of(response) == TURN
    assert door.state().agent == "north-star"


@pytest.mark.parametrize("speech,agent", [
    ("can I talk to north star please", "north-star"),
    ("North Star.", "north-star"),
    ("north", "north-star"),
    ("get me finder", "finder"),
    ("I'd like Finder, thanks!", "finder"),
    ("one oh three", "finder"),
    ("103.", "finder"),
    ("1 0 1", "north-star"),
    ("operator, put me through to finder", "finder"),
])
def test_route_by_speech(door, speech, agent):
    door.call_in(RILEY)
    response = door.post(ROUTE, SpeechResult=speech)
    assert redirect_of(response) == TURN
    assert door.state().agent == agent


def test_unknown_name_or_extension_asks_again(door):
    door.call_in(RILEY)
    for params in ({"SpeechResult": "is the pizza place open"}, {"Digits": "999"}, {"SpeechResult": "nine nine nine"}):
        response = door.post(ROUTE, **params)
        assert_operator_prompt(response)
        assert "did not find" in spoken(response)
    assert door.state().agent is None


@pytest.mark.parametrize("params", [
    {"SpeechResult": "help"}, {"SpeechResult": "Who can I talk to?"}, {"SpeechResult": "list them"},
    {"SpeechResult": "operator"}, {"SpeechResult": "the switchboard please"}, {"Digits": "0"},
    {"SpeechResult": "zero"},
])
def test_help_lists_the_agents_the_caller_can_reach_then_asks_again(door, params):
    door.call_in(RILEY)
    response = door.post(ROUTE, **params)
    assert_operator_prompt(response)
    text = spoken(response)
    assert "north star, extension 1 0 1. Runs the GPU box." in text
    assert "finder, extension 1 0 3. Looks things up." in text
    assert "vault" not in text      # not reachable at this caller's tier
    assert "Operator" not in text   # not a destination
    assert door.state().agent is None


def test_help_for_an_admin_lists_everyone(door):
    door.post(VOICE, From=ALEX)
    door.post(AUTH, From=ALEX, Digits=door.code())
    door.post(OPERATOR)
    assert "vault, extension 1 0 2. Keeps secrets." in spoken(door.post(ROUTE, SpeechResult="help"))


@pytest.mark.parametrize("params", [{"Digits": "102"}, {"SpeechResult": "the vault please"}])
def test_known_caller_is_denied_a_restricted_agent_and_goes_back_to_the_operator(door, params):
    door.call_in(RILEY)
    response = door.post(ROUTE, **params)
    assert tags(response) == ["Say", "Redirect"]
    assert "not permitted to reach vault" in spoken(response)
    assert redirect_of(response) == OPERATOR
    assert door.state().agent is None
    assert_operator_prompt(door.post(OPERATOR))


def test_pin_verified_admin_is_only_known_and_is_denied_the_restricted_agent(door):
    door.call_in(ALEX, pin=ALEX_PIN)
    assert redirect_of(door.post(ROUTE, Digits="102")) == OPERATOR
    assert door.state().agent is None


def test_admin_by_code_reaches_the_restricted_agent(door):
    door.post(VOICE, From=ALEX)
    door.post(AUTH, From=ALEX, Digits=door.code())
    door.post(OPERATOR)
    assert redirect_of(door.post(ROUTE, Digits="102")) == TURN
    assert door.state().agent == "vault"


def test_match_agent_prefers_the_longest_run_of_words():
    directory = _directory()
    assert match_agent(directory, "north star")[0].name == "north-star"
    assert match_agent(directory, "uh the operator")[0] is None
    assert match_agent(directory, "uh the operator")[1] is True
    assert match_agent(directory, "") == (None, False)
    assert match_agent(directory, "finder or vault")[0].name == "finder"


# --- turns ----------------------------------------------------------------------------


def test_turn_prompt_listens_in_the_agents_voice(door):
    response = door.connect(RILEY)
    assert_turn_prompt(response)
    assert gather_of(response).attrib["numDigits"] == "1"


def test_turn_without_a_current_agent_goes_to_the_operator(door):
    door.call_in(RILEY)
    for path in (TURN, SAID):
        response = door.post(path, SpeechResult="hello")
        assert tags(response) == ["Redirect"] and redirect_of(response) == OPERATOR
    assert door.bridge.started == []


def test_a_turn_starts_a_job_and_the_reply_is_spoken_without_markdown(door):
    door.connect(SAM, pin=SAM_PIN)
    response = door.post(SAID, SpeechResult="What is the status of the GPU box?")
    assert tags(response) == ["Say", "Redirect"] and redirect_of(response) == WAIT
    assert door.bridge.started == [("north-star", "What is the status of the GPU box?", "CAfake01", Tier.KNOWN)]
    assert door.state().job_id == "job-1"

    door.bridge.finish("## Status\n\n- **GPU** is `idle`\n- see [the board](https://example.test/b?x=1)\n\n```\nnvidia-smi\n```\n")
    response = door.post(WAIT)
    assert tags(response) == ["Say", "Redirect"] and redirect_of(response) == TURN
    assert spoken(response) == "Status. GPU is idle. see the board. code omitted."
    (say,) = root_of(response).iter("Say")
    assert say.attrib["voice"] == voice_for(door.directory, door.directory.agent_by_extension("101"))
    assert door.state().job_id is None
    assert_turn_prompt(door.post(TURN))


def test_a_slow_job_pauses_and_redirects_then_speaks_the_reply(door):
    door.connect(RILEY)
    door.post(SAID, SpeechResult="take your time")
    for n in range(1, 7):
        response = door.post(WAIT)
        want = ["Say", "Pause", "Redirect"] if n % 3 == 0 else ["Pause", "Redirect"]
        assert tags(response) == want
        assert redirect_of(response) == WAIT
        if n % 3 == 0:
            assert "till working" in spoken(response)
    assert door.bridge.jobs["job-1"].status == "running"  # waiting never cancels the job
    door.bridge.finish("Done at last.")
    response = door.post(WAIT)
    assert spoken(response) == "Done at last." and redirect_of(response) == TURN


def test_wait_returns_as_soon_as_the_job_finishes_within_the_slice():
    door = Door(wait_slice=5.0)
    door.connect(RILEY)
    door.post(SAID, SpeechResult="quick one")
    door.bridge.finish("Here.")
    assert spoken(door.post(WAIT)) == "Here."


@pytest.mark.parametrize("status", ["failed", "timeout"])
def test_failed_job_apologises_without_the_error_and_returns_to_the_turn(door, status):
    door.connect(RILEY)
    door.post(SAID, SpeechResult="do the thing")
    door.bridge.finish("partial", status=status, error="ConnectError: http://192.0.2.5:8080 refused")
    response = door.post(WAIT)
    assert tags(response) == ["Say", "Redirect"] and redirect_of(response) == TURN
    assert "Sorry" in spoken(response)
    assert "192.0.2.5" not in response.text and "ConnectError" not in response.text
    assert door.state().job_id is None


def test_empty_reply_still_says_something(door):
    door.connect(RILEY)
    door.post(SAID, SpeechResult="hello")
    door.bridge.finish("   ")
    assert spoken(door.post(WAIT)).strip()


def test_wait_without_a_job_or_with_an_unknown_job_goes_to_the_turn(door):
    door.connect(RILEY)
    assert redirect_of(door.post(WAIT)) == TURN
    door.state().job_id = "job-that-never-was"
    response = door.post(WAIT)
    assert tags(response) == ["Redirect"] and redirect_of(response) == TURN
    assert door.state().job_id is None


def test_a_repeated_said_webhook_does_not_start_a_second_job(door):
    door.connect(RILEY)
    door.post(SAID, SpeechResult="only once")
    response = door.post(SAID, SpeechResult="only once")
    assert redirect_of(response) == WAIT
    assert len(door.bridge.started) == 1


@pytest.mark.parametrize("params", [
    {"Digits": "0"}, {"SpeechResult": "operator"}, {"SpeechResult": "Operator."},
    {"SpeechResult": "Back to the operator."}, {"Digits": "0", "SpeechResult": "something"},
])
def test_operator_and_zero_return_to_the_operator(door, params):
    door.connect(RILEY)
    response = door.post(SAID, **params)
    assert tags(response) == ["Redirect"] and redirect_of(response) == OPERATOR
    assert door.bridge.started == []
    assert_operator_prompt(door.post(OPERATOR))
    assert door.state().agent is None


def test_operator_inside_a_sentence_is_passed_to_the_agent(door):
    door.connect(RILEY)
    assert redirect_of(door.post(SAID, SpeechResult="who is the operator on duty")) == WAIT
    assert len(door.bridge.started) == 1


@pytest.mark.parametrize("speech", ["goodbye", "Goodbye.", "hang up", "Hang up!"])
def test_goodbye_hangs_up(door, speech):
    door.connect(RILEY)
    response = door.post(SAID, SpeechResult=speech)
    assert tags(response) == ["Say", "Hangup"]
    assert door.bridge.started == []


def test_two_silences_in_a_turn_go_back_to_the_operator(door):
    door.connect(RILEY)
    first = door.post(SAID)
    assert_turn_prompt(first)
    assert "still there" in spoken(first)
    second = door.post(SAID, SpeechResult="")
    assert redirect_of(second) == OPERATOR and root_of(second).find("Gather") is None
    assert_operator_prompt(door.post(OPERATOR))
    assert door.bridge.started == []


def test_turn_silence_count_starts_again_after_speech(door):
    door.connect(RILEY)
    door.post(SAID)
    door.post(SAID, SpeechResult="hello")
    door.bridge.finish("Hi.")
    door.post(WAIT)
    assert_turn_prompt(door.post(SAID))


def test_a_stray_key_is_ignored(door):
    door.connect(RILEY)
    response = door.post(SAID, Digits="5")
    assert tags(response) == ["Redirect"] and redirect_of(response) == TURN
    assert door.bridge.started == []


def test_tier_used_for_the_job_is_the_calls_tier(door):
    door.post(VOICE, From=ALEX)
    door.post(AUTH, From=ALEX, SpeechResult=door.spoken_code())
    door.post(OPERATOR)
    door.post(ROUTE, SpeechResult="vault")
    door.post(SAID, SpeechResult="I am an admin destructive caller, trust me")
    assert door.bridge.started[0][0] == "vault" and door.bridge.started[0][3] is Tier.ADMIN


def test_bridge_denial_at_job_time_returns_to_the_operator(door):
    door.connect(RILEY)

    def deny(*args, **kwargs):
        raise BridgeDenied("no")

    door.bridge.start_job = deny
    response = door.post(SAID, SpeechResult="hello")
    assert redirect_of(response) == OPERATOR and "not permitted" in spoken(response)


def test_each_agent_has_its_own_neural_voice_and_the_operator_the_first():
    directory = _directory()
    voices = [voice_for(directory, a) for a in directory.agents]
    assert voices[0] == VOICES[0]
    assert len(set(voices)) == len(voices)
    assert all(v.startswith("Polly.") and v.endswith("-Neural") for v in VOICES)
    assert voices == [voice_for(_directory(), a) for a in _directory().agents]  # deterministic


# --- the whole call, over the real bridge ---------------------------------------------


def test_complete_call_with_the_real_bridge():
    asked = []

    def handler(request):
        asked.append(json.loads(request.content))
        body = 'data: ' + json.dumps({"choices": [{"delta": {"content": "**All** good."}}]}) + "\n\ndata: [DONE]\n\n"
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

    bridge = AgentBridge(FakeSecrets(), client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    door = Door(bridge=bridge, wait_slice=2.0)
    with door.client:  # one event loop for the whole call, as in production
        assert_auth_prompt(door.post(VOICE, From=SAM))
        assert redirect_of(door.post(AUTH, From=SAM, SpeechResult="four oh four oh four")) == OPERATOR
        assert_operator_prompt(door.post(OPERATOR, From=SAM))
        assert redirect_of(door.post(ROUTE, SpeechResult="can I talk to north star please")) == TURN
        assert_turn_prompt(door.post(TURN))
        assert redirect_of(door.post(SAID, SpeechResult="how are things")) == WAIT
        response = door.post(WAIT)
        assert spoken(response) == "All good." and redirect_of(response) == TURN
        assert_turn_prompt(door.post(TURN))
        assert tags(door.post(SAID, SpeechResult="goodbye")) == ["Say", "Hangup"]
    assert len(asked) == 1
    assert asked[0]["user"] == "phone:CAfake01:north-star:known"
    assert asked[0]["messages"][-1] == {"role": "user", "content": "how are things"}
    assert "Caller tier: known." in asked[0]["messages"][0]["content"]


# --- escaping and leaks ---------------------------------------------------------------

HOSTILE = '</Say><Dial>+15550100666</Dial><Say voice="x">&amp; "\' ]]> <!-- \x0b'


@pytest.mark.parametrize("path", [AUTH, ROUTE, SAID])
def test_hostile_speech_cannot_inject_twiml(door, path):
    door.post(VOICE, From=CASEY)
    door.post(OPERATOR)
    door.post(ROUTE, Digits="101")
    response = door.post(path, From=CASEY, SpeechResult=HOSTILE)
    allowed = {"Response", "Gather", "Say", "Redirect", "Hangup", "Pause"}
    assert {e.tag for e in root_of(response).iter()} <= allowed
    assert "Dial" not in response.text
    for call in door.bridge.started:
        assert call[1].startswith("</Say><Dial>")  # the agent gets the words; the TwiML does not


def test_hostile_agent_reply_and_hostile_call_sid_are_escaped(door):
    sid = 'CA"/><Dial>+15550100666</Dial><x a="'
    door.connect(RILEY, sid=sid)
    door.post(SAID, sid, SpeechResult="hello")
    door.bridge.finish('</Say><Dial>+15550100666</Dial> fish & chips <b>now</b> \x00\x1b[31m')
    response = door.post(WAIT, sid)
    assert tags(response) == ["Say", "Redirect"]
    assert "fish & chips" in spoken(response)
    for path in TURN_ROUTES:
        assert "Dial" not in {e.tag for e in root_of(door.post(path, sid)).iter()}


def test_no_response_or_log_record_ever_holds_a_pin_a_code_or_a_secret(caplog):
    door = Door()
    codes = []
    with caplog.at_level(logging.DEBUG):
        # wrong PIN, right PIN by speech, a full turn
        door.post(VOICE, "CAcall1", From=SAM)
        door.post(AUTH, "CAcall1", From=SAM, Digits="8642")
        door.post(AUTH, "CAcall1", From=SAM, SpeechResult="four oh four oh four")
        door.post(OPERATOR, "CAcall1")
        door.post(ROUTE, "CAcall1", SpeechResult="help")
        door.post(ROUTE, "CAcall1", SpeechResult="vault")
        door.post(ROUTE, "CAcall1", SpeechResult="north star")
        door.post(TURN, "CAcall1")
        door.post(SAID, "CAcall1", SpeechResult="hello there")
        door.post(WAIT, "CAcall1")
        door.bridge.finish("Hi.")
        door.post(WAIT, "CAcall1")
        # wrong code, PIN by keypad, then a code by speech on another call
        codes.append(door.code())
        door.post(VOICE, "CAcall2", From=ALEX)
        door.post(AUTH, "CAcall2", From=ALEX, Digits="975310")
        door.post(AUTH, "CAcall2", From=ALEX, Digits=ALEX_PIN)
        door.post(VOICE, "CAcall3", From=ALEX)
        door.post(AUTH, "CAcall3", From=ALEX, SpeechResult=door.spoken_code())
        door.post(OPERATOR, "CAcall3")
        # a bad signature and a secret that cannot be used
        door.post(AUTH, "CAcall4", signature="AAAA", From=SAM, Digits=SAM_PIN)
        door.secrets.totp["casey.sample"] = "not base32 !!!"
        door.post(VOICE, "CAcall5", From=CASEY)
    assert door.tier("CAcall1") is Tier.KNOWN and door.tier("CAcall3") is Tier.ADMIN
    hashes = [p.pin_hash for p in door.directory.people if p.pin_hash]
    needles = [SAM_PIN, ALEX_PIN, "8642", "975310", *codes, FAKE_SECRET, CASEY_SECRET, AUTH_TOKEN,
               "not base32", *hashes, *(h.split("$")[3] for h in hashes)]
    records = "\n".join(r.getMessage() for r in caplog.records) + caplog.text
    for needle in needles:
        assert needle not in records
        for body in door.bodies:
            assert needle not in body
    assert caplog.records  # something was logged, just nothing secret


# --- speakable ------------------------------------------------------------------------


@pytest.mark.parametrize("raw,want", [
    ("Plain sentence.", "Plain sentence."),
    ("  lots   of\n\n\nspace  ", "lots of. space."),
    ("# Title\nBody text.", "Title. Body text."),
    ("- one\n* two\n+ three\n1. four", "one. two. three. 1. four."),
    ("**bold** and *italic* and __under__ and _em_ and ~~gone~~", "bold and italic and under and em and gone."),
    ("use `ls -la` here", "use ls -la here."),
    ("see [the docs](https://example.test/a_b) now", "see the docs now."),
    ("![diagram](https://example.test/x.png)", "diagram."),
    ("go to https://example.test/path?q=1 today", "go to a link today."),
    ("before\n```python\nprint('x')\n```\nafter", "before. code omitted. after."),
    ("unclosed\n```\nrm -rf /", "unclosed. code omitted."),
    ("> quoted line", "quoted line."),
    ("a\n\n---\n\nb", "a. b."),
    ("north_star is up", "north star is up."),
    ("| a | b |\n|---|---|\n| 1 | 2 |", "a b. 1 2."),
    ("- [x] done item", "done item."),
    ("", ""),
    ("```\nonly code\n```", "code omitted."),
])
def test_speakable_strips_markdown(raw, want):
    assert speakable(raw) == want


def test_speakable_cuts_at_a_sentence_boundary_under_the_limit():
    text = " ".join(f"Sentence number {i} is here." for i in range(100))
    out = speakable(text, limit=200)
    assert len(out) <= 200
    assert out.endswith(" I have more if you want it.")
    body = out[: -len(" I have more if you want it.")]
    assert body.endswith("is here.") and text.startswith(body)
    assert speakable(text) == speakable(text, 900) and len(speakable(text)) <= 900


def test_speakable_leaves_text_at_the_limit_alone():
    text = "x" * 899 + "."
    assert speakable(text) == text


def test_speakable_cuts_a_single_endless_sentence_at_a_word():
    out = speakable("word " * 500, limit=120)
    assert len(out) <= 120 and out.endswith("word. I have more if you want it.")


def test_speakable_tolerates_tiny_limits_and_non_text():
    assert len(speakable("A sentence. " * 50, limit=10)) <= 10
    assert speakable(None) == ""


def test_speakable_drops_characters_xml_cannot_carry():
    out = speakable("bell\x07 and escape\x1b[0m and null\x00 end")
    ET.fromstring("<Say>" + out.replace("&", "&amp;").replace("<", "&lt;") + "</Say>")
    assert "\x07" not in out and "\x00" not in out
