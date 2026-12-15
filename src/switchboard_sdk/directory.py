"""Who can be reached and who is calling: agents, people, and lookups.

The directory is static data loaded from JSON. A person's ``tier`` is the
MAXIMUM tier they can reach; caller ID alone never grants it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from switchboard_sdk.auth.pin import well_formed
from switchboard_sdk.auth.tiers import Tier

OPERATOR_EXTENSION = "0"

_EXTENSION = re.compile(r"[0-9]+")
_E164 = re.compile(r"\+[0-9]{8,15}")
_PHONE_NOISE = re.compile(r"[\s\-()\[\]]")
_NAME_NOISE = re.compile(r"[\s\-_]")
_TIERS = {"known": Tier.KNOWN, "admin": Tier.ADMIN}

_AGENT_STR_FIELDS = ("name", "extension", "voice_id", "persona", "chat_username", "capabilities")
_AGENT_FIELDS = _AGENT_STR_FIELDS + ("known_tier_allowed",)
_PERSON_STR_FIELDS = ("username", "display_name", "phone")
_PERSON_FIELDS = _PERSON_STR_FIELDS + ("tier",)


@dataclass(frozen=True)
class Agent:
    name: str
    extension: str
    voice_id: str
    persona: str
    chat_username: str  # the agent's handle on a team chat; informational
    known_tier_allowed: bool
    capabilities: str


@dataclass(frozen=True)
class Person:
    username: str
    display_name: str
    phone: str
    tier: Tier  # the MAXIMUM tier this person can reach
    # pbkdf2_sha256$<iterations>$<salt hex>$<hash hex>; kept out of repr so it cannot reach a log line
    pin_hash: str | None = field(default=None, repr=False)


class DirectoryError(ValueError):
    """The directory data is invalid; the message names the problem."""


def _name_key(spoken: str) -> str:
    return _NAME_NOISE.sub("", spoken).casefold()


def _entries(data: dict, field: str) -> list:
    if field not in data:
        raise DirectoryError(f"missing field: {field}")
    entries = data[field]
    if not isinstance(entries, list):
        raise DirectoryError(f"{field} must be a list")
    return entries


def _require(entry: object, where: str, fields: tuple[str, ...], str_fields: tuple[str, ...]) -> dict:
    if not isinstance(entry, dict):
        raise DirectoryError(f"{where} must be an object")
    for key in fields:
        if key not in entry:
            raise DirectoryError(f"{where}: missing field: {key}")
    for key in str_fields:
        if not isinstance(entry[key], str):
            raise DirectoryError(f"{where}: {key} must be a string")
    return entry


class Directory:
    agents: tuple[Agent, ...]
    people: tuple[Person, ...]

    def __init__(
        self,
        agents: tuple[Agent, ...],
        people: tuple[Person, ...],
        aliases: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        """``aliases`` maps an agent's extension to extra spoken names."""
        self.agents = tuple(agents)
        self.people = tuple(people)
        aliases = aliases or {}

        self._by_extension: dict[str, Agent] = {}
        self._by_name: dict[str, Agent] = {}
        self._aliases = {extension: tuple(names) for extension, names in aliases.items()}
        for agent in self.agents:
            if not _EXTENSION.fullmatch(agent.extension):
                raise DirectoryError(
                    f"agent {agent.name!r}: extension {agent.extension!r} is not all digits"
                )
            if agent.extension in self._by_extension:
                raise DirectoryError(f"duplicate extension: {agent.extension}")
            self._by_extension[agent.extension] = agent
            for spoken in (agent.name, *aliases.get(agent.extension, ())):
                key = _name_key(spoken)
                if not key:
                    continue
                other = self._by_name.setdefault(key, agent)
                if other is not agent:
                    raise DirectoryError(
                        f"duplicate name: {spoken!r} matches both {other.name!r} and {agent.name!r}"
                    )
        if OPERATOR_EXTENSION not in self._by_extension:
            raise DirectoryError(f'no agent with extension "{OPERATOR_EXTENSION}" (the operator)')

        self._by_phone: dict[str, Person] = {}
        for person in self.people:
            if not _E164.fullmatch(person.phone):
                raise DirectoryError(
                    f"person {person.username!r}: phone {person.phone!r} is not E.164 "
                    "('+' then 8 to 15 digits)"
                )
            if person.phone in self._by_phone:
                raise DirectoryError(f"duplicate phone: {person.phone}")
            self._by_phone[person.phone] = person

    @classmethod
    def load(cls, path: str | Path) -> "Directory":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise DirectoryError(f"{path}: invalid JSON: {exc}") from exc
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: dict) -> "Directory":
        if not isinstance(data, dict):
            raise DirectoryError("directory must be an object with agents and people")

        agents: list[Agent] = []
        aliases: dict[str, tuple[str, ...]] = {}
        for i, raw in enumerate(_entries(data, "agents")):
            where = f"agents[{i}]"
            entry = _require(raw, where, _AGENT_FIELDS, _AGENT_STR_FIELDS)
            if not isinstance(entry["known_tier_allowed"], bool):
                raise DirectoryError(f"{where}: known_tier_allowed must be true or false")
            extra = entry.get("aliases", [])
            if not isinstance(extra, list) or not all(isinstance(a, str) for a in extra):
                raise DirectoryError(f"{where}: aliases must be a list of strings")
            agents.append(Agent(**{f: entry[f] for f in _AGENT_FIELDS}))
            aliases.setdefault(entry["extension"], tuple(extra))

        people: list[Person] = []
        for i, raw in enumerate(_entries(data, "people")):
            where = f"people[{i}]"
            entry = _require(raw, where, _PERSON_FIELDS, ("username", "display_name"))
            if not isinstance(entry["phone"], str):
                raise DirectoryError(f"{where}: phone {entry['phone']!r} is not E.164")
            tier = entry["tier"]
            if not isinstance(tier, str) or tier not in _TIERS:
                raise DirectoryError(
                    f"{where}: unknown tier {tier!r} (expected one of: {', '.join(_TIERS)})"
                )
            pin_hash = entry.get("pin_hash")
            if pin_hash is not None and not well_formed(pin_hash):
                # Refuse rather than load someone who could then never (or always) pass the PIN check.
                raise DirectoryError(f"{where}: pin_hash is not a pbkdf2_sha256 hash")
            people.append(
                Person(
                    username=entry["username"],
                    display_name=entry["display_name"],
                    phone=entry["phone"],
                    tier=_TIERS[tier],
                    pin_hash=pin_hash,
                )
            )

        return cls(tuple(agents), tuple(people), aliases)

    def agent_by_extension(self, ext: str) -> Agent | None:
        if not isinstance(ext, str):
            return None
        return self._by_extension.get(ext.strip())

    def agent_by_name(self, spoken: str) -> Agent | None:
        """Case-insensitive; ignores spaces, '-' and '_'; also matches aliases."""
        if not isinstance(spoken, str):
            return None
        return self._by_name.get(_name_key(spoken))

    def names_for(self, agent: Agent) -> tuple[str, ...]:
        """Everything this agent answers to: its name, then its aliases."""
        return (agent.name, *self._aliases.get(agent.extension, ()))

    def person_by_phone(self, phone: str) -> Person | None:
        """Caller ID lookup. A match is a hint about who is calling, never proof."""
        if not isinstance(phone, str):
            return None
        normalised = _PHONE_NOISE.sub("", phone)
        if not _E164.fullmatch(normalised):
            return None
        return self._by_phone.get(normalised)

    def operator(self) -> Agent:
        return self._by_extension[OPERATOR_EXTENSION]
