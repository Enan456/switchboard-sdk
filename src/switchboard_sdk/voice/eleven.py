"""Eleven mode: after the PIN or code, the live call goes to an ElevenLabs voice agent.

    /twilio/auth ok -> register-call at ElevenLabs -> its TwiML, returned as it came
    voice agent -> /twilio/eleven/connect | task | task/check | task/callback   (tool webhooks)
    task while with the operator -> the operator's own backing agent, when it has an endpoint
    connect -> Twilio call update -> /twilio/eleven/resume -> register-call for the new target
    ElevenLabs routine -> /twilio/eleven/callback/request | status | missed   (shared secret only)

A job whose call ends before its result was read out is kept (``switchboard_sdk.voice.results``)
and attached to the caller's next hand-off to the same agent, whether they ring in
or answer the call that brings it back.

The voice agent only talks. Who the caller is, their tier and whom they may reach
are decided here from the ``CallState`` the call token names; nothing in a tool
request's body is believed. When ElevenLabs cannot take a call, the call carries
on in the turn-based flow (``switchboard_sdk.telephony.turns``).

Log lines name the call, agent, tier, duration and outcome. Tokens, secrets, phone
numbers and what was asked or answered are never logged.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_urlsafe
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from switchboard_sdk.telephony import turns
from switchboard_sdk.agents.bridge import BridgeDenied
from switchboard_sdk.directory import OPERATOR_EXTENSION, Agent, Directory
from switchboard_sdk.voice.results import PendingResult, ResultDesk, ResultOptions
from switchboard_sdk.secrets import ElevenLabsCredentials, SecretError, SecretStore
from switchboard_sdk.auth.tiers import Tier

if TYPE_CHECKING:  # frontdoor imports this module
    from switchboard_sdk.telephony.calls import CallRegistry, CallState

log = logging.getLogger(__name__)

REGISTER_URL = "https://api.elevenlabs.io/v1/convai/twilio/register-call"
TWILIO_API = "https://api.twilio.com/2010-04-01"

RESUME_PATH = "/twilio/eleven/resume"
CONNECT_PATH = "/twilio/eleven/connect"
TASK_PATH = "/twilio/eleven/task"
CHECK_PATH = "/twilio/eleven/task/check"
CALLBACK_TOOL_PATH = "/twilio/eleven/task/callback"  # the caller asks to be rung when the job is done
# What the ElevenLabs routine calls. Under /twilio/ because the public route forwards nothing else.
RESULT_REQUEST_PATH = "/twilio/eleven/callback/request"
RESULT_STATUS_PATH = "/twilio/eleven/callback/status"
RESULT_MISSED_PATH = "/twilio/eleven/callback/missed"

SECRET_HEADER = "X-Switchboard-Secret"
TOKEN_HEADER = "X-Call-Token"

RESULT_LIMIT = 1500
MAX_BODY = 16_384
_SHORTENED = "The rest of the answer was shortened."
_NOTHING = "The agent finished and had nothing to add."
_OPERATOR_NAME = "operator"


class ElevenConfigError(ValueError):
    """The ElevenLabs agent map is invalid; the message names the problem."""


@dataclass(frozen=True)
class ElevenConfig:
    """Which ElevenLabs agent speaks for the operator and for each directory agent."""

    operator: str | None
    agents: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: object) -> "ElevenConfig":
        if not isinstance(data, dict):
            raise ElevenConfigError("config must be an object with operator and agents")
        operator = data.get("operator")
        if operator is not None and (not isinstance(operator, str) or not operator):
            raise ElevenConfigError("operator must be an ElevenLabs agent id")
        agents = data.get("agents")
        if not isinstance(agents, dict):
            raise ElevenConfigError("agents must be an object of directory agent name to ElevenLabs agent id")
        for name, agent_id in agents.items():
            if not isinstance(agent_id, str) or not agent_id:
                raise ElevenConfigError(f"agents[{name!r}] must be an ElevenLabs agent id")
        return cls(operator=operator, agents=dict(agents))

    @classmethod
    def load(cls, path: str | Path) -> "ElevenConfig":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ElevenConfigError(f"{path}: invalid JSON: {exc}") from exc
        try:
            return cls.from_dict(data)
        except ElevenConfigError as exc:
            raise ElevenConfigError(f"{path}: {exc}") from None

    def agent_id(self, name: str | None) -> str | None:
        """The ElevenLabs agent for a directory agent name; ``None`` asks for the operator's."""
        return self.operator if name is None else self.agents.get(name)


