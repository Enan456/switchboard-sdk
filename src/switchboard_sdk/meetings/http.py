"""HTTP for meetings: the bot layer's webhook and the phone voice agents' two tools.

    POST /meet/webhook               bot layer -> us, signed; not under /twilio/, so the
                                     public route does not forward it (intended)
    POST /twilio/eleven/meet/join    voice agent tool, body {"meeting": "<code as heard>"}
    POST /twilio/eleven/meet/leave   voice agent tool, body {}

The tools use the same check as the other ``/twilio/eleven/*`` tools
(``switchboard_sdk.voice.eleven.ToolGate``): the caller, their tier and the agent they are
with come from the call the token names; nothing in the body is believed.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from switchboard_sdk.directory import Directory
from switchboard_sdk.voice.eleven import ToolGate, call_agent
from switchboard_sdk.meetings.manager import MeetError, MeetingManager
from switchboard_sdk.meetings.bot import SIGNATURE_HEADER, verified_payload
from switchboard_sdk.auth.tiers import Tier

log = logging.getLogger(__name__)

WEBHOOK_PATH = "/meet/webhook"
JOIN_PATH = "/twilio/eleven/meet/join"
LEAVE_PATH = "/twilio/eleven/meet/leave"
MAX_WEBHOOK_BODY = 262_144

_NO_AGENT = "The operator cannot join meetings. Ask to be connected to an agent first."


def add_meet_routes(
    app: FastAPI,
    *,
    manager: MeetingManager,
    directory: Directory,
    gate: ToolGate,
    webhook_secret: Callable[[], Awaitable[str]],
) -> None:
    def refused(reason: str) -> Response:
        return JSONResponse({"status": "refused", "reason": reason})

    @app.post(WEBHOOK_PATH)
    async def webhook(request: Request) -> Response:
        raw = await request.body()
        if len(raw) > MAX_WEBHOOK_BODY:
            return JSONResponse({"ok": False}, status_code=413)
        try:
            secret = await webhook_secret()
        except Exception as exc:
            log.error("meet webhook: the signing secret could not be read (%s)", type(exc).__name__)
            return JSONResponse({"ok": False}, status_code=503)
        payload = verified_payload(raw, request.headers.get(SIGNATURE_HEADER), secret)
        if payload is None:
            log.warning("meet webhook refused: missing or wrong signature")
            return JSONResponse({"ok": False}, status_code=401)
        try:
            await manager.handle_event(payload)
        except Exception as exc:  # a retry would not go better; the delivery is dropped
            log.error("meet webhook: handling failed (%s)", type(exc).__name__)
        return JSONResponse({"ok": True})

    @app.post(JOIN_PATH)
    async def join(request: Request) -> Response:
        refusal, state, body = await gate.check(request)
        if refusal is not None:
            return refusal
        agent = call_agent(directory, state)
        if agent is None:
            log.info("meet join tool: call=%r agent=operator outcome=refused", state.call_sid)
            return refused(_NO_AGENT)
        try:
            meeting = await manager.join(body.get("meeting"), agent.name, state.person, state.tier)
        except MeetError as exc:
            log.info("meet join tool: call=%r agent=%s outcome=refused", state.call_sid, agent.name)
            return refused(str(exc))
        log.info("meet join tool: call=%r agent=%s meeting=%s outcome=joining", state.call_sid, agent.name, meeting.id)
        return JSONResponse({"status": "joining", "meeting": meeting.code, "note": f"Admit {meeting.spoken} when it knocks."})

    @app.post(LEAVE_PATH)
    async def leave(request: Request) -> Response:
        refusal, state, _ = await gate.check(request)
        if refusal is not None:
            return refusal
        agent = call_agent(directory, state)
        if agent is None:
            return refused(_NO_AGENT)
        if state.tier < Tier.ADMIN:
            return refused("Taking an agent out of a meeting needs your authenticator code.")
        try:
            meeting = await manager.leave(agent.name)
        except MeetError as exc:
            return refused(str(exc))
        log.info("meet leave tool: call=%r agent=%s meeting=%s outcome=left", state.call_sid, agent.name, meeting.id)
        return JSONResponse({"status": "left"})
