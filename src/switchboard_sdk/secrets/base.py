"""Secret lookup. Values read here are never logged or put in exception messages."""
from dataclasses import dataclass, field
from typing import Protocol


class SecretError(Exception):
    """A secret could not be read. The message never carries a token or a response body."""


@dataclass(frozen=True)
class AgentEndpoint:
    url: str
    gateway_token: str = field(repr=False)


@dataclass(frozen=True)
class TwilioCredentials:
    account_sid: str
    from_number: str
    auth_token: str = field(repr=False)


@dataclass(frozen=True)
class ElevenLabsCredentials:
    """``api_key`` calls ElevenLabs; ``tool_secret`` is what its tool webhooks must send back to us."""

    api_key: str = field(repr=False)
    tool_secret: str = field(repr=False)
    # Optional, and only together: the ElevenLabs routine that drives result call-backs.
    routine_webhook_url: str | None = field(default=None, repr=False)  # a capability URL: never shown
    routine_webhook_secret: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class MeetCredentials:
    """``api_key`` calls the meeting bot layer; ``webhook_secret`` signs its webhooks to us."""

    api_key: str = field(repr=False)
    webhook_secret: str = field(repr=False)
    fast_llm_key: str | None = field(default=None, repr=False)  # only if the fast model's gateway wants one


@dataclass(frozen=True)
class MailboxCredentials:
    """The invitations mailbox login, and the mail server's trust-header value when one is configured."""

    user: str
    password: str = field(repr=False)
    trust_value: str | None = field(default=None, repr=False)


class SecretStore(Protocol):
    async def agent_endpoint(self, agent: str) -> AgentEndpoint: ...

    async def totp_secret(self, username: str) -> str | None: ...

    # Used in eleven mode only (and to place calls).
    async def twilio_credentials(self) -> TwilioCredentials: ...

    async def elevenlabs(self) -> ElevenLabsCredentials: ...


class MeetSecretStore(Protocol):
    """What the meeting worker reads on top of ``SecretStore``; only needed when meetings are on."""

    async def meet(self) -> MeetCredentials: ...

    async def meet_mailbox(self) -> MailboxCredentials: ...


def _field(data: dict, name: str, path: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value:
        raise SecretError(f"secret {path}: missing field {name}")
    return value


def _optional(data: dict, name: str) -> str | None:
    """A key that may be absent: anything but a non-empty string counts as absent."""
    value = data.get(name)
    return value if isinstance(value, str) and value else None
