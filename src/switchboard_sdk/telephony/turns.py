"""Turn-based calls: Twilio's own speech recognition and synthesis (<Gather>/<Say>), no media stream.

    /twilio/operator -> /twilio/route -> /twilio/turn -> /twilio/said -> /twilio/wait -> /twilio/turn ...

Every route is a signed POST that returns TwiML. Everything about a call lives in
its ``CallState``; nothing about the caller's tier is ever put in TwiML, and what
the caller said is never echoed back or logged.
"""
from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol

from fastapi import FastAPI, Request, Response

from switchboard_sdk.agents.bridge import BridgeDenied
from switchboard_sdk.directory import OPERATOR_EXTENSION, Agent, Directory
from switchboard_sdk.telephony.spoken import only_digits
from switchboard_sdk.auth.tiers import Tier

if TYPE_CHECKING:  # frontdoor imports this module
    from switchboard_sdk.telephony.calls import CallRegistry, CallState

log = logging.getLogger(__name__)

OPERATOR_PATH = "/twilio/operator"
ROUTE_PATH = "/twilio/route"
TURN_PATH = "/twilio/turn"
SAID_PATH = "/twilio/said"
WAIT_PATH = "/twilio/wait"

#: Twilio text-to-speech voices. The operator always speaks in the first.
VOICES = (
    "Polly.Joanna-Neural",
    "Polly.Matthew-Neural",
    "Polly.Amy-Neural",
    "Polly.Brian-Neural",
    "Polly.Ruth-Neural",
    "Polly.Stephen-Neural",
    "Polly.Emma-Neural",
    "Polly.Gregory-Neural",
    "Polly.Kendra-Neural",
    "Polly.Arthur-Neural",
    "Polly.Danielle-Neural",
    "Polly.Joey-Neural",
    "Polly.Salli-Neural",
)

MAX_SILENCES = 2
STILL_WORKING_EVERY = 3
MAX_UTTERANCE = 2000

_HELP_WORDS = frozenset({"help", "list", "who"})
_OPERATOR_PHRASES = frozenset({"operator", "the operator", "back to operator", "back to the operator"})
_GOODBYE_PHRASES = frozenset({"goodbye", "good bye", "bye", "bye bye", "hang up"})
_WORD = re.compile(r"[^\W_]+")

# --- text for speech ------------------------------------------------------------------

_XML_ILLEGAL = re.compile("[^\t\n\r\x20-퟿-�\U00010000-\U0010ffff]")
_FENCE = re.compile(r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)", re.S)
_IMAGE_OR_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_REF_LINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
_LINE_PREFIX = re.compile(r"^\s*(?:>\s*)*(?:#{1,6}\s+|[-*+]\s+(?:\[[ xX]\]\s+)?)?")
_RULE = re.compile(r"^\s*(?:[-*_]\s*){3,}$|^\s*\|?[\s:|-]+\|?\s*$")
_EMPHASIS = re.compile(r"\*{1,3}|~~|`+|(?<![^\W_])_{1,3}|_{1,3}(?![^\W_])")
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
_MORE = "I have more if you want it."


def clean_for_speech(text: str) -> str:
    """Agent output (often markdown) as plain text fit to be spoken, whatever its length."""
    if not isinstance(text, str):
        return ""
    text = _XML_ILLEGAL.sub(" ", text)
    text = _FENCE.sub("\ncode omitted.\n", text)
    text = _IMAGE_OR_LINK.sub(r"\1", text)
    text = _REF_LINK.sub(r"\1", text)
    text = _URL.sub("a link", text)
    lines: list[str] = []
    for line in text.splitlines():
        if _RULE.match(line):
            continue
        line = _LINE_PREFIX.sub("", line, count=1)
        line = _EMPHASIS.sub("", line).replace("|", " ").replace("_", " ")
        line = " ".join(line.split())
        if not line:
            continue
        if line[-1] not in ".!?:;,":
            line += "."  # a line break is a pause when spoken
        lines.append(line)
    return " ".join(lines)


