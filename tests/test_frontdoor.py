"""Twilio front door: signature gate, tier decision, TOTP prompt. No network, no real secrets."""
import base64
import json
import logging
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from switchboard_sdk.directory import Directory
from switchboard_sdk.telephony.frontdoor import CallRegistry, CallState, create_front_door
from switchboard_sdk.auth.lockout import Lockout
from switchboard_sdk.secrets import AgentEndpoint, SecretError
from switchboard_sdk.auth.tiers import Tier
from switchboard_sdk.auth.totp import TotpVerifier, totp_code
from switchboard_sdk.telephony.signature import compute_signature

AUTH_TOKEN = "fake-twilio-auth-token"
PUBLIC_URL = "https://voice.example.test"
STREAM_URL = "wss://voice.example.test/twilio/stream"
VOICE = "/twilio/voice"
TOTP = "/twilio/totp"
AUTH = "/twilio/auth"

ADMIN_NUMBER = "+15550100001"      # alex.example, admin
KNOWN_NUMBER = "+15550100002"      # sam.sample, known
ADMIN2_NUMBER = "+15550100003"     # riley.sample, admin (added below)
UNKNOWN_NUMBER = "+15550100099"

FAKE_SECRET = base64.b32encode(b"fake-totp-seed-00001").decode()
OTHER_FAKE_SECRET = base64.b32encode(b"fake-totp-seed-00002").decode()
NOT_BASE32 = "this is not base32 !!!"
T0 = 1_700_000_000.0


def _directory() -> Directory:
    example = Path(__file__).resolve().parents[1] / "examples" / "config" / "directory.example.json"
    data = json.loads(example.read_text(encoding="utf-8"))
    data["people"].append(
        {"username": "riley.sample", "display_name": "Riley Sample", "phone": ADMIN2_NUMBER, "tier": "admin"}
    )
    return Directory.from_dict(data)


class FakeSecrets:
    """In-memory SecretStore. A value that is an exception is raised instead of returned."""

    def __init__(self, totp=None):
        self.totp = dict(totp or {})
        self.asked: list[str] = []

    async def agent_endpoint(self, agent: str) -> AgentEndpoint:
        raise AssertionError("the front door never needs an agent endpoint")

    async def totp_secret(self, username: str) -> str | None:
        self.asked.append(username)
        value = self.totp.get(username)
        if isinstance(value, Exception):
            raise value
        return value


class Clock:
    def __init__(self, now: float = T0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Door:
    def __init__(self, totp=None):
        self.secrets = FakeSecrets({"alex.example": FAKE_SECRET} if totp is None else totp)
        self.clock = Clock()
        self.registry = CallRegistry()
        self.lockout = Lockout()
        self.verifier = TotpVerifier()
        self.app = create_front_door(
            auth_token=AUTH_TOKEN,
            public_url=PUBLIC_URL,
            stream_url=STREAM_URL,
            directory=_directory(),
            secrets=self.secrets,
            verifier=self.verifier,
            lockout=self.lockout,
            registry=self.registry,
            clock=self.clock,
        )
        self.client = TestClient(self.app)

    def post(self, path: str, params: dict[str, str], signature: str | None = "auto"):
        headers = {}
        if signature == "auto":
            signature = compute_signature(AUTH_TOKEN, PUBLIC_URL + path, params)
        if signature is not None:
            headers["X-Twilio-Signature"] = signature
        return self.client.post(path, data=params, headers=headers)

    def voice(self, call_sid: str, from_number: str, **extra: str):
        return self.post(VOICE, {"CallSid": call_sid, "From": from_number, **extra})

    def digits(self, call_sid: str, from_number: str, digits: str):
        return self.post(TOTP, {"CallSid": call_sid, "From": from_number, "Digits": digits})

    def code(self, secret: str = FAKE_SECRET) -> str:
        return totp_code(secret, self.clock.now)

    def wrong_code(self) -> str:
        # Differs from every code in the accepted window.
        near = {totp_code(FAKE_SECRET, self.clock.now + d) for d in (-30, 0, 30)}
        return next(c for c in ("000000", "111111", "222222", "333333") if c not in near)


@pytest.fixture
def door() -> Door:
    return Door()


def _root(response) -> ET.Element:
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] in ("application/xml", "text/xml")
    root = ET.fromstring(response.text)
    assert root.tag == "Response"
    return root


