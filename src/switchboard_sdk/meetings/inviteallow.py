"""Who may summon an agent with a calendar invitation: an explicit list of addresses and domains.

    SWITCHBOARD_MEET_INVITE_ALLOW=someone@mail.example,team.example

An entry with an ``@`` is one exact address. Any other entry is a domain, and lets ANYONE with a
mailbox at exactly that domain send an agent to a meeting: no subdomains, no suffixes. Matching
ignores case and compares domains in their IDNA (ASCII) form. Nothing else is normalised: a
plus-tag or a dot in the local part makes a different address. An empty list permits nobody.

Being on the list is necessary, never sufficient: the invitation must first be shown to come
from that address (``switchboard_sdk.meetings.inviteauth``). The organizer need not be in the directory.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")
_LOCAL_FORBIDDEN = re.compile(r"[\s<>()\[\],;:\"\\@]")


def domain_key(domain: object) -> str | None:
    """A domain in lower-case IDNA form, or None when it is not a domain name."""
    if not isinstance(domain, str):
        return None
    text = domain.strip().rstrip(".")
    try:
        text = text.encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        return None
    return text if len(text) <= 253 and _DOMAIN.fullmatch(text) else None


def address_key(address: object) -> str | None:
    """An address as it is compared: local part case-folded, domain in IDNA form; None when it is not one."""
    if not isinstance(address, str):
        return None
    local, at, domain = address.strip().rpartition("@")
    domain = domain_key(domain)
    if not at or not local or domain is None or len(local) > 64 or _LOCAL_FORBIDDEN.search(local):
        return None
    return f"{local.casefold()}@{domain}"


def who(address: str) -> str:
    """A short stable tag for an organizer in log lines, which never carry an address."""
    return "o-" + hashlib.sha256(address.encode("utf-8", "replace")).hexdigest()[:8]


@dataclass(frozen=True)
class InviteAllow:
    addresses: frozenset[str] = frozenset()
    domains: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, text: str | None) -> "InviteAllow":
        """From the comma-separated setting. A malformed entry is an error, never silently wider or narrower."""
        addresses: set[str] = set()
        domains: set[str] = set()
        for position, raw in enumerate((text or "").split(","), 1):
            entry = raw.strip()
            if not entry:
                continue
            key = address_key(entry) if "@" in entry else domain_key(entry)
            if key is None:
                raise ValueError(f"invite allowlist: entry {position} is not an address or a domain")
            (addresses if "@" in entry else domains).add(key)
        return cls(frozenset(addresses), frozenset(domains))

    def permits(self, address: object) -> bool:
        key = address_key(address)
        if key is None:
            return False
        return key in self.addresses or key.rsplit("@", 1)[1] in self.domains

    def __bool__(self) -> bool:
        return bool(self.addresses or self.domains)

    def __repr__(self) -> str:
        return f"InviteAllow({len(self.addresses)} addresses, {len(self.domains)} domains)"