def shorten(out: str, limit: int, note: str = _MORE) -> str:
    """``out`` cut to ``limit`` characters at the end of a sentence, with ``note`` after the cut."""
    if len(out) <= limit:
        return out
    room = max(limit - len(note) - 1, 0)
    head = out[:room]
    ends = [m.end() for m in _SENTENCE_END.finditer(out[: room + 1]) if m.end() <= room]
    if ends:
        head = head[: ends[-1]]
    else:
        head = head[: head.rfind(" ")] if " " in head else head
        head = head.rstrip(" ,;:") + "." if head else ""
    return (head + " " + note).strip()[:limit]


def speakable(text: str, limit: int = 900) -> str:
    """Agent output (often markdown) as plain text fit for <Say>, at most ``limit`` characters."""
    return shorten(clean_for_speech(text), limit)


def spoken_name(name: str) -> str:
    return " ".join(re.sub(r"[-_]+", " ", _XML_ILLEGAL.sub(" ", name)).split())


def voice_for(directory: Directory, agent: Agent) -> str:
    """A fixed voice per extension: the operator gets the first, the others follow in extension order."""
    if agent.extension == OPERATOR_EXTENSION:
        return VOICES[0]
    others = sorted(
        (a.extension for a in directory.agents if a.extension != OPERATOR_EXTENSION),
        key=lambda ext: (int(ext), ext),
    )
    rank = others.index(agent.extension) if agent.extension in others else 0
    return VOICES[1 + rank % (len(VOICES) - 1)]


# --- TwiML ----------------------------------------------------------------------------


def twiml_response(root: ET.Element) -> Response:
    body = '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(root, encoding="unicode")
    return Response(content=body, media_type="application/xml")


def say(parent: ET.Element, text: str, voice: str) -> None:
    ET.SubElement(parent, "Say", {"voice": voice}).text = _XML_ILLEGAL.sub(" ", text)


def redirect(parent: ET.Element, url: str) -> None:
    ET.SubElement(parent, "Redirect", {"method": "POST"}).text = url


# --- who the caller asked for ---------------------------------------------------------


def match_agent(directory: Directory, utterance: str) -> tuple[Agent | None, bool]:
    """(the agent named in the utterance, whether the caller asked for help or the operator).

    The whole utterance is tried first, then every run of three, two and one
    consecutive words, left to right. The operator is never returned as a destination.
    """
    words = _WORD.findall(utterance.casefold())[:40]
    wants_help = any(word in _HELP_WORDS for word in words)
    candidates = [" ".join(words)]
    for size in (3, 2, 1):
        candidates += [" ".join(words[i : i + size]) for i in range(len(words) - size + 1)]
    for candidate in candidates:
        agent = directory.agent_by_name(candidate)
        if agent is None:
            continue
        if agent.extension == OPERATOR_EXTENSION:
            wants_help = True
            continue
        return agent, wants_help
    return None, wants_help


def resolve_agent(directory: Directory, digits: str, speech: str) -> tuple[Agent | None, bool]:
    """Who keyed digits or a spoken request names: (agent, whether help or the operator was asked for).

    Keyed digits are an extension. Speech that is nothing but digits is tried as an
    extension, then as a name. The operator is never returned: asking for it counts as
    asking for help.
    """
    agent: Agent | None = None
    wants_help = False
    if digits:
        agent = directory.agent_by_extension(digits)
    else:
        extension = only_digits(speech)
        if extension is not None:
            agent = directory.agent_by_extension(extension)
        if agent is None:
            agent, wants_help = match_agent(directory, speech)
    if agent is not None and agent.extension == OPERATOR_EXTENSION:
        return None, True
    return agent, wants_help


def _phrase(utterance: str) -> str:
    return " ".join(_WORD.findall(utterance.casefold()))


# --- routes ---------------------------------------------------------------------------


class Bridge(Protocol):
    """The part of ``switchboard_sdk.agents.bridge.AgentBridge`` the call loop uses."""

    def authorize(self, tier: Tier, agent: Any, in_conference: bool = False) -> Tier: ...

    def start_job(self, agent: Any, text: str, call_sid: str, tier: Tier, in_conference: bool = False) -> Any: ...

    def job(self, job_id: str) -> Any: ...

    async def wait(self, job_id: str) -> Any: ...