@dataclass
class ElevenOptions:
    config: ElevenConfig
    http: httpx.AsyncClient | None = None  # reaches ElevenLabs and Twilio's REST API
    register_timeout: float = 6.0  # all of a hand-off; Twilio gives a webhook 15 s
    connect_delay: float = 1.5  # lets the voice agent say "connecting you" before the call moves
    default_wait: float = 15.0
    max_wait: float = 20.0
    secret_ttl: float = 300.0  # how long the ElevenLabs credentials are kept between reads
    monotonic: Callable[[], float] = time.monotonic
    results: ResultOptions = field(default_factory=ResultOptions)  # results kept past a hang-up


class _HandOffError(Exception):
    """A hand-off could not be made. The message is safe to log."""


@dataclass
class _Started:
    job_id: str
    at: float


def wait_seconds(body: Mapping[str, Any], default: float, cap: float) -> float:
    """How long a check may wait: the body's ``wait_seconds`` within 0..cap, else ``default``."""
    asked = body.get("wait_seconds")
    if isinstance(asked, bool) or not isinstance(asked, (int, float)) or math.isnan(asked):
        asked = default
    return float(min(max(asked, 0.0), cap))


def _tier_name(tier: Tier) -> str:
    return "admin" if tier >= Tier.ADMIN else "known"