def assert_stream(response, call_sid: str) -> None:
    """Exactly <Response><Connect><Stream url><Parameter call_sid/></Stream></Connect></Response>."""
    root = _root(response)
    assert [c.tag for c in root] == ["Connect"]
    (stream,) = list(root[0])
    assert stream.tag == "Stream"
    assert stream.attrib == {"url": STREAM_URL}
    (param,) = list(stream)
    assert param.tag == "Parameter"
    assert param.attrib == {"name": "call_sid", "value": call_sid}
    lowered = response.text.lower()
    for tier in Tier:
        assert tier.name.lower() not in lowered  # the tier never travels in TwiML


def assert_gather(response, call_sid: str) -> None:
    """A keypad-or-speech Gather posting to /twilio/auth, then the stream as the no-input fall-through."""
    root = _root(response)
    assert [c.tag for c in root] == ["Gather", "Connect"]
    gather = root[0]
    assert gather.attrib["input"] == "dtmf speech"
    assert gather.attrib["finishOnKey"] == "#"
    assert "numDigits" not in gather.attrib  # a PIN is 4 to 8 digits, a code 6
    assert 3 <= int(gather.attrib["timeout"]) <= 10
    assert gather.attrib["speechTimeout"] == "auto"
    assert "seven" in gather.attrib["hints"]
    assert gather.attrib["action"] == PUBLIC_URL + AUTH
    assert gather.attrib.get("method", "POST") == "POST"
    says = [c for c in gather if c.tag == "Say"]
    assert len(says) == 1 and says[0].text.strip()
    stream = root[1][0]
    assert stream.tag == "Stream" and stream.attrib == {"url": STREAM_URL}
    assert stream[0].attrib == {"name": "call_sid", "value": call_sid}


# --- signature gate -------------------------------------------------------------------


@pytest.mark.parametrize("path", [VOICE, TOTP, AUTH])
def test_missing_signature_is_403(door, path):
    params = {"CallSid": "CAfake01", "From": ADMIN_NUMBER, "Digits": door.code()}
    response = door.post(path, params, signature=None)
    assert response.status_code == 403
    assert "<Response" not in response.text
    assert door.registry.get("CAfake01") is None
    assert door.secrets.asked == []


@pytest.mark.parametrize("path", [VOICE, TOTP, AUTH])
def test_bad_signature_is_403(door, path):
    params = {"CallSid": "CAfake01", "From": ADMIN_NUMBER, "Digits": door.code()}
    wrong_token = compute_signature("some-other-fake-token", PUBLIC_URL + path, params)
    assert door.post(path, params, signature=wrong_token).status_code == 403
    assert door.post(path, params, signature="").status_code == 403
    assert door.post(path, params, signature="AAAA").status_code == 403
    assert door.registry.get("CAfake01") is None
    assert door.secrets.asked == []


@pytest.mark.parametrize("path", [VOICE, TOTP])
def test_signature_for_the_other_route_is_403(door, path):
    params = {"CallSid": "CAfake01", "From": ADMIN_NUMBER, "Digits": door.code()}
    for alias, other_alias in ((AUTH, TOTP), (TOTP, AUTH)):  # the two names of one handler are signed apart
        signature = compute_signature(AUTH_TOKEN, PUBLIC_URL + other_alias, params)
        assert door.post(alias, params, signature=signature).status_code == 403
    params = {"CallSid": "CAfake01", "From": ADMIN_NUMBER, "Digits": door.code()}
    other = TOTP if path == VOICE else VOICE
    signature = compute_signature(AUTH_TOKEN, PUBLIC_URL + other, params)
    assert door.post(path, params, signature=signature).status_code == 403


