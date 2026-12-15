"""Twilio's voice webhook: check the signature, decide the caller's tier, hand the call on.

The tier is decided here, in code, and kept in ``CallRegistry``; it is never put
in TwiML. Caller ID grants at most ``KNOWN``, and only while the number's owner
has no phone PIN: once a PIN exists the number alone proves nothing. A PIN gives
``pin_tier``; ``ADMIN`` needs a TOTP code.

Three modes: ``stream`` hands the call to the media stream (``<Connect><Stream>``),
``turns`` to the turn-based operator in ``switchboard_sdk.telephony.turns``, and ``eleven`` hands
a caller who gave a PIN or code to an ElevenLabs voice agent (``switchboard_sdk.voice.eleven``),
with the turn-based flow underneath for everyone else and for when that fails.

Two kinds of call are placed from here, each good for one thing and bound to its own
SID and number: the call-back that completes an admin's PIN (``callbacks``), and, in
eleven mode, the call that brings back the result of a job (``switchboard_sdk.voice.results``),
on which the PIN grants at most the tier that job ran at. A PIN on any other outbound
call is worth what it is worth on an inbound one.
"""
from __future__ import annotations

import asyncio
import logging
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import FastAPI, Request, Response

from switchboard_sdk.telephony import turns
from switchboard_sdk.telephony.calls import CallRegistry, CallState
from switchboard_sdk.voice.eleven import ElevenOptions, add_eleven_routes
from switchboard_sdk.agents.bridge import AgentBridge
from switchboard_sdk.directory import Directory, Person
from switchboard_sdk.auth.lockout import Lockout
from switchboard_sdk.auth.pin import valid_pin, verify_pin
from switchboard_sdk.voice.results import PendingResult, ResultDesk
from switchboard_sdk.voice.results import lock_key as _lock_key
from switchboard_sdk.secrets import SecretStore
from switchboard_sdk.telephony.spoken import DIGIT_HINTS, digits_from_speech, only_digits
from switchboard_sdk.auth.tiers import Tier
from switchboard_sdk.auth.totp import TotpVerifier, totp_code
from switchboard_sdk.telephony.turns import twiml_response as _twiml
from switchboard_sdk.telephony.signature import valid_signature

log = logging.getLogger(__name__)

VOICE_PATH = "/twilio/voice"
STATUS_PATH = "/twilio/status"
ENDED = frozenset({"completed", "busy", "failed", "no-answer", "canceled"})
AUTH_PATH = "/twilio/auth"
TOTP_PATH = "/twilio/totp"  # the older name; same handler
CALLBACK_PATH = "/twilio/callback"
_CALLING_BACK = "Thanks. Hang up now and I will call you straight back with full access."
_CALLING_BACK_NO_PIN = "Hang up now and I will call you straight back."
_CALLBACK_PROMPT = "This is the switchboard calling you back. Press any key to continue."

_PROMPT = "Enter or say your PIN or code, then press pound, or stay on the line."
_RETRY_PROMPT = "That was not accepted. " + _PROMPT
_RESULT_PROMPT = "Enter or say your PIN, then press pound."
_RESULT_RETRY_PROMPT = "That was not accepted. " + _RESULT_PROMPT


def _stream(parent: ET.Element, stream_url: str, call_sid: str) -> None:
    connect = ET.SubElement(parent, "Connect")
    stream = ET.SubElement(connect, "Stream", {"url": stream_url})
    ET.SubElement(stream, "Parameter", {"name": "call_sid", "value": call_sid})


