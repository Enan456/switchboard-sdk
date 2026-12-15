"""Twilio webhook request signatures (X-Twilio-Signature), standard library only."""
from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Mapping


def compute_signature(auth_token: str, url: str, params: Mapping[str, str]) -> str:
    """Twilio's scheme: the full URL, then every POST parameter name and value
    appended with the names sorted; HMAC-SHA1 keyed with the auth token; base64."""
    signed = url + "".join(name + params[name] for name in sorted(params))
    digest = hmac.new(auth_token.encode("utf-8"), signed.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def valid_signature(auth_token: str, url: str, params: Mapping[str, str], signature: str) -> bool:
    """Constant-time check of a received signature. Never raises on odd input."""
    if not isinstance(signature, str) or not signature:
        return False
    expected = compute_signature(auth_token, url, params)
    return hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8"))