def test_signature_covers_the_parameters_as_received(door):
    signed = {"CallSid": "CAfake01", "From": KNOWN_NUMBER}
    signature = compute_signature(AUTH_TOKEN, PUBLIC_URL + VOICE, signed)
    tampered = {"CallSid": "CAfake01", "From": ADMIN_NUMBER}
    assert door.post(VOICE, tampered, signature=signature).status_code == 403
    assert door.post(VOICE, {**signed, "StirVerstat": "x"}, signature=signature).status_code == 403
    assert door.post(VOICE, signed, signature=signature).status_code == 200


def test_signature_covers_parameters_the_front_door_does_not_read(door):
    params = {"CallSid": "CAfake01", "From": KNOWN_NUMBER, "To": "+15550100000", "CallStatus": "ringing"}
    assert_stream(door.post(VOICE, params), "CAfake01")


def test_public_url_trailing_slash_is_tolerated():
    registry = CallRegistry()
    app = create_front_door(
        auth_token=AUTH_TOKEN, public_url=PUBLIC_URL + "/", stream_url=STREAM_URL,
        directory=_directory(), secrets=FakeSecrets({"alex.example": FAKE_SECRET}),
        verifier=TotpVerifier(), lockout=Lockout(), registry=registry, clock=Clock(),
    )
    params = {"CallSid": "CAfake01", "From": ADMIN_NUMBER}
    signature = compute_signature(AUTH_TOKEN, PUBLIC_URL + VOICE, params)
    response = TestClient(app).post(VOICE, data=params, headers={"X-Twilio-Signature": signature})
    assert_gather(response, "CAfake01")


def test_empty_auth_token_is_refused_at_startup():
    with pytest.raises(ValueError):
        create_front_door(
            auth_token="", public_url=PUBLIC_URL, stream_url=STREAM_URL, directory=_directory(),
            secrets=FakeSecrets(), verifier=TotpVerifier(), lockout=Lockout(), registry=CallRegistry(),
        )


# --- /twilio/voice --------------------------------------------------------------------


def test_anonymous_caller_streams_at_anonymous(door):
    assert_stream(door.voice("CAfake01", "anonymous"), "CAfake01")
    state = door.registry.get("CAfake01")
    assert state == CallState(
        call_sid="CAfake01", from_number="anonymous", attestation=None, person=None, tier=Tier.ANONYMOUS
    )
    assert door.secrets.asked == []