def create_front_door(
    *,
    auth_token: str,
    public_url: str,
    stream_url: str,
    directory: Directory,
    secrets: SecretStore,
    verifier: TotpVerifier,
    lockout: Lockout,
    registry: CallRegistry,
    clock: Callable[[], float] = time.time,
    mode: Literal["stream", "turns", "eleven"] = "stream",
    pin_tier: Tier = Tier.KNOWN,
    bridge: AgentBridge | None = None,
    wait_slice: float = 8.0,
    eleven: ElevenOptions | None = None,
    place_call: Callable[[str], Awaitable[str]] | None = None,  # rings a number, returns the call's SID
    callback_window: float = 120.0,
    callback_delay: float = 2.0,
    # False: a call from an admin's registered number is rung back at once, no PIN first. The
    # call-back to the number on record, answered with a key press, is then the whole proof.
    callback_pin: bool = True,
    callback_rings: tuple[int, float] = (4, 3600.0),  # PIN-free rings allowed per person per window
) -> FastAPI:
    if not auth_token:
        raise ValueError("auth_token is required: without it every signature could be forged")
    if mode not in ("stream", "turns", "eleven"):
        raise ValueError(f"unknown mode: {mode!r}")
    if mode in ("turns", "eleven") and bridge is None:
        raise ValueError(f'mode "{mode}" needs a bridge')
    if mode == "eleven" and eleven is None:
        raise ValueError('mode "eleven" needs its options')
    if not isinstance(pin_tier, Tier) or pin_tier <= Tier.ANONYMOUS:
        raise ValueError("pin_tier must be a tier above ANONYMOUS")
    base_url = public_url.rstrip("/")
    auth_action = base_url + AUTH_PATH
    operator_voice = turns.voice_for(directory, directory.operator())
    # Eleven mode keeps a job's result past the hang-up and can ring the caller back with it.
    results: ResultDesk | None = None
    if mode == "eleven":
        assert bridge is not None and eleven is not None
        results = ResultDesk(bridge=bridge, place_call=place_call, clock=clock, options=eleven.results)

    def hand_on(parent: ET.Element, call_sid: str) -> None:
        if mode in ("turns", "eleven"):
            turns.redirect(parent, base_url + turns.OPERATOR_PATH)
        else:
            _stream(parent, stream_url, call_sid)

    def proceed(call_sid: str) -> Response:
        root = ET.Element("Response")
        hand_on(root, call_sid)
        return _twiml(root)

    def gather_twiml(call_sid: str, prompt: str) -> Response:
        root = ET.Element("Response")
        gather = ET.SubElement(
            root,
            "Gather",
            {
                "input": "dtmf speech", "finishOnKey": "#", "timeout": "6", "speechTimeout": "auto",
                "hints": DIGIT_HINTS, "action": auth_action, "method": "POST",
            },
        )
        turns.say(gather, prompt, operator_voice)
        # No input: Twilio falls through to the next verb, at whatever tier the call already has.
        hand_on(root, call_sid)
        return _twiml(root)

    async def signed_form(request: Request) -> dict[str, str] | None:
        """The POST parameters exactly as received, or None if the signature does not hold."""
        form = await request.form()
        params = {name: value for name, value in form.items() if isinstance(value, str)}
        if len(params) != len(form):
            return None
        signature = request.headers.get("X-Twilio-Signature", "")
        if not valid_signature(auth_token, base_url + request.url.path, params, signature):
            return None
        return params

    def new_state(call_sid: str, params: dict[str, str]) -> CallState:
        from_number, to_number = params.get("From", ""), params.get("To", "")
        outbound = params.get("Direction", "").startswith("outbound")
        if outbound:
            # A call the switchboard placed: the person is at the far end, the line is ours.
            from_number, to_number = to_number, from_number
        person = directory.person_by_phone(from_number)
        # A number whose owner has a PIN is worth nothing until the PIN is given.
        trusted = person is not None and person.pin_hash is None
        return CallState(
            call_sid=call_sid,
            from_number=from_number,
            attestation=params.get("StirVerstat") or None,
            person=person,
            tier=Tier.KNOWN if trusted else Tier.ANONYMOUS,
            to_number=to_number,
            outbound=outbound,
        )

    def anonymous_state(call_sid: str, params: dict[str, str]) -> CallState:
        return CallState(
            call_sid=call_sid,
            from_number=params.get("From", ""),
            attestation=params.get("StirVerstat") or None,
            person=None,
            tier=Tier.ANONYMOUS,
            to_number=params.get("To", ""),
        )

    async def usable_secret(person: Person, call_sid: str, now: float) -> str | None:
        """The person's TOTP secret if there is one and it can be used; never raises."""
        try:
            secret = await secrets.totp_secret(person.username)
        except Exception as exc:  # SecretError or anything a store throws: carry on without it
            log.warning(
                "TOTP secret lookup failed for %r on call %r (%s); continuing without it",
                person.username, call_sid, type(exc).__name__,
            )
            return None
        if not secret:
            return None
        try:
            totp_code(secret, now)
        except ValueError:
            log.warning(
                "TOTP secret for %r is not valid base32 (call %r); continuing without it",
                person.username, call_sid,
            )
            return None
        return secret

    app = FastAPI(title="switchboard front door", docs_url=None, redoc_url=None, openapi_url=None)

    @app.post(STATUS_PATH)
    async def status(request: Request) -> Response:
        """Twilio's status callback: a call that has ended loses its state and its token."""
        params = await signed_form(request)
        if params is None:
            return Response(status_code=403)
        call_sid = params.get("CallSid", "")
        if call_sid and params.get("CallStatus", "") in ENDED:
            if results is not None:
                # before the state goes: a job still running, or never read out, outlives the call
                results.call_ended(call_sid, registry.get(call_sid), params.get("CallStatus", ""))
            if registry.end(call_sid):
                log.info("call ended: %s status=%s", call_sid, params.get("CallStatus"))
        return Response(status_code=204)

    @app.post(VOICE_PATH)
    async def voice(request: Request) -> Response:
        params = await signed_form(request)
        if params is None:
            return Response(status_code=403)
        call_sid = params.get("CallSid", "")
        if not call_sid:
            return Response(status_code=400)
        now = clock()
        state = new_state(call_sid, params)
        registry.put(state)
        person = state.person
        if person is not None and callback_for(state, now) is not None:
            return callback_twiml()
        if results is not None and results.placed(call_sid):
            return await result_call(state, now)
        if (
            not callback_pin
            and person is not None
            and wants_callback(state, person)
            and lockout.allowed(_lock_key(person), call_sid, now)
            and may_ring(_lock_key(person), now)
        ):
            log.info("call-back without a PIN for call %r", call_sid)
            return call_back(state, person, now, _CALLING_BACK_NO_PIN)
        if (
            person is not None
            and lockout.allowed(_lock_key(person), call_sid, now)
            and (
                person.pin_hash is not None
                or (person.tier >= Tier.ADMIN and await usable_secret(person, call_sid, now) is not None)
            )
        ):
            return gather_twiml(call_sid, _PROMPT)
        return proceed(call_sid)

    # Call-backs: a PIN given on a call from the person's number is half the proof, because the
    # number can be forged. Ringing the number back and getting an answer is the other half.
    # Only the very call the switchboard placed counts: its SID, to the number it dialled.
    callbacks: dict[str, tuple[str, str, float]] = {}  # placed call SID -> (lock key, number, good until)
    callback_tasks: set[asyncio.Task] = set()

    def callback_for(state: CallState, now: float) -> str | None:
        """The SID if this call is a live call-back the switchboard itself placed to this person."""
        entry = callbacks.get(state.call_sid)
        if entry is None or state.person is None or not state.outbound:
            return None
        key, number, until = entry
        if key != _lock_key(state.person) or number != state.from_number or until <= now:
            return None
        return state.call_sid

    def callback_twiml() -> Response:
        root = ET.Element("Response")
        gather = ET.SubElement(
            root, "Gather",
            {"input": "dtmf", "numDigits": "1", "timeout": "10", "action": base_url + CALLBACK_PATH, "method": "POST"},
        )
        turns.say(gather, _CALLBACK_PROMPT, operator_voice)
        ET.SubElement(root, "Hangup")  # nobody pressed anything: voicemail, or not the person
        return _twiml(root)

    async def ring_back(number: str, call_sid: str, key: str, until: float) -> None:
        assert place_call is not None
        await asyncio.sleep(callback_delay)
        try:
            placed = await place_call(number)
            if not placed:
                raise ValueError("no call SID")
            for old in [sid for sid, entry in callbacks.items() if entry[0] == key]:
                del callbacks[old]  # one outstanding call-back per person
            callbacks[placed] = (key, number, until)
            log.info("call-back placed for call %r", call_sid)
        except Exception as exc:
            log.error("call-back for call %r failed: %s", call_sid, type(exc).__name__)

    def wants_callback(state: CallState, person: Person) -> bool:
        return (
            place_call is not None
            and not state.outbound
            and state.tier < Tier.ADMIN <= person.tier
            and bool(state.from_number)
        )

    rings: dict[str, list[float]] = {}  # lock key -> when PIN-free call-backs were asked for

    def may_ring(key: str, now: float) -> bool:
        """Caller ID can be forged, so a forger could make the phone ring: keep that rare."""
        limit, window = callback_rings
        recent = [at for at in rings.get(key, []) if now - at < window]
        if len(recent) >= limit:
            rings[key] = recent
            return False
        rings[key] = recent + [now]
        return True

    def call_back(state: CallState, person: Person, now: float, line: str = _CALLING_BACK) -> Response:
        task = asyncio.create_task(
            ring_back(state.from_number, state.call_sid, _lock_key(person), now + callback_window)
        )
        callback_tasks.add(task)
        task.add_done_callback(callback_tasks.discard)
        root = ET.Element("Response")
        turns.say(root, line, operator_voice)
        ET.SubElement(root, "Hangup")
        return _twiml(root)

    @app.post(CALLBACK_PATH)
    async def callback(request: Request) -> Response:
        """The person answered the call-back and pressed a key: PIN earlier plus the phone now."""
        params = await signed_form(request)
        if params is None:
            return Response(status_code=403)
        call_sid = params.get("CallSid", "")
        state = registry.get(call_sid) if call_sid else None
        now = clock()
        if state is None or not params.get("Digits") or callback_for(state, now) is None:
            root = ET.Element("Response")
            ET.SubElement(root, "Hangup")
            return _twiml(root)
        del callbacks[call_sid]  # one call-back per PIN
        state.tier = max(state.tier, min(Tier.ADMIN, state.person.tier))
        state.authenticated = True
        registry.put(state)
        log.info("caller %r verified by call-back on call %r", state.person.username, call_sid)
        return await verified(state)

    # Result calls: a call the switchboard placed to bring back the result of a job. The PIN
    # on that very call (its SID, to the number dialled, inside the window) is the phone plus
    # the PIN, and grants at most the tier the job ran at. No session follows without it.

    def hang_up() -> Response:
        root = ET.Element("Response")
        ET.SubElement(root, "Hangup")
        return _twiml(root)

    def result_twiml(prompt: str) -> Response:
        root = ET.Element("Response")
        gather = ET.SubElement(
            root, "Gather",
            {
                "input": "dtmf speech", "finishOnKey": "#", "timeout": "10", "speechTimeout": "auto",
                "hints": DIGIT_HINTS, "action": auth_action, "method": "POST",
            },
        )
        turns.say(gather, prompt, operator_voice)
        ET.SubElement(root, "Hangup")  # nothing entered: voicemail, or not the person
        return _twiml(root)

    async def result_call(state: CallState, now: float) -> Response:
        """/twilio/voice for a call placed with a result: ask for the PIN, or hang up."""
        assert results is not None
        waiting = results.for_call(state)
        person = state.person
        if waiting is None or person is None:
            return hang_up()  # lapsed, already delivered, or not the call that was placed
        if not lockout.allowed(_lock_key(person), state.call_sid, now):
            results.auth_failed(state.call_sid)
            return hang_up()
        if person.pin_hash is None and await usable_secret(person, state.call_sid, now) is None:
            return hang_up()  # nothing to check the person against
        agent = turns.spoken_name(waiting.agent)
        return result_twiml(f"This is the switchboard with a result from {agent}. {_RESULT_PROMPT}")

    attempt_locks: dict[str, asyncio.Lock] = {}
    eleven_hand_off: Callable[[CallState], Awaitable[Response]] | None = None

    async def verified(state: CallState) -> Response:
        """Where a call goes once a PIN or code has been accepted on it."""
        if eleven_hand_off is None:
            return proceed(state.call_sid)
        # The operator's voice first; a result call goes straight to the agent whose result it is.
        state.agent = None if results is None else results.agent_for(state.call_sid)
        return await eleven_hand_off(state)

    async def auth(request: Request) -> Response:
        params = await signed_form(request)
        if params is None:
            return Response(status_code=403)
        call_sid = params.get("CallSid", "")
        if not call_sid:
            return Response(status_code=400)
        now = clock()
        state = registry.get(call_sid)
        if state is None:  # never saw /twilio/voice for this call: start from the signed From
            state = new_state(call_sid, params)
            registry.put(state)
        person = state.person
        placed_for_a_result = results is not None and results.placed(call_sid)
        if person is None:
            return hang_up() if placed_for_a_result else proceed(call_sid)
        if state.authenticated:
            return await verified(state)
        may_be_admin = person.tier >= Tier.ADMIN
        waiting: PendingResult | None = None
        if placed_for_a_result:
            waiting = results.for_call(state)
            if waiting is None:
                return hang_up()  # a result call that no longer counts gets no ordinary session either
            if not params.get("Digits"):
                # Speech on a call we placed may be a voicemail greeting. Only an utterance that is
                # nothing but a PIN's worth of digits is an attempt; anything else is asked once more.
                heard = only_digits(params.get("SpeechResult", ""))
                if heard is None or not valid_pin(heard):
                    state.unheard += 1
                    return result_twiml(_RESULT_PROMPT) if state.unheard < 2 else hang_up()
        elif not may_be_admin and person.pin_hash is None:
            return proceed(call_sid)
        digits = params.get("Digits") or digits_from_speech(params.get("SpeechResult", ""))
        # One attempt at a time per number: the limit check, secret lookup,
        # verification and failure record must not interleave across requests.
        async with attempt_locks.setdefault(_lock_key(person), asyncio.Lock()):
            refused = await attempt(state, person, digits, may_be_admin, now, waiting)
        if refused is not None:
            return refused
        if wants_callback(state, person):
            return call_back(state, person, now)
        # outside the lock: a hand-off can take seconds and is nobody else's business
        return await verified(state)

    async def attempt(
        state: CallState, person: Person, digits: str, may_be_admin: bool, now: float,
        waiting: PendingResult | None = None,
    ) -> Response | None:
        """Check one PIN or code. None once the call is verified, else the TwiML to answer with.

        ``waiting`` is set on a result call, and only there: a right PIN or code then grants
        the tier that job ran at (never more than the person's own), and a call that cannot
        be verified is hung up instead of carrying on unverified.
        """
        call_sid = state.call_sid
        if state.authenticated:
            return None
        on_result_call = waiting is not None and results is not None

        def unverified() -> Response:
            return hang_up() if on_result_call else proceed(call_sid)

        if not lockout.allowed(_lock_key(person), call_sid, now):
            if on_result_call:
                results.auth_failed(call_sid)
            return unverified()
        secret = await usable_secret(person, call_sid, now) if may_be_admin else None
        if secret is None and person.pin_hash is None:
            return unverified()  # nothing to check against: not the caller's failure
        granted: Tier | None = None
        if secret is not None:
            try:
                if verifier.verify(person.username, secret, digits, now):
                    granted = Tier.ADMIN
            except ValueError:
                log.warning("TOTP check could not run for %r on call %r", person.username, call_sid)
                if person.pin_hash is None:
                    return unverified()
        if granted is None and person.pin_hash is not None:
            # PBKDF2 is deliberately slow: keep it off the event loop.
            if await asyncio.to_thread(verify_pin, person.pin_hash, digits):
                granted = min(pin_tier, person.tier)
        if granted is not None and on_result_call:
            # Re-read under the lock: the call must still be the one placed for this result.
            if results.for_call(state) is not waiting:
                return hang_up()
            granted = min(person.tier, waiting.tier)  # PIN or code alike: never above the job's tier
            results.answered(call_sid)
        if granted is not None:
            lockout.record_success(_lock_key(person), call_sid, now)
            state.tier = max(state.tier, granted)
            state.authenticated = True
            registry.put(state)
            log.info("caller %r verified on call %r", person.username, call_sid)
            return None
        lockout.record_failure(_lock_key(person), call_sid, now)
        log.warning("wrong PIN or code for %r on call %r", person.username, call_sid)
        if on_result_call:
            results.auth_failed(call_sid)
            if lockout.allowed(_lock_key(person), call_sid, now):
                return result_twiml(_RESULT_RETRY_PROMPT)
            return hang_up()
        if lockout.allowed(_lock_key(person), call_sid, now):
            return gather_twiml(call_sid, _RETRY_PROMPT)
        return proceed(call_sid)

    app.post(AUTH_PATH)(auth)
    app.post(TOTP_PATH)(auth)

    if mode in ("turns", "eleven"):
        assert bridge is not None
        turns.add_turn_routes(
            app,
            base_url=base_url,
            directory=directory,
            registry=registry,
            bridge=bridge,
            signed_form=signed_form,
            anonymous_state=anonymous_state,
            wait_slice=wait_slice,
        )
    if mode == "eleven":
        assert bridge is not None and eleven is not None
        eleven_hand_off = add_eleven_routes(
            app,
            base_url=base_url,
            directory=directory,
            registry=registry,
            bridge=bridge,
            secrets=secrets,
            signed_form=signed_form,
            anonymous_state=anonymous_state,
            options=eleven,
            results=results,
        )
        app.state.results = results

    return app
