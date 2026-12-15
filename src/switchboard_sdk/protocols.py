"""The pluggable parts, in one place. Each is a ``typing.Protocol``: implement the methods, pass the object.

``SecretStore``     where credentials come from (``OpenBaoStore``, ``EnvSecretStore``, ``MemorySecretStore``)
``MeetSecretStore`` the two extra reads the meeting worker makes
``DirectoryLike``   who can be reached and who is calling (``Directory``, loaded from JSON)
``Bridge``          starts and reads background jobs on an agent (``AgentBridge``)
``CallPlacer``      rings a number from the line (``TwilioCallPlacer``)
``BotClient``       the meeting-bot layer (``AttendeeClient``)
``FastLLM``         the small model that words in-meeting chat replies (``ChatCompletions``)
"""
from __future__ import annotations

from typing import Protocol

from switchboard_sdk.agents.fastllm import FastLLM
from switchboard_sdk.directory import Agent, Person
from switchboard_sdk.meetings.bot import BotClient
from switchboard_sdk.secrets.base import MeetSecretStore, SecretStore
from switchboard_sdk.telephony.calls import CallPlacer
from switchboard_sdk.telephony.turns import Bridge


class DirectoryLike(Protocol):
    """What the routes read from a directory. ``Directory`` is the JSON-backed implementation."""

    agents: tuple[Agent, ...]
    people: tuple[Person, ...]

    def agent_by_extension(self, ext: str) -> Agent | None: ...

    def agent_by_name(self, spoken: str) -> Agent | None: ...

    def names_for(self, agent: Agent) -> tuple[str, ...]: ...

    def person_by_phone(self, phone: str) -> Person | None: ...

    def operator(self) -> Agent: ...


__all__ = ["BotClient", "Bridge", "CallPlacer", "DirectoryLike", "FastLLM", "MeetSecretStore", "SecretStore"]