def test_missing_from_is_anonymous(door):
    assert_stream(door.post(VOICE, {"CallSid": "CAfake01"}), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.ANONYMOUS


def test_unknown_number_streams_at_anonymous(door):
    assert_stream(door.voice("CAfake01", UNKNOWN_NUMBER), "CAfake01")
    state = door.registry.get("CAfake01")
    assert state.tier is Tier.ANONYMOUS
    assert state.person is None
    assert state.from_number == UNKNOWN_NUMBER


def test_known_non_admin_streams_at_known_without_prompt(door):
    door.secrets.totp["sam.sample"] = OTHER_FAKE_SECRET  # even with a secret on file
    assert_stream(door.voice("CAfake01", KNOWN_NUMBER), "CAfake01")
    state = door.registry.get("CAfake01")
    assert state.tier is Tier.KNOWN
    assert state.person.username == "sam.sample"
    assert door.secrets.asked == []


def test_admin_with_secret_is_prompted_and_is_only_known_so_far(door):
    assert_gather(door.voice("CAfake01", ADMIN_NUMBER), "CAfake01")
    state = door.registry.get("CAfake01")
    assert state.tier is Tier.KNOWN  # caller ID alone never grants more
    assert state.person.username == "alex.example"
    assert door.secrets.asked == ["alex.example"]


def test_admin_without_secret_streams_at_known(door):
    assert_stream(door.voice("CAfake01", ADMIN2_NUMBER), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN
    assert door.secrets.asked == ["riley.sample"]


def test_missing_call_sid_is_400(door):
    response = door.post(VOICE, {"From": ADMIN_NUMBER})
    assert response.status_code == 400
    response = door.post(TOTP, {"From": ADMIN_NUMBER, "Digits": door.code()})
    assert response.status_code == 400


# --- attestation ----------------------------------------------------------------------


@pytest.mark.parametrize("verstat", ["TN-Validation-Passed-A", "TN-Validation-Failed-C", "No-TN-Validation"])
def test_attestation_is_recorded_and_never_raises_the_tier(door, verstat):
    assert_stream(door.voice("CAcall1", "anonymous", StirVerstat=verstat), "CAcall1")
    assert_stream(door.voice("CAcall2", UNKNOWN_NUMBER, StirVerstat=verstat), "CAcall2")
    assert_stream(door.voice("CAcall3", KNOWN_NUMBER, StirVerstat=verstat), "CAcall3")
    assert_gather(door.voice("CAcall4", ADMIN_NUMBER, StirVerstat=verstat), "CAcall4")
    expected = {"CAcall1": Tier.ANONYMOUS, "CAcall2": Tier.ANONYMOUS, "CAcall3": Tier.KNOWN, "CAcall4": Tier.KNOWN}
    for call_sid, tier in expected.items():
        state = door.registry.get(call_sid)
        assert state.attestation == verstat
        assert state.tier is tier


def test_attestation_absent_is_none(door):
    door.voice("CAfake01", KNOWN_NUMBER)
    assert door.registry.get("CAfake01").attestation is None


def test_failed_attestation_does_not_block_a_correct_code(door):
    door.voice("CAfake01", ADMIN_NUMBER, StirVerstat="TN-Validation-Failed-C")
    assert_stream(door.digits("CAfake01", ADMIN_NUMBER, door.code()), "CAfake01")
    state = door.registry.get("CAfake01")
    assert state.tier is Tier.ADMIN
    assert state.attestation == "TN-Validation-Failed-C"


# --- /twilio/totp ---------------------------------------------------------------------


def test_correct_code_raises_to_admin(door):
    door.voice("CAfake01", ADMIN_NUMBER)
    assert_stream(door.digits("CAfake01", ADMIN_NUMBER, door.code()), "CAfake01")
    state = door.registry.get("CAfake01")
    assert state.tier is Tier.ADMIN
    assert state.person.username == "alex.example"
    assert state.from_number == ADMIN_NUMBER


def test_wrong_code_reprompts_until_third_failure_then_streams_at_known(door):
    door.voice("CAfake01", ADMIN_NUMBER)
    wrong = door.wrong_code()
    assert_gather(door.digits("CAfake01", ADMIN_NUMBER, wrong), "CAfake01")
    assert_gather(door.digits("CAfake01", ADMIN_NUMBER, wrong), "CAfake01")
    assert_stream(door.digits("CAfake01", ADMIN_NUMBER, wrong), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN
    # The call is spent: a correct code now changes nothing.
    assert_stream(door.digits("CAfake01", ADMIN_NUMBER, door.code()), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN


def test_wrong_then_right_code_reaches_admin(door):
    door.voice("CAfake01", ADMIN_NUMBER)
    assert_gather(door.digits("CAfake01", ADMIN_NUMBER, door.wrong_code()), "CAfake01")
    assert_stream(door.digits("CAfake01", ADMIN_NUMBER, door.code()), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.ADMIN


@pytest.mark.parametrize("digits", ["", "12345", "1234567", "12345a", "١٢٣٤٥٦"])
def test_malformed_digits_count_as_a_failure(door, digits):
    door.voice("CAfake01", ADMIN_NUMBER)
    assert_gather(door.digits("CAfake01", ADMIN_NUMBER, digits), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN


def test_number_locked_after_five_failures_across_calls_is_not_prompted(door):
    wrong = door.wrong_code()
    assert_gather(door.voice("CAcall1", ADMIN_NUMBER), "CAcall1")
    assert_gather(door.digits("CAcall1", ADMIN_NUMBER, wrong), "CAcall1")
    assert_gather(door.digits("CAcall1", ADMIN_NUMBER, wrong), "CAcall1")
    assert_stream(door.digits("CAcall1", ADMIN_NUMBER, wrong), "CAcall1")

    door.clock.now += 60
    assert_gather(door.voice("CAcall2", ADMIN_NUMBER), "CAcall2")
    assert_gather(door.digits("CAcall2", ADMIN_NUMBER, wrong), "CAcall2")
    assert_stream(door.digits("CAcall2", ADMIN_NUMBER, wrong), "CAcall2")  # fifth failure: locked
    assert door.lockout.locked_until("user:alex.example", door.clock.now) is not None

    door.clock.now += 60
    assert_stream(door.voice("CAcall3", ADMIN_NUMBER), "CAcall3")  # no prompt
    assert door.registry.get("CAcall3").tier is Tier.KNOWN
    # Even a correct code posted straight at the action URL is refused.
    assert_stream(door.digits("CAcall3", ADMIN_NUMBER, door.code()), "CAcall3")
    assert door.registry.get("CAcall3").tier is Tier.KNOWN
    assert door.registry.get("CAcall2").tier is Tier.KNOWN

    # Other callers are unaffected, and the lock lapses after a day.
    assert_stream(door.voice("CAother", KNOWN_NUMBER), "CAother")
    door.clock.now += 86400
    assert_gather(door.voice("CAcall4", ADMIN_NUMBER), "CAcall4")
    assert_stream(door.digits("CAcall4", ADMIN_NUMBER, door.code()), "CAcall4")
    assert door.registry.get("CAcall4").tier is Tier.ADMIN


def test_lockout_is_keyed_on_the_directory_number_not_the_formatting(door):
    wrong = door.wrong_code()
    spaced = "+1 555 010 0001"
    for i in range(5):
        door.voice(f"CAcall{i}", spaced if i % 2 else ADMIN_NUMBER)
        door.digits(f"CAcall{i}", spaced if i % 2 else ADMIN_NUMBER, wrong)
    assert_stream(door.voice("CAlast", "+1 (555) 010-0001"), "CAlast")
    assert door.registry.get("CAlast").tier is Tier.KNOWN


def test_replayed_code_is_rejected(door):
    code = door.code()
    door.voice("CAcall1", ADMIN_NUMBER)
    assert_stream(door.digits("CAcall1", ADMIN_NUMBER, code), "CAcall1")
    assert door.registry.get("CAcall1").tier is Tier.ADMIN

    assert_gather(door.voice("CAcall2", ADMIN_NUMBER), "CAcall2")
    assert_gather(door.digits("CAcall2", ADMIN_NUMBER, code), "CAcall2")  # same code, same step
    assert door.registry.get("CAcall2").tier is Tier.KNOWN
    assert door.registry.get("CAcall1").tier is Tier.ADMIN

    door.clock.now += 30  # the next step's code is fresh
    assert_stream(door.digits("CAcall2", ADMIN_NUMBER, door.code()), "CAcall2")
    assert door.registry.get("CAcall2").tier is Tier.ADMIN


def test_another_users_code_does_not_work(door):
    door.secrets.totp["riley.sample"] = OTHER_FAKE_SECRET
    door.voice("CAfake01", ADMIN_NUMBER)
    assert_gather(door.digits("CAfake01", ADMIN_NUMBER, door.code(OTHER_FAKE_SECRET)), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN


@pytest.mark.parametrize("number", ["anonymous", UNKNOWN_NUMBER, KNOWN_NUMBER])
def test_digits_from_a_caller_who_cannot_be_admin_change_nothing(door, number):
    door.secrets.totp["sam.sample"] = FAKE_SECRET
    door.voice("CAfake01", number)
    before = door.registry.get("CAfake01").tier
    assert_stream(door.digits("CAfake01", number, door.code()), "CAfake01")
    assert door.registry.get("CAfake01").tier is before
    assert before < Tier.ADMIN


def test_digits_for_a_call_the_front_door_never_saw_use_the_signed_from(door):
    # No /twilio/voice first: identity comes from the signed From, and the code is still required.
    assert_gather(door.digits("CAfake01", ADMIN_NUMBER, door.wrong_code()), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN
    assert_stream(door.digits("CAfake02", UNKNOWN_NUMBER, door.code()), "CAfake02")
    assert door.registry.get("CAfake02").tier is Tier.ANONYMOUS


def test_digits_with_a_from_that_differs_from_the_call_are_not_trusted(door):
    # The call was opened by a known non-admin; a later From cannot swap in the admin's identity.
    door.voice("CAfake01", KNOWN_NUMBER)
    assert_stream(door.digits("CAfake01", ADMIN_NUMBER, door.code()), "CAfake01")
    state = door.registry.get("CAfake01")
    assert state.tier is Tier.KNOWN
    assert state.person.username == "sam.sample"


def test_repeated_webhook_after_success_keeps_admin_and_costs_nothing(door):
    code = door.code()
    door.voice("CAfake01", ADMIN_NUMBER)
    door.digits("CAfake01", ADMIN_NUMBER, code)
    assert_stream(door.digits("CAfake01", ADMIN_NUMBER, code), "CAfake01")  # Twilio retry
    assert door.registry.get("CAfake01").tier is Tier.ADMIN
    door.clock.now += 30
    door.voice("CAfake02", ADMIN_NUMBER)
    assert_stream(door.digits("CAfake02", ADMIN_NUMBER, door.code()), "CAfake02")


# --- secret trouble -------------------------------------------------------------------


def test_invalid_base32_secret_is_not_prompted(caplog):
    door = Door({"alex.example": NOT_BASE32})
    with caplog.at_level(logging.WARNING):
        assert_stream(door.voice("CAfake01", ADMIN_NUMBER), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert NOT_BASE32 not in caplog.text


def test_secret_turning_invalid_between_prompt_and_digits_streams_at_known(caplog):
    door = Door()
    assert_gather(door.voice("CAfake01", ADMIN_NUMBER), "CAfake01")
    door.secrets.totp["alex.example"] = NOT_BASE32
    with caplog.at_level(logging.WARNING):
        assert_stream(door.digits("CAfake01", ADMIN_NUMBER, "123456"), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN
    assert NOT_BASE32 not in caplog.text
    # Not the caller's fault: no failure is counted against the number.
    assert door.lockout.allowed("user:alex.example", "CAfake01", door.clock.now)
    door.secrets.totp["alex.example"] = FAKE_SECRET
    for _ in range(2):
        assert_gather(door.digits("CAfake01", ADMIN_NUMBER, door.wrong_code()), "CAfake01")


def test_secret_error_on_voice_is_not_prompted(caplog):
    door = Door({"alex.example": SecretError("secret switchboard/totp/alex.example: status 503")})
    with caplog.at_level(logging.WARNING):
        assert_stream(door.voice("CAfake01", ADMIN_NUMBER), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_secret_error_on_digits_streams_at_known(caplog):
    door = Door()
    assert_gather(door.voice("CAfake01", ADMIN_NUMBER), "CAfake01")
    code = door.code()
    door.secrets.totp["alex.example"] = SecretError("secret switchboard/totp/alex.example: status 503")
    with caplog.at_level(logging.WARNING):
        assert_stream(door.digits("CAfake01", ADMIN_NUMBER, code), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert door.lockout.allowed("user:alex.example", "CAfake01", door.clock.now)


def test_secret_removed_between_prompt_and_digits_streams_at_known(door):
    assert_gather(door.voice("CAfake01", ADMIN_NUMBER), "CAfake01")
    code = door.code()
    del door.secrets.totp["alex.example"]
    assert_stream(door.digits("CAfake01", ADMIN_NUMBER, code), "CAfake01")
    assert door.registry.get("CAfake01").tier is Tier.KNOWN


def test_nothing_secret_is_logged(caplog):
    door = Door()
    with caplog.at_level(logging.DEBUG):
        door.voice("CAfake01", ADMIN_NUMBER)
        wrong, right = door.wrong_code(), door.code()
        door.digits("CAfake01", ADMIN_NUMBER, wrong)
        door.digits("CAfake01", ADMIN_NUMBER, right)
        door.post(VOICE, {"CallSid": "CAfake02", "From": ADMIN_NUMBER}, signature="AAAA")
    for needle in (FAKE_SECRET, AUTH_TOKEN, wrong, right):
        assert needle not in caplog.text


# --- escaping -------------------------------------------------------------------------

HOSTILE_SID = 'CA"/><Dial>+15550100666</Dial><Parameter name="tier" value="admin" x="&<>\''


def test_hostile_call_sid_is_escaped_in_stream_twiml(door):
    response = door.voice(HOSTILE_SID, KNOWN_NUMBER)
    root = _root(response)
    assert [e.tag for e in root.iter()] == ["Response", "Connect", "Stream", "Parameter"]
    assert root[0][0][0].attrib == {"name": "call_sid", "value": HOSTILE_SID}
    assert "<Dial>" not in response.text
    assert door.registry.get(HOSTILE_SID).tier is Tier.KNOWN


def test_hostile_call_sid_is_escaped_in_gather_twiml(door):
    response = door.voice(HOSTILE_SID, ADMIN_NUMBER)
    root = _root(response)
    assert [e.tag for e in root.iter()] == ["Response", "Gather", "Say", "Connect", "Stream", "Parameter"]
    assert root.find("./Connect/Stream/Parameter").attrib["value"] == HOSTILE_SID
    assert "<Dial>" not in response.text
    response = door.digits(HOSTILE_SID, ADMIN_NUMBER, door.wrong_code())
    assert "Dial" not in [e.tag for e in _root(response).iter()]


# --- registry -------------------------------------------------------------------------


def test_registry_put_and_get():
    registry = CallRegistry()
    assert registry.get("CAnone") is None
    state = CallState(call_sid="CAfake01", from_number="anonymous", attestation=None, person=None, tier=Tier.ANONYMOUS)
    registry.put(state)
    assert registry.get("CAfake01") is state


async def test_concurrent_wrong_codes_cannot_exceed_the_hourly_limit():
    """Many calls from one number guessing at once: checks must not interleave."""
    import asyncio

    import httpx

    door = Door()
    checks: list[bool] = []
    real_verify = door.verifier.verify

    def counting_verify(*args, **kwargs):
        checks.append(True)
        return real_verify(*args, **kwargs)

    door.verifier.verify = counting_verify

    async def slow_secret(username):
        await asyncio.sleep(0.01)  # give other requests a chance to run in between
        return FAKE_SECRET

    door.secrets.totp_secret = slow_secret

    def signed(path, params):
        return {"X-Twilio-Signature": compute_signature(AUTH_TOKEN, PUBLIC_URL + path, params)}

    transport = httpx.ASGITransport(app=door.app)
    async with httpx.AsyncClient(transport=transport, base_url=PUBLIC_URL) as client:
        calls = [f"CAfake-race-{i}" for i in range(12)]
        for sid in calls:
            params = {"CallSid": sid, "From": ADMIN_NUMBER}
            await client.post(VOICE, data=params, headers=signed(VOICE, params))
        checks.clear()

        async def guess(sid):
            params = {"CallSid": sid, "From": ADMIN_NUMBER, "Digits": "000000"}
            return await client.post(TOTP, data=params, headers=signed(TOTP, params))

        await asyncio.gather(*(guess(sid) for sid in calls))

    assert len(checks) == 5
    assert door.lockout.locked_until("user:alex.example", door.clock.now) is not None
