"""The meeting bot layer: a self-hosted Attendee instance on the same host.

``AttendeeClient`` is the small part of Attendee's REST API the meeting worker
uses (create a bot, post to the meeting chat, leave). ``verified_payload`` checks
the signature Attendee puts on every webhook. Captions are the transcript source
and nothing is recorded, so no audio leaves the bot's container.

Error messages carry a status code or an exception class, never a key or a body.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from urllib.parse import quote

import httpx

SIGNATURE_HEADER = "X-Webhook-Signature"
TRIGGERS = ("bot.state_change", "transcript.update", "chat_messages.update")
CHAT_MAX = 500  # Google Meet refuses longer chat messages


class BotError(Exception):
    """The bot layer refused or could not be reached. Safe to log."""


@dataclass(frozen=True)
class BotInfo:
    id: str
    state: str


class BotClient(Protocol):
    async def create_bot(self, meeting_url: str, name: str, metadata: dict[str, str]) -> BotInfo: ...

    async def send_chat(self, bot_id: str, text: str) -> None: ...

    async def leave(self, bot_id: str) -> None: ...


class AttendeeClient:
    def __init__(
        self,
        base_url: str,
        api_key: str | Callable[[], Awaitable[str]],
        client: httpx.AsyncClient | None = None,
        *,
        language: str = "en-US",
        max_uptime_seconds: int = 4 * 3600,
        waiting_room_timeout_seconds: int = 300,
        webhook_url: str | None = None,
    ):
        self._base = base_url.rstrip("/") + "/api/v1"
        self._key = api_key  # a string, or an async callable read on every request (OpenBao, cached there)
        self._client = client or httpx.AsyncClient(timeout=15.0)
        self._language = language
        self._max_uptime = max_uptime_seconds
        self._waiting_room = waiting_room_timeout_seconds
        # None: the bot layer's project-level subscription delivers. A URL: this bot's events go there instead.
        self._webhook_url = webhook_url

    def __repr__(self) -> str:
        return f"AttendeeClient({self._base!r})"

    async def create_bot(self, meeting_url: str, name: str, metadata: dict[str, str]) -> BotInfo:
        body = {
            "meeting_url": meeting_url,
            "bot_name": name,
            "metadata": metadata,
            # Meet's own captions: free, speaker-labelled, and no audio goes to a third party.
            "transcription_settings": {
                "meeting_closed_captions": {"google_meet_language": self._language, "merge_consecutive_captions": True}
            },
            "recording_settings": {"format": "none"},
            "automatic_leave_settings": {
                "waiting_room_timeout_seconds": self._waiting_room,
                "max_uptime_seconds": self._max_uptime,
            },
        }
        if self._webhook_url:
            body["webhooks"] = [{"url": self._webhook_url, "triggers": list(TRIGGERS)}]
        data = await self._post("/bots", body)
        bot_id = data.get("id") if isinstance(data, dict) else None
        if not isinstance(bot_id, str) or not bot_id:
            raise BotError("bot layer: create answered without a bot id")
        state = data.get("state")
        return BotInfo(id=bot_id, state=state if isinstance(state, str) else "")

    async def send_chat(self, bot_id: str, text: str) -> None:
        await self._post(f"/bots/{quote(bot_id, safe='')}/send_chat_message", {"to": "everyone", "message": text[:CHAT_MAX]})

    async def leave(self, bot_id: str) -> None:
        await self._post(f"/bots/{quote(bot_id, safe='')}/leave", {})

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        try:
            key = self._key if isinstance(self._key, str) else await self._key()
        except Exception as exc:
            raise BotError(f"bot layer: the API key could not be read ({type(exc).__name__})") from None
        try:
            response = await self._client.post(self._base + path, headers={"Authorization": f"Token {key}"}, json=body)
        except httpx.HTTPError as exc:
            raise BotError(f"bot layer: request failed ({type(exc).__name__})") from None
        if not 200 <= response.status_code < 300:
            raise BotError(f"bot layer: status {response.status_code}")
        try:
            return response.json() if response.content else None
        except ValueError:
            return None


def sign(payload: Any, secret_b64: str) -> str:
    """Attendee's signature: base64 HMAC-SHA256 over the payload as canonical JSON."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    key = base64.b64decode(secret_b64, validate=True)
    return base64.b64encode(hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).digest()).decode("ascii")


def verified_payload(raw: bytes, signature: str | None, secret_b64: str) -> dict[str, Any] | None:
    """The webhook body as a dict if its signature holds, else None."""
    if not signature or not secret_b64:
        return None
    try:
        payload = json.loads(raw)
        expected = sign(payload, secret_b64)
    except (ValueError, binascii.Error, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    if not hmac.compare_digest(signature.encode("utf-8"), expected.encode("ascii")):
        return None
    return payload
