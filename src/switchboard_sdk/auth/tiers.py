"""Caller tiers. Enforced by switchboard code, never by a model."""
from enum import IntEnum


class Tier(IntEnum):
    ANONYMOUS = 0
    KNOWN = 1
    ADMIN = 2
    ADMIN_DESTRUCTIVE = 3
