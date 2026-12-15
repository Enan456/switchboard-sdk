"""What the switchboard knows about each live call, and how it places one.

``CallState`` and ``CallRegistry`` are the in-memory record every route reads the caller's
tier from. ``CallPlacer`` is the pluggable "ring this number" hook; ``TwilioCallPlacer`` is
the Twilio REST implementation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

import httpx

from switchboard_sdk.auth.tiers import Tier
from switchboard_sdk.directory import Person
from switchboard_sdk.secrets.base import SecretStore


@dataclass
class CallState:
    call_sid: str
    from_number: str
    attestation: str | None  # Twilio's StirVerstat, recorded only; it never raises the tier
    person: Person | None
    tier: Tier
    authenticated: bool = False  # a PIN or code was accepted on this call
    agent: str | None = None  # turn mode: the agent the caller is talking to, by name
    job_id: str | None = None  # turn mode: the agent job the caller is waiting on
    silences: int = 0  # turn mode: prompts in a row that heard nothing
    waits: int = 0  # turn mode: wait slices spent on the current job
    unheard: int = 0  # result call: answers that were speech but not a PIN (a voicemail greeting, say)
    to_number: str = ""  # the number that was dialled (Twilio's To)
    outbound: bool = False  # the switchboard placed this call: whoever answered holds the phone
    # eleven mode: what the voice agent's tool calls must present; kept out of repr and so out of logs
    eleven_token: str | None = field(default=None, repr=False)


class CallRegistry:
    """In memory, call_sid -> CallState. The voice loop reads the tier from here."""

    def __init__(self) -> None:
        self._calls: dict[str, CallState] = {}
        self._tokens: dict[str, str] = {}  # eleven mode: call token -> call_sid

    def get(self, call_sid: str) -> CallState | None:
        return self._calls.get(call_sid)

    def put(self, state: CallState) -> None:
        self._calls[state.call_sid] = state

    def set_token(self, state: CallState, token: str) -> None:
        """Give the call a token, replacing (and so revoking) any it had."""
        self.clear_token(state)
        state.eleven_token = token
        self._tokens[token] = state.call_sid

    def clear_token(self, state: CallState) -> None:
        if state.eleven_token is not None:
            self._tokens.pop(state.eleven_token, None)
            state.eleven_token = None

    def end(self, call_sid: str) -> bool:
        """Forget a finished call: its token stops working and its state is dropped."""
        state = self._calls.pop(call_sid, None)
        if state is None:
            return False
        self.clear_token(state)
        return True

    def by_token(self, token: str) -> CallState | None:
        """The call this token was issued to, if it is still that call's token."""
        call_sid = self._tokens.get(token)
        state = self._calls.get(call_sid) if call_sid is not None else None
        if state is None or state.eleven_token != token:
            return None
        return state


class CallPlacer(Protocol):
    """Ring ``number`` from the line and return the new call's SID. The call must land on the
    voice webhook (``/twilio/voice``) like any other, with its status reported to ``/twilio/status``."""

    async def __call__(self, number: str) -> str: ...


class TwilioCallPlacer:
    """Places calls through Twilio's REST API with the credentials in the secret store."""

    def __init__(self, secrets: SecretStore, public_url: str, client: httpx.AsyncClient | None = None):
        self._secrets = secrets
        self._base = public_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=15.0)

    async def __call__(self, number: str) -> str:
        """Ring a person back from the line; the call lands on /twilio/voice like any other."""
        creds = await self._secrets.twilio_credentials()
        base = self._base
        response = await self._client.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{creds.account_sid}/Calls.json",
            auth=(creds.account_sid, creds.auth_token),
            data={
                "To": number, "From": creds.from_number, "Url": base + "/twilio/voice", "Method": "POST",
                "StatusCallback": base + "/twilio/status", "StatusCallbackMethod": "POST", "Timeout": "25",
            },
        )
        response.raise_for_status()
        return str(response.json().get("sid") or "")

    def __repr__(self) -> str:
        return "TwilioCallPlacer(...)"
