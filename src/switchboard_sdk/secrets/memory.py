"""Secret stores that need no server: one held in memory (tests, examples) and one read from the environment.

Neither is a vault. ``EnvSecretStore`` suits a small deployment whose process environment is
already protected (a 0600 env file read by the service manager); ``MemorySecretStore`` suits tests.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from switchboard_sdk.secrets.base import (
    AgentEndpoint, ElevenLabsCredentials, MailboxCredentials, MeetCredentials, SecretError, TwilioCredentials,
)


@dataclass
class MemorySecretStore:
    """A ``SecretStore`` (and ``MeetSecretStore``) over plain values. Nothing is shown in its repr."""

    twilio: TwilioCredentials | None = field(default=None, repr=False)
    eleven: ElevenLabsCredentials | None = field(default=None, repr=False)
    agents: dict[str, AgentEndpoint] = field(default_factory=dict, repr=False)
    totp: dict[str, str] = field(default_factory=dict, repr=False)
    meet_credentials: MeetCredentials | None = field(default=None, repr=False)
    mailbox: MailboxCredentials | None = field(default=None, repr=False)

    async def agent_endpoint(self, agent: str) -> AgentEndpoint:
        try:
            return self.agents[agent]
        except KeyError:
            raise SecretError(f"no endpoint for agent {agent}") from None

    async def totp_secret(self, username: str) -> str | None:
        return self.totp.get(username)

    async def twilio_credentials(self) -> TwilioCredentials:
        if self.twilio is None:
            raise SecretError("no Twilio credentials")
        return self.twilio

    async def elevenlabs(self) -> ElevenLabsCredentials:
        if self.eleven is None:
            raise SecretError("no ElevenLabs credentials")
        return self.eleven

    async def meet(self) -> MeetCredentials:
        if self.meet_credentials is None:
            raise SecretError("no meeting bot credentials")
        return self.meet_credentials

    async def meet_mailbox(self) -> MailboxCredentials:
        if self.mailbox is None:
            raise SecretError("no mailbox credentials")
        return self.mailbox


_KEY_NOISE = re.compile(r"[^A-Za-z0-9]+")


def env_key(name: str) -> str:
    """How an agent name or username is spelled inside a variable name: ``agent-a`` -> ``AGENT_A``."""
    return _KEY_NOISE.sub("_", name).strip("_").upper()


class EnvSecretStore:
    """A ``SecretStore`` read from environment variables, each time it is asked.

    ``TWILIO_ACCOUNT_SID``, ``TWILIO_AUTH_TOKEN``, ``TWILIO_FROM_NUMBER``
    ``ELEVENLABS_API_KEY``, ``SWITCHBOARD_TOOL_SECRET``
    ``SWITCHBOARD_ROUTINE_WEBHOOK_URL``, ``SWITCHBOARD_ROUTINE_WEBHOOK_SECRET``   optional, only together
    ``SWITCHBOARD_AGENT_<NAME>_URL``, ``SWITCHBOARD_AGENT_<NAME>_TOKEN``           one pair per agent
    ``SWITCHBOARD_TOTP_<USERNAME>``                                                a person's base32 TOTP secret
    ``SWITCHBOARD_MEET_BOT_KEY``, ``SWITCHBOARD_MEET_WEBHOOK_SECRET``, ``SWITCHBOARD_FAST_LLM_KEY``
    ``SWITCHBOARD_MEET_MAIL_USER``, ``SWITCHBOARD_MEET_MAIL_PASSWORD``, ``SWITCHBOARD_MEET_TRUST_VALUE``

    ``<NAME>`` is the directory name in capitals with every run of other characters as one ``_``
    (``env_key``). Error messages name the variable, never a value.
    """

    def __init__(self, env: Mapping[str, str]):
        self._env = env

    def _need(self, name: str) -> str:
        value = self._env.get(name)
        if not value:
            raise SecretError(f"environment variable {name} is not set")
        return value

    def _maybe(self, name: str) -> str | None:
        return self._env.get(name) or None

    async def agent_endpoint(self, agent: str) -> AgentEndpoint:
        key = env_key(agent)
        return AgentEndpoint(url=self._need(f"SWITCHBOARD_AGENT_{key}_URL"),
                             gateway_token=self._need(f"SWITCHBOARD_AGENT_{key}_TOKEN"))

    async def totp_secret(self, username: str) -> str | None:
        return self._maybe(f"SWITCHBOARD_TOTP_{env_key(username)}")

    async def twilio_credentials(self) -> TwilioCredentials:
        return TwilioCredentials(account_sid=self._need("TWILIO_ACCOUNT_SID"),
                                 from_number=self._need("TWILIO_FROM_NUMBER"),
                                 auth_token=self._need("TWILIO_AUTH_TOKEN"))

    async def elevenlabs(self) -> ElevenLabsCredentials:
        return ElevenLabsCredentials(
            api_key=self._need("ELEVENLABS_API_KEY"), tool_secret=self._need("SWITCHBOARD_TOOL_SECRET"),
            routine_webhook_url=self._maybe("SWITCHBOARD_ROUTINE_WEBHOOK_URL"),
            routine_webhook_secret=self._maybe("SWITCHBOARD_ROUTINE_WEBHOOK_SECRET"),
        )

    async def meet(self) -> MeetCredentials:
        return MeetCredentials(api_key=self._need("SWITCHBOARD_MEET_BOT_KEY"),
                               webhook_secret=self._need("SWITCHBOARD_MEET_WEBHOOK_SECRET"),
                               fast_llm_key=self._maybe("SWITCHBOARD_FAST_LLM_KEY"))

    async def meet_mailbox(self) -> MailboxCredentials:
        return MailboxCredentials(user=self._need("SWITCHBOARD_MEET_MAIL_USER"),
                                  password=self._need("SWITCHBOARD_MEET_MAIL_PASSWORD"),
                                  trust_value=self._maybe("SWITCHBOARD_MEET_TRUST_VALUE"))

    def __repr__(self) -> str:
        return "EnvSecretStore(...)"