def add_turn_routes(
    app: FastAPI,
    *,
    base_url: str,
    directory: Directory,
    registry: "CallRegistry",
    bridge: Bridge,
    signed_form: Callable[[Request], Awaitable[dict[str, str] | None]],
    anonymous_state: Callable[[str, dict[str, str]], "CallState"],
    wait_slice: float = 8.0,
) -> None:
    operator = directory.operator()
    operator_voice = voice_for(directory, operator)
    by_name = {agent.name: agent for agent in directory.agents}

    def url(path: str) -> str:
        return base_url + path

    def go(path: str, *lines: str, voice: str = operator_voice) -> Response:
        root = ET.Element("Response")
        for line in lines:
            say(root, line, voice)
        redirect(root, url(path))
        return twiml_response(root)

    def hangup(line: str) -> Response:
        root = ET.Element("Response")
        say(root, line, operator_voice)
        ET.SubElement(root, "Hangup")
        return twiml_response(root)

    def listen(action: str, lines: tuple[str, ...], voice: str, extra: dict[str, str]) -> Response:
        root = ET.Element("Response")
        attrs = {
            "input": "speech dtmf", "timeout": "6", "speechTimeout": "auto",
            "action": url(action), "method": "POST", **extra,
        }
        gather = ET.SubElement(root, "Gather", attrs)
        for line in lines:
            say(gather, line, voice)
        # Nothing heard: Twilio falls through to here, and the action sees an empty result.
        redirect(root, url(action))
        return twiml_response(root)

    def ask_who(*lines: str) -> Response:
        return listen(ROUTE_PATH, lines, operator_voice, {"finishOnKey": "#"})

    def reachable(state: "CallState") -> list[Agent]:
        out = []
        for agent in directory.agents:
            if agent.extension == OPERATOR_EXTENSION:
                continue
            try:
                bridge.authorize(state.tier, agent)
            except BridgeDenied:
                continue
            out.append(agent)
        return out

    def current_agent(state: "CallState") -> Agent | None:
        agent = by_name.get(state.agent) if state.agent else None
        if agent is None or agent.extension == OPERATOR_EXTENSION:
            return None
        return agent

    async def enter(request: Request) -> tuple[Response | None, Any, dict[str, str]]:
        params = await signed_form(request)
        if params is None:
            return Response(status_code=403), None, {}
        call_sid = params.get("CallSid", "")
        if not call_sid:
            return Response(status_code=400), None, {}
        state = registry.get(call_sid)
        if state is None:  # a call the front door never saw proves nothing about its caller
            state = anonymous_state(call_sid, params)
            registry.put(state)
        return None, state, params

    @app.post(OPERATOR_PATH)
    async def operator_route(request: Request) -> Response:
        refused, state, _ = await enter(request)
        if refused is not None:
            return refused
        state.agent = None
        state.job_id = None
        state.silences = 0
        state.waits = 0
        if state.tier <= Tier.ANONYMOUS:
            return hangup("Sorry, this line is for registered callers only. Goodbye.")
        return ask_who("Operator. Who would you like to speak to? Say a name, or key an extension and press pound.")

    @app.post(ROUTE_PATH)
    async def route(request: Request) -> Response:
        refused, state, params = await enter(request)
        if refused is not None:
            return refused
        if state.tier <= Tier.ANONYMOUS:
            return go(OPERATOR_PATH)
        digits = params.get("Digits", "").strip()
        speech = params.get("SpeechResult", "").strip()[:MAX_UTTERANCE]
        if not digits and not speech:
            state.silences += 1
            if state.silences >= MAX_SILENCES:
                return hangup("I did not hear anything. Goodbye.")
            return ask_who("I did not hear anything. Who would you like to speak to?")
        state.silences = 0

        # the operator is never a destination here: the caller is already talking to it
        agent, wants_help = resolve_agent(directory, digits, speech)

        if agent is None:
            if not wants_help:
                return ask_who("Sorry, I did not find anyone by that name. Who would you like to speak to?")
            lines = [
                f"{spoken_name(a.name)}, extension {' '.join(a.extension)}. {speakable(a.capabilities, 200)}"
                for a in reachable(state)
            ]
            if not lines:
                return ask_who("There is nobody you can reach at the moment. Say goodbye to hang up.")
            return ask_who("You can reach:", *lines, "Who would you like to speak to?")

        name = spoken_name(agent.name)
        try:
            bridge.authorize(state.tier, agent)
        except BridgeDenied:
            log.info("call %r may not reach agent %r", state.call_sid, agent.name)
            return go(OPERATOR_PATH, f"You are not permitted to reach {name}.")
        state.agent = agent.name
        state.job_id = None
        state.waits = 0
        log.info("call %r connected to agent %r", state.call_sid, agent.name)
        return go(TURN_PATH, f"Connecting you to {name}.")

    def take_turn(agent: Agent, *lines: str) -> Response:
        return listen(SAID_PATH, lines, voice_for(directory, agent), {"numDigits": "1"})

    @app.post(TURN_PATH)
    async def turn(request: Request) -> Response:
        refused, state, _ = await enter(request)
        if refused is not None:
            return refused
        agent = current_agent(state)
        if state.tier <= Tier.ANONYMOUS or agent is None:
            return go(OPERATOR_PATH)
        return take_turn(agent)

    @app.post(SAID_PATH)
    async def said(request: Request) -> Response:
        refused, state, params = await enter(request)
        if refused is not None:
            return refused
        agent = current_agent(state)
        if state.tier <= Tier.ANONYMOUS or agent is None:
            return go(OPERATOR_PATH)
        digits = params.get("Digits", "").strip()
        text = params.get("SpeechResult", "").strip()[:MAX_UTTERANCE]
        phrase = _phrase(text)
        if digits == "0" or phrase in _OPERATOR_PHRASES:
            return go(OPERATOR_PATH)
        if phrase in _GOODBYE_PHRASES:
            return hangup("Goodbye.")
        if not phrase:
            if digits:  # a stray key other than 0
                return go(TURN_PATH)
            state.silences += 1
            if state.silences >= MAX_SILENCES:
                return go(OPERATOR_PATH, "Returning you to the operator.")
            return take_turn(agent, "Are you still there?")
        state.silences = 0
        voice = voice_for(directory, agent)
        running = bridge.job(state.job_id) if state.job_id else None
        if running is not None and running.status == "running":
            return go(WAIT_PATH)  # a repeated webhook must not start the same request twice
        try:
            job = bridge.start_job(agent, text, state.call_sid, state.tier)
        except BridgeDenied:
            log.info("call %r may not reach agent %r", state.call_sid, agent.name)
            return go(OPERATOR_PATH, f"You are not permitted to reach {spoken_name(agent.name)}.")
        state.job_id = job.id
        state.waits = 0
        return go(WAIT_PATH, "One moment.", voice=voice)

    @app.post(WAIT_PATH)
    async def wait(request: Request) -> Response:
        refused, state, _ = await enter(request)
        if refused is not None:
            return refused
        if state.tier <= Tier.ANONYMOUS:
            return go(OPERATOR_PATH)
        job = bridge.job(state.job_id) if state.job_id else None
        if job is None:
            state.job_id = None
            return go(TURN_PATH)
        agent = by_name.get(job.agent) or operator
        voice = voice_for(directory, agent)
        if job.status == "running":
            try:
                # The slice ending must not end the job: only this wait is abandoned.
                await asyncio.wait_for(asyncio.shield(bridge.wait(job.id)), timeout=wait_slice)
            except asyncio.TimeoutError:
                pass
            except Exception as exc:
                log.warning("waiting on a job failed on call %r (%s)", state.call_sid, type(exc).__name__)
        if job.status == "running":
            state.waits += 1
            root = ET.Element("Response")
            if state.waits % STILL_WORKING_EVERY == 0:
                say(root, "Still working on it.", voice)
            ET.SubElement(root, "Pause", {"length": "1"})
            redirect(root, url(WAIT_PATH))
            return twiml_response(root)
        state.job_id = None
        state.waits = 0
        if job.status != "done":
            # job.error can name hosts and exception text; it is for logs upstream, not for the caller.
            log.warning("job for agent %r on call %r ended %s (%s)", job.agent, state.call_sid, job.status,
                        (job.error or "").split(":")[0])
            return go(TURN_PATH, "Sorry, I could not get an answer to that. Please try again.", voice=voice)
        reply = speakable(job.text) or "I have nothing to say to that."
        return go(TURN_PATH, reply, voice=voice)