def _same(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def _refused(reason: str) -> dict[str, str]:
    return {"status": "refused", "reason": reason}


def call_agent(directory: Directory, state: "CallState") -> Agent | None:
    """The agent a call is with; None for the operator."""
    if not state.agent:
        return None
    for agent in directory.agents:
        if agent.name == state.agent:
            return None if agent.extension == OPERATOR_EXTENSION else agent
    return None


class ToolGate:
    """Decides which call a voice agent's tool request belongs to.

    Every tool endpoint goes through ``check``: the shared secret in
    ``X-Switchboard-Secret`` proves the request comes from our ElevenLabs tools, and
    the token in ``X-Call-Token`` names one verified call. Identity and tier come
    from that call's state alone; nothing in the body is believed.
    """

    def __init__(
        self,
        secrets: SecretStore,
        registry: "CallRegistry",
        *,
        secret_ttl: float = 300.0,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._secrets = secrets
        self._registry = registry
        self._ttl = secret_ttl
        self._monotonic = monotonic
        self._credentials: ElevenLabsCredentials | None = None
        self._read_at = 0.0

    async def credentials(self) -> ElevenLabsCredentials:
        now = self._monotonic()
        if self._credentials is None or now - self._read_at > self._ttl:
            try:
                self._credentials, self._read_at = await self._secrets.elevenlabs(), now
            except Exception as exc:
                if self._credentials is None:
                    raise
                log.warning("ElevenLabs credentials could not be re-read (%s); using the last ones", type(exc).__name__)
        return self._credentials

    async def _secret(self, request: Request) -> Response | None:
        """The refusal, unless the request carries the shared secret (compared in constant time)."""
        try:
            creds = await self.credentials()
        except Exception as exc:
            log.error("eleven tool call: the tool secret could not be read (%s)", type(exc).__name__)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        if not _same(request.headers.get(SECRET_HEADER, ""), creds.tool_secret):
            log.warning("eleven tool call refused: wrong or missing secret")
            return JSONResponse({"status": "unauthorized"}, status_code=401)
        return None

    @staticmethod
    async def _body(request: Request) -> dict[str, Any]:
        raw = await request.body()
        try:
            body = json.loads(raw) if len(raw) <= MAX_BODY else None
        except ValueError:
            body = None
        return body if isinstance(body, dict) else {}

    async def check_secret(self, request: Request) -> tuple[Response | None, dict[str, Any]]:
        """(refusal, the JSON body) for a request that belongs to no call: the shared secret alone."""
        refusal = await self._secret(request)
        if refusal is not None:
            return refusal, {}
        return None, await self._body(request)

    async def check(self, request: Request) -> tuple[Response | None, Any, dict[str, Any]]:
        """(refusal, the call the token names, the JSON body). Identity comes from the token alone."""
        refusal = await self._secret(request)
        if refusal is not None:
            return refusal, None, {}
        token = request.headers.get(TOKEN_HEADER, "")
        state = self._registry.by_token(token) if token else None
        if (
            state is None
            or not state.authenticated
            or state.tier <= Tier.ANONYMOUS
            or state.eleven_token is None
            or not _same(token, state.eleven_token)
        ):
            log.warning("eleven tool call refused: no verified call for that token")
            return JSONResponse({"status": "forbidden"}, status_code=403), None, {}
        return None, state, await self._body(request)


def add_eleven_routes(
    app: FastAPI,
    *,
    base_url: str,
    directory: Directory,
    registry: "CallRegistry",
    bridge: turns.Bridge,
    secrets: SecretStore,
    signed_form: Callable[[Request], Awaitable[dict[str, str] | None]],
    anonymous_state: Callable[[str, dict[str, str]], "CallState"],
    options: ElevenOptions,
    results: ResultDesk,
) -> Callable[["CallState"], Awaitable[Response]]:
    """Add the eleven routes and return the hand-off: ``await hand_off(state)`` is the TwiML to answer with."""
    config = options.config
    http = options.http or httpx.AsyncClient()
    monotonic = options.monotonic
    operator_voice = turns.voice_for(directory, directory.operator())

    running: dict[tuple[str, str], str] = {}  # (call sid, agent name) -> job id
    latest: dict[str, _Started] = {}  # call sid -> its most recent job
    pending: dict[str, tuple[asyncio.Task, str | None]] = {}  # call sid -> redirect, target to go back to
    background: set[asyncio.Task] = set()

    gate = ToolGate(secrets, registry, secret_ttl=options.secret_ttl, monotonic=monotonic)
    eleven_credentials = gate.credentials
    tool_call = gate.check

    def agent_of(state: "CallState") -> Agent | None:
        return call_agent(directory, state)

    def label(agent: Agent | None) -> str:
        return _OPERATOR_NAME if agent is None else agent.name

    def spoken(agent: Agent | None) -> str:
        return "the operator" if agent is None else turns.spoken_name(agent.name)

    async def operator_backing() -> Agent | None:
        """The directory's operator agent when an endpoint is stored for it, else None.

        The operator is a voice with or without a backing agent behind it. Whether one
        is there is read from the secret store each time, so adding or removing the
        endpoint needs no restart.
        """
        operator = directory.operator()
        try:
            await secrets.agent_endpoint(operator.name)
        except Exception as exc:
            if not isinstance(exc, SecretError):
                log.warning("eleven task: the operator's endpoint could not be read (%s)", type(exc).__name__)
            return None
        return operator

    def turns_twiml(agent: Agent | None) -> Response:
        """Carry on in the turn-based flow, with the operator or the agent the call is with."""
        root = ET.Element("Response")
        if agent is None:
            turns.redirect(root, base_url + turns.OPERATOR_PATH)
        else:
            turns.say(root, f"Connecting you to {spoken(agent)}.", operator_voice)
            turns.redirect(root, base_url + turns.TURN_PATH)
        return turns.twiml_response(root)

    async def hand_off(state: "CallState") -> Response:
        """Give the call to the ElevenLabs agent of its current target, or fall back to turns."""
        started = monotonic()
        agent = agent_of(state)
        if agent is not None:
            try:
                bridge.authorize(state.tier, agent)
            except BridgeDenied:
                agent = None
        state.agent = None if agent is None else agent.name
        name, tier = label(agent), _tier_name(state.tier)
        try:
            agent_id = config.agent_id(state.agent)
            if agent_id is None:
                raise _HandOffError("no ElevenLabs agent configured")
            person = state.person
            # A result this caller left with this agent travels with the hand-off: check_task finds it.
            waiting = None if agent is None else results.claim(state, agent.name)
            if waiting is not None:
                running[(state.call_sid, agent.name)] = waiting.job_id
                latest[state.call_sid] = _Started(waiting.job_id, started)
            token = token_urlsafe(24)
            registry.set_token(state, token)  # the old token, if any, stops working here
            body = {
                "agent_id": agent_id,
                "from_number": state.from_number,
                "to_number": state.to_number,
                "direction": "inbound",
                "conversation_initiation_client_data": {
                    "dynamic_variables": {
                        "caller_name": (person.display_name or person.username) if person else "caller",
                        "caller_tier": tier,
                        "agent_name": name,
                        "pending_result": "no" if waiting is None else "yes",
                        "secret__call_token": token,
                    }
                },
            }
            async with asyncio.timeout(options.register_timeout):
                creds = await eleven_credentials()
                response = await http.post(
                    REGISTER_URL, headers={"xi-api-key": creds.api_key}, json=body, timeout=options.register_timeout
                )
            if response.status_code != 200:
                raise _HandOffError(f"register-call status {response.status_code}")
            twiml = response.content
            if b"<Response" not in twiml:
                raise _HandOffError("register-call did not return TwiML")
        except Exception as exc:
            registry.clear_token(state)
            reason = str(exc) if isinstance(exc, _HandOffError) else type(exc).__name__
            log.error(
                "eleven hand-off: call=%r agent=%s tier=%s duration=%.2fs outcome=failed (%s); continuing in turns",
                state.call_sid, name, tier, monotonic() - started, reason,
            )
            return turns_twiml(agent)
        log.info(
            "eleven hand-off: call=%r agent=%s tier=%s duration=%.2fs outcome=ok",
            state.call_sid, name, tier, monotonic() - started,
        )
        return Response(content=twiml, media_type="application/xml")

    def keep(task: asyncio.Task) -> None:
        background.add(task)
        task.add_done_callback(background.discard)

    async def redirect_later(state: "CallState", wanted: str | None, previous: str | None) -> None:
        """Move the live call to /twilio/eleven/resume once the voice agent has had its say."""
        try:
            await asyncio.sleep(options.connect_delay)
            creds = await secrets.twilio_credentials()
            response = await http.post(
                f"{TWILIO_API}/Accounts/{quote(creds.account_sid, safe='')}/Calls/{quote(state.call_sid, safe='')}.json",
                data={"Url": base_url + RESUME_PATH, "Method": "POST"},
                auth=(creds.account_sid, creds.auth_token),
                timeout=10.0,
            )
            if not 200 <= response.status_code < 300:
                raise _HandOffError(f"status {response.status_code}")
        except Exception as exc:
            reason = str(exc) if isinstance(exc, _HandOffError) else type(exc).__name__
            log.error("eleven connect: call=%r redirect failed (%s); the call stays where it was", state.call_sid, reason)
            if state.agent == wanted:  # the caller is still with the previous voice
                state.agent = previous
        finally:
            if pending.get(state.call_sid, (None, None))[0] is asyncio.current_task():
                del pending[state.call_sid]

    def schedule_redirect(state: "CallState", previous: str | None) -> None:
        earlier = pending.pop(state.call_sid, None)
        if earlier is not None:
            earlier[0].cancel()
            previous = earlier[1]  # the voice the caller is actually still with
        task = asyncio.create_task(redirect_later(state, state.agent, previous))
        pending[state.call_sid] = (task, previous)
        keep(task)

    async def watch(job_id: str, call_sid: str, agent: str, tier: str, started: float) -> None:
        try:
            job = await bridge.wait(job_id)
        except Exception as exc:
            log.warning("eleven task finish: call=%r agent=%s tier=%s outcome=unknown (%s)", call_sid, agent, tier,
                        type(exc).__name__)
            return
        # job.error can name hosts and exception text: only its leading class name is logged
        detail = "" if job.status == "done" else f" ({(job.error or '').split(':')[0] or job.status})"
        log.log(
            logging.INFO if job.status == "done" else logging.WARNING,
            "eleven task finish: call=%r agent=%s tier=%s duration=%.1fs outcome=%s%s",
            call_sid, agent, tier, monotonic() - started, job.status, detail,
        )

    @app.post(RESUME_PATH)
    async def resume(request: Request) -> Response:
        params = await signed_form(request)
        if params is None:
            return Response(status_code=403)
        call_sid = params.get("CallSid", "")
        if not call_sid:
            return Response(status_code=400)
        state = registry.get(call_sid)
        if state is None:  # a call the front door never saw proves nothing about its caller
            state = anonymous_state(call_sid, params)
            registry.put(state)
        if not state.authenticated or state.tier <= Tier.ANONYMOUS:
            return turns_twiml(None)
        return await hand_off(state)

    @app.post(CONNECT_PATH)
    async def connect(request: Request) -> Response:
        refusal, state, body = await tool_call(request)
        if refusal is not None:
            return refusal
        tier = _tier_name(state.tier)

        def refuse(reason: str, agent: str = "-") -> Response:
            log.info("eleven connect: call=%r agent=%s tier=%s outcome=refused", state.call_sid, agent, tier)
            return JSONResponse(_refused(reason))

        target = body.get("target")
        text = target.strip()[: turns.MAX_UTTERANCE] if isinstance(target, str) else ""
        if not text:
            return refuse("I did not catch who you want to speak to.")
        keyed = text if text.isascii() and text.isdigit() else ""
        agent, wants_operator = turns.resolve_agent(directory, keyed, "" if keyed else text)
        if agent is None and not wants_operator:
            return refuse("I did not find anyone by that name.")
        name = spoken(agent)
        if agent is not None:
            try:
                bridge.authorize(state.tier, agent)  # the rule /twilio/route applies
            except BridgeDenied:
                return refuse(f"You are not permitted to reach {name}.", agent.name)
        if config.agent_id(None if agent is None else agent.name) is None:
            return refuse(f"{name} cannot be reached on this line right now.", label(agent))
        if agent_of(state) is agent:
            return refuse(f"You are already speaking with {name}.", label(agent))
        previous = state.agent
        state.agent = None if agent is None else agent.name
        schedule_redirect(state, previous)
        log.info("eleven connect: call=%r agent=%s tier=%s outcome=connecting", state.call_sid, label(agent), tier)
        return JSONResponse({"status": "connecting", "target": name})

    @app.post(TASK_PATH)
    async def task(request: Request) -> Response:
        refusal, state, body = await tool_call(request)
        if refusal is not None:
            return refusal
        tier = _tier_name(state.tier)
        agent = agent_of(state)
        who = label(agent)  # "operator" in the log, whatever the operator's agent is called

        def answer(outcome: dict[str, str]) -> Response:
            log.info("eleven task start: call=%r agent=%s tier=%s outcome=%s", state.call_sid, who, tier,
                     outcome["status"])
            return JSONResponse(outcome)

        # With the operator, the task goes to the operator's own backing agent, if it has one.
        target = agent if agent is not None else await operator_backing()
        if target is None:
            return answer(_refused("The operator does not take requests. Ask to be connected to an agent first."))
        asked = body.get("request")
        text = asked.strip()[: turns.MAX_UTTERANCE] if isinstance(asked, str) else ""
        if not text:
            return answer(_refused("I did not catch what you want done."))
        name = spoken(agent)
        denied = _refused(f"You are not permitted to reach {name}.")
        try:
            # The same rule as for any agent: tier known needs the directory to open the operator to it.
            bridge.authorize(state.tier, target)
        except BridgeDenied:
            return answer(denied)
        key = (state.call_sid, target.name)
        current = bridge.job(running[key]) if key in running else None
        if current is not None and current.status == "running":
            return answer({"status": "busy", "detail": f"{name} is still working on the last request."})
        try:
            # start_job states the tier in a system message and keys the session by call, agent and tier
            job = bridge.start_job(target, text, state.call_sid, state.tier)
        except BridgeDenied:
            return answer(denied)
        now = monotonic()
        running[key] = job.id
        latest[state.call_sid] = _Started(job.id, now)
        if agent is not None:  # a job given to the operator's backing agent is not kept past the call (yet)
            results.started(state.call_sid, agent.name, job.id, state.tier)
        keep(asyncio.create_task(watch(job.id, state.call_sid, who, tier, now)))
        return answer({"status": "started"})

    @app.post(CHECK_PATH)
    async def check(request: Request) -> Response:
        refusal, state, body = await tool_call(request)
        if refusal is not None:
            return refusal
        started = latest.get(state.call_sid)
        job = bridge.job(started.job_id) if started is not None else None
        if started is None or job is None:
            return JSONResponse({"status": "none"})
        if job.status == "running":
            patience = wait_seconds(body, options.default_wait, options.max_wait)
            try:
                # The wait ending must not end the job: only this wait is abandoned.
                await asyncio.wait_for(asyncio.shield(bridge.wait(job.id)), timeout=patience)
            except asyncio.TimeoutError:
                pass
            except Exception as exc:
                log.warning("waiting on a job failed on call %r (%s)", state.call_sid, type(exc).__name__)
        if job.status == "running":
            return JSONResponse({"status": "running", "elapsed_seconds": int(monotonic() - started.at)})
        # From here the caller is told how it ended: that, and nothing earlier, is delivery.
        results.checked(state.call_sid, job.id)
        if job.status != "done":
            return JSONResponse({"status": "failed", "detail": "the agent did not answer"})
        result = turns.shorten(turns.clean_for_speech(job.text), RESULT_LIMIT, _SHORTENED)
        return JSONResponse({"status": "done", "result": result or _NOTHING})

    @app.post(CALLBACK_TOOL_PATH)
    async def call_me_back(request: Request) -> Response:
        """The caller asked to be rung when this call's job is done. Nothing in the body is read."""
        refusal, state, _ = await tool_call(request)
        if refusal is not None:
            return refusal
        agent = agent_of(state)
        outcome = "none" if agent is None else results.mark(state.call_sid, agent.name)
        log.info("eleven task call-back: call=%r agent=%s tier=%s outcome=%s", state.call_sid, label(agent),
                 _tier_name(state.tier), "will_call_back" if outcome == "ok" else "refused")
        if outcome == "ok":
            return JSONResponse({"status": "will_call_back"})
        return JSONResponse(_refused({
            "unavailable": "I cannot call back from this line. The result will be waiting on your next call.",
            "finished": "That task has already finished. Check it now.",
        }.get(outcome, "There is no task running here to call you back about.")))

    async def fire_routine(waiting: PendingResult) -> bool:
        """Hand the retries to the ElevenLabs routine, if one is configured. False: drive them here."""
        creds = await eleven_credentials()
        if not creds.routine_webhook_url or not creds.routine_webhook_secret:
            return False
        response = await http.post(
            creds.routine_webhook_url,
            headers={"X-Webhook-Secret": creds.routine_webhook_secret},
            # caller_ref stands for the person: no number and no name leaves the switchboard
            json={"task_id": waiting.task_id, "agent": waiting.agent, "caller_ref": waiting.caller_ref},
            timeout=10.0,
        )
        if not 200 <= response.status_code < 300:
            log.error("result routine: task=%s agent=%s outcome=refused (status %d)", waiting.task_id,
                      waiting.agent, response.status_code)
            return False
        return True

    results.routine = fire_routine

    @app.post(RESULT_REQUEST_PATH)
    async def result_request(request: Request) -> Response:
        refusal, body = await gate.check_secret(request)
        if refusal is not None:
            return refusal
        return JSONResponse({"status": await results.request(body.get("task_id"), body.get("caller_ref"))})

    @app.post(RESULT_STATUS_PATH)
    async def result_status(request: Request) -> Response:
        refusal, body = await gate.check_secret(request)
        if refusal is not None:
            return refusal
        return JSONResponse({"outcome": results.outcome(body.get("task_id"))})

    @app.post(RESULT_MISSED_PATH)
    async def result_missed(request: Request) -> Response:
        refusal, body = await gate.check_secret(request)
        if refusal is not None:
            return refusal
        results.note_missed(body.get("task_id"))  # a hook for posting to chat later
        return JSONResponse({"status": "noted"})

    return hand_off
