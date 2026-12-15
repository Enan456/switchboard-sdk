"""RFC 6238 time-based one-time passwords (HMAC-SHA1), with replay protection."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import struct

_ASCII_DIGITS = frozenset("0123456789")


def _decode_secret(secret_b32: str) -> bytes:
    cleaned = "".join(secret_b32.split()).replace("-", "").rstrip("=").upper()
    cleaned += "=" * (-len(cleaned) % 8)
    try:
        return base64.b32decode(cleaned)
    except (binascii.Error, ValueError):
        # Never echo the secret, and drop the chained cause for the same reason.
        raise ValueError("TOTP secret is not valid base32") from None


def _hotp(key: bytes, counter: int, digits: int) -> str:
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**digits).zfill(digits)


def totp_code(secret_b32: str, at: float, step: int = 30, digits: int = 6) -> str:
    """The TOTP code for the time step containing unix time ``at``."""
    return _hotp(_decode_secret(secret_b32), int(at // step), digits)


class TotpVerifier:
    """Checks codes within ``window`` steps of now and refuses replays.

    The last accepted step counter is remembered per user, in memory; a code
    for that step or any earlier one is rejected.
    """

    def __init__(self, window: int = 1, step: int = 30, digits: int = 6):
        self._window = window
        self._step = step
        self._digits = digits
        self._last_accepted: dict[str, int] = {}

    def verify(self, user: str, secret_b32: str, code: str, at: float) -> bool:
        if (
            not isinstance(code, str)
            or len(code) != self._digits
            or not _ASCII_DIGITS.issuperset(code)
        ):
            return False
        key = _decode_secret(secret_b32)
        current = int(at // self._step)
        last = self._last_accepted.get(user)
        matched: int | None = None
        # Check every candidate (no early exit) so timing does not reveal which step matched.
        for counter in range(current - self._window, current + self._window + 1):
            if counter < 0:
                continue
            if hmac.compare_digest(_hotp(key, counter, self._digits), code):
                matched = counter
        if matched is None:
            return False
        if last is not None and matched <= last:
            return False
        self._last_accepted[user] = matched
        return True
