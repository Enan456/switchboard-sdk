"""Phone PIN hashes: ``pbkdf2_sha256$<iterations>$<salt hex>$<hash hex>``.

Standard library only, so whatever renders your directory can import it to hash PINs
(``hash_pin``). A PIN is never logged and never put in an exception message.
"""
from __future__ import annotations

import hashlib
import hmac
import os

SCHEME = "pbkdf2_sha256"
DEFAULT_ITERATIONS = 200_000
MAX_ITERATIONS = 10_000_000  # a corrupt hash must not be able to stall the switchboard
MIN_LENGTH = 4
MAX_LENGTH = 8
_DIGITS = frozenset("0123456789")


def _ascii_digits(value) -> bool:
    return isinstance(value, str) and bool(value) and _DIGITS.issuperset(value)


def valid_pin(pin) -> bool:
    """True for 4 to 8 ASCII digits."""
    return _ascii_digits(pin) and MIN_LENGTH <= len(pin) <= MAX_LENGTH


def hash_pin(pin: str, *, iterations: int = DEFAULT_ITERATIONS, salt: bytes | None = None) -> str:
    if not valid_pin(pin):
        raise ValueError("a PIN must be 4 to 8 digits")
    if not isinstance(iterations, int) or not 1 <= iterations <= MAX_ITERATIONS:
        raise ValueError("iterations out of range")
    salt = os.urandom(16) if salt is None else salt
    if not salt:
        raise ValueError("salt must not be empty")
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("ascii"), salt, iterations)
    return f"{SCHEME}${iterations}${salt.hex()}${digest.hex()}"


def _parse(pin_hash) -> tuple[int, bytes, bytes] | None:
    if not isinstance(pin_hash, str):
        return None
    parts = pin_hash.split("$")
    if len(parts) != 4 or parts[0] != SCHEME or not _ascii_digits(parts[1]) or len(parts[1]) > 8:
        return None
    iterations = int(parts[1])
    if not 1 <= iterations <= MAX_ITERATIONS:
        return None
    try:
        salt, digest = bytes.fromhex(parts[2]), bytes.fromhex(parts[3])
    except ValueError:
        return None
    if not salt or not digest:
        return None
    return iterations, salt, digest


def well_formed(pin_hash) -> bool:
    """True if ``pin_hash`` has the expected shape (it says nothing about any PIN)."""
    return _parse(pin_hash) is not None


def verify_pin(pin_hash: str, candidate: str) -> bool:
    """Constant-time comparison. A malformed hash or a non-digit candidate is simply False."""
    parsed = _parse(pin_hash)
    if parsed is None or not _ascii_digits(candidate) or len(candidate) > 64:
        return False
    iterations, salt, digest = parsed
    got = hashlib.pbkdf2_hmac("sha256", candidate.encode("ascii"), salt, iterations, dklen=len(digest))
    return hmac.compare_digest(got, digest)
