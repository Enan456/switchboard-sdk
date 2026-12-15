"""Whether an invitation really comes from the organizer it names. The From header alone never says so.

A calendar invitation is an email, and everything in an email is written by its sender except
what OUR receiving mail server puts on top when it accepts the message. So the only evidence
used is the ``Authentication-Results`` header carrying our server's own name (its authserv-id,
RFC 8601), and it is used only when all of this holds:

0. Headers are read from the raw message (``email.policy.compat32``): nothing is RFC 2047
   decoded before it is tokenised, and a ``Received`` or ``Authentication-Results`` header
   holding an encoded word (``=?``) or a non-ASCII byte refuses the message.
1. The message was received over SMTP from outside. Preferred, when the mail server can be set
   up for it: a marker header (``TrustHeader``) that the server adds to inbound mail and strips
   from what senders supply must be present exactly once with the expected secret value.
   Fallback: the top-most ``Received`` header (ours) names exactly one ``with`` protocol, read
   both from its raw text and from its tokens, and it is ESMTP, ESMTPS, SMTP, UTF8SMTP or
   UTF8SMTPS. Anything else (a logged-in user's submission, ``ESMTPSA``; LMTP; none; two; one
   hidden in a comment or a quoted string) is refused: our server does not check, and so does
   not vouch for, mail its own users submit.
2. Exactly one ``Authentication-Results`` header names our server, and it is well formed from
   end to end. One the sender put in would be a second one (or the only one, on a message our
   server did not check): either way nothing is trusted. A header that cannot be tokenised at
   all refuses the message; well-formed headers with any other name are ignored. (The mail
   server should also strip inbound headers bearing its own name: see docs/meetings.md.)
3. That header carries a ``dkim=pass`` whose ``header.d`` is exactly the domain of the message's
   one From address (no parent, no sub-domain). This is required for every acceptance: a
   ``dmarc=pass`` is never enough by itself, because DMARC can pass on SPF alignment alone.
   In addition, two ``dmarc`` results, a ``dmarc`` result that is a failure or an error, or one
   that names another domain refuse the message whatever else the header says.
4. The From address is, exactly, the event's ORGANIZER. A domain-level pass says nothing about
   which mailbox of a shared domain (a public webmail provider) sent the message.

Whether that organizer may summon an agent is a separate question (``switchboard_sdk.meetings.inviteallow``).

``NotAuthorised`` carries a fixed reason word and nothing from the message.
"""
from __future__ import annotations

import email
import email.policy
import hmac
import re
from dataclasses import dataclass, field
from email.message import Message

from switchboard_sdk.meetings.inviteallow import address_key, domain_key

_INBOUND = frozenset({"esmtp", "esmtps", "smtp", "utf8smtp", "utf8smtps"})  # RFC 3848: none of them authenticated
_METHOD = re.compile(r"([a-z0-9-]+)(?:/\d+)?")
_RESULT = re.compile(r"[a-z]+")
_PROPERTY = re.compile(r"reason|[a-z0-9-]+\.[a-z0-9_-]+")
_VERSION = re.compile(r"\d+")
_SPACE = " \t\r\n"
_TLS_NOTE = "cipher"
_WITH_WORD = re.compile(r"(?<![a-z0-9._-])with(?![a-z0-9._-])", re.I)
_WITH_RAW = re.compile(r"(?<![a-z0-9._-])with\s+([a-z0-9]+)(?![a-z0-9._-])", re.I)


class NotAuthorised(Exception):
    """The invitation is not to be acted on. ``reason`` is a fixed word, safe to log."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class AuthResult:
    method: str
    result: str
    properties: dict[str, str]


def _tokens(value: str) -> list[list[tuple[str, int]]] | None:
    """The one tokeniser for structured headers here (RFC 5322 comments and quoted strings).

    Returns the header as ``;``-separated segments of words. A word is (text, position of its
    first ``=`` that was not inside a quoted string, or -1). Comments are removed (they nest,
    and may hold quoted pairs); quoted strings are unquoted into the word they are part of. A
    ``;``, ``=`` or space inside a quoted string or a comment separates nothing. None when the
    header is malformed: an unterminated quoted string or comment, a stray ``)``, or a backslash
    outside both. There is deliberately no second pass over the raw text.
    """
    segments: list[list[tuple[str, int]]] = [[]]
    word: list[str] | None = None
    equals = -1
    i, n = 0, len(value)

    def flush() -> None:
        nonlocal word, equals
        if word is not None:
            segments[-1].append(("".join(word), equals))
        word, equals = None, -1

    while i < n:
        ch = value[i]
        if ch == "(":
            depth = 1
            i += 1
            while i < n and depth:
                if value[i] == "\\":
                    i += 1
                    if i >= n:
                        return None
                elif value[i] == "(":
                    depth += 1
                elif value[i] == ")":
                    depth -= 1
                i += 1
            if depth:
                return None
            flush()  # a comment separates words, like white space
            continue
        if ch == '"':
            word = word if word is not None else []
            i += 1
            while i < n and value[i] != '"':
                if value[i] == "\\":
                    i += 1
                    if i >= n:
                        return None
                word.append(value[i])
                i += 1
            if i >= n:
                return None
        elif ch in ")\\":
            return None
        elif ch == ";":
            flush()
            segments.append([])
        elif ch in _SPACE:
            flush()
        else:
            word = word if word is not None else []
            if ch == "=" and equals < 0:
                equals = len(word)
            word.append(ch)
        i += 1
    flush()
    return segments


def _pairs(segment: list[tuple[str, int]]) -> list[tuple[str, str]] | None:
    """The ``name=value`` pairs of one segment (white space around ``=`` allowed); None if it is not only that."""
    pairs: list[tuple[str, str]] = []
    i = 0
    while i < len(segment):
        text, equals = segment[i]
        i += 1
        if equals < 0:  # "name", then "=value" or "=" "value"
            if i >= len(segment) or segment[i][1] != 0:
                return None
            name, rest = text, segment[i][0][1:]
            i += 1
        else:
            name, rest = text[:equals], text[equals + 1:]
        if not name:
            return None
        if not rest:  # "name=", then "value"
            if i >= len(segment):
                return None
            rest = segment[i][0]
            i += 1
        pairs.append((name, rest))
    return pairs


def parse_authentication_results(value: str) -> tuple[str, tuple[AuthResult, ...]] | None:
    """(authserv-id in lower case, results) of one ``Authentication-Results`` header (RFC 8601).

    None when ANY part of the header is not well formed: nothing is skipped, so no result can be
    hidden from, or slipped past, this reader.
    """
    segments = _tokens(str(value))
    if segments is None:
        return None
    head = segments[0]
    if not 1 <= len(head) <= 2 or any(equals >= 0 for _, equals in head):
        return None
    if len(head) == 2 and not _VERSION.fullmatch(head[1][0]):
        return None
    server = head[0][0].casefold()
    body = segments[1:]
    if body and not body[-1]:
        body = body[:-1]  # a trailing ";"
    if len(body) == 1 and len(body[0]) == 1 and body[0][0][0].casefold() == "none":
        return server, ()
    results: list[AuthResult] = []
    for segment in body:
        pairs = _pairs(segment)
        if not pairs:
            return None
        method = _METHOD.fullmatch(pairs[0][0].casefold())
        outcome = pairs[0][1].casefold()
        if method is None or not _RESULT.fullmatch(outcome):
            return None
        properties: dict[str, str] = {}
        for name, raw in pairs[1:]:
            key = name.casefold()
            if not _PROPERTY.fullmatch(key) or key in properties:
                return None
            properties[key] = raw.casefold()
        results.append(AuthResult(method.group(1), outcome, properties))
    return server, tuple(results)


def _server_of(value: str) -> str | None:
    """The authserv-id of a header, by the same tokeniser; None when the header is malformed."""
    segments = _tokens(value)
    if segments is None or not segments[0]:
        return None
    return segments[0][0][0].casefold()


# ---------------------------------------------------------------- raw headers

def raw_headers(raw: bytes) -> Message:
    """The message parsed WITHOUT header decoding (compat32): values are what was on the wire."""
    return email.message_from_bytes(raw, policy=email.policy.compat32)


def _raw_values(message: Message, name: str) -> list[str] | None:
    """Every value of a header as raw unfolded ASCII text. None when any of them is not plain ASCII
    or holds an RFC 2047 encoded word (``=?``), which nothing we rely on has any business holding."""
    values: list[str] = []
    for value in message.get_all(name) or []:
        if not isinstance(value, str) or not value.isascii() or "=?" in value:
            return None
        values.append(value.replace("\r", "").replace("\n", ""))
    return values


def inbound_protocol(received: str) -> str | None:
    """The protocol of a raw Received header if it shows plain inbound SMTP and nothing else; else None.

    Parts of this header are chosen by the sending side (the HELO name, reverse DNS, comments), so
    it is read two ways and both must agree. Over the raw text, wherever it stands (comment and
    quoted string included): every ``with`` is followed by a word; exactly one of those words is
    a protocol and it is one of ESMTP, ESMTPS, SMTP, UTF8SMTP, UTF8SMTPS, so an authenticated or
    local protocol (``ESMTPSA``, ``LMTP``) hidden anywhere refuses it, and so does a second
    clause. The one other ``with`` allowed, once, is the TLS note mail servers write in a
    comment, ``(using TLSv1.3 with cipher ...)``. Over the tokens (comments removed, quoted
    strings whole): exactly one ``with`` clause is there, with that inbound protocol.
    """
    if "=?" in received or not received.isascii():
        return None
    raw_clauses = [word.casefold() for word in _WITH_RAW.findall(received)]
    if len(_WITH_WORD.findall(received)) != len(raw_clauses):
        return None  # a "with" that is followed by no word
    protocols = [word for word in raw_clauses if word != _TLS_NOTE]
    if len(protocols) != 1 or protocols[0] not in _INBOUND or raw_clauses.count(_TLS_NOTE) > 1:
        return None
    segments = _tokens(received)
    if segments is None:
        return None
    words = [text.casefold() for segment in segments for text, _ in segment]
    places = [i for i, word in enumerate(words) if word == "with"]
    if len(places) != 1 or places[0] + 1 >= len(words) or words[places[0] + 1] not in _INBOUND:
        return None
    return words[places[0] + 1]


def from_address(message: Message) -> str | None:
    r"""The one address of the one From header, from its raw text; None for anything else.

    Only two shapes are read: a bare address, or ``display name <address>`` whose display name,
    outside quoted strings, holds none of ``@ , ; : < > ( ) \``. Groups, lists, comments and
    anything a second parser might read differently are refused.
    """
    headers = message.get_all("From") or []
    if len(headers) != 1 or not isinstance(headers[0], str) or not headers[0].isascii():
        return None
    value = headers[0].replace("\r", "").replace("\n", "").strip()
    if value.endswith(">"):
        display, bracket, address = value[:-1].rpartition("<")
        if not bracket:
            return None
        outside: list[str] = []
        quoted = False
        i = 0
        while i < len(display):
            ch = display[i]
            if quoted and ch == "\\":
                i += 1
                if i >= len(display):
                    return None
            elif ch == '"':
                quoted = not quoted
            elif not quoted:
                outside.append(ch)
            i += 1
        if quoted or any(ch in "@,;:<>()\\" for ch in outside):
            return None
    else:
        address = value
    if not address or any(ch in address for ch in " \t<>()\",;:\\") or address.count("@") != 1:
        return None
    return address_key(address)


@dataclass(frozen=True)
class TrustHeader:
    """A marker our receiving mail server adds to inbound mail and strips from what senders supply."""

    name: str
    value: str = field(repr=False)


def _arrived_from_outside(message: Message, trust: TrustHeader | None) -> None:
    if trust is not None:
        # The recommended deployment: the server says so itself, in a header only it can write.
        values = message.get_all(trust.name) or []
        if len(values) != 1 or not isinstance(values[0], str):
            raise NotAuthorised("trust-header")
        given = values[0].replace("\r", "").replace("\n", "").strip()
        if not trust.value or not hmac.compare_digest(given.encode("utf-8", "replace"), trust.value.encode("utf-8")):
            raise NotAuthorised("trust-header")
        return
    received = _raw_values(message, "Received")
    if received is not None and not received:
        raise NotAuthorised("not-received-by-mail")
    if received is None or "=?" in received[0] or inbound_protocol(received[0]) is None:
        raise NotAuthorised("not-inbound-smtp")


def verified_from_domain(message: Message, authserv_id: str, trust: TrustHeader | None = None) -> str:
    """The From domain our own mail server vouches for. Raises ``NotAuthorised`` when it vouches for none.

    ``message`` must come from ``raw_headers``: header values are tokenised as they were on the wire.
    """
    _arrived_from_outside(message, trust)
    ours = authserv_id.strip().casefold()
    if not ours:
        raise NotAuthorised("no-verdict")
    headers = _raw_values(message, "Authentication-Results")
    if headers is None:
        raise NotAuthorised("unreadable-verdict")
    verdicts = []
    for header in headers:
        server = _server_of(header)
        if server is None:
            raise NotAuthorised("unreadable-verdict")  # cannot even tell whose it claims to be
        if server != ours:
            continue
        parsed = parse_authentication_results(header)
        if parsed is None:
            raise NotAuthorised("unreadable-verdict")
        verdicts.append(parsed[1])
    if not verdicts:
        raise NotAuthorised("no-verdict")
    if len(verdicts) > 1:
        raise NotAuthorised("more-than-one-verdict")
    results = verdicts[0]
    sender = from_address(message)
    if sender is None:
        raise NotAuthorised("from-unreadable")
    domain = sender.rsplit("@", 1)[1]
    dmarc = [r for r in results if r.method == "dmarc"]
    if len(dmarc) > 1:
        raise NotAuthorised("dmarc")
    if dmarc:
        named = dmarc[0].properties.get("header.from")
        if dmarc[0].result not in ("pass", "none") or (named is not None and domain_key(named) != domain):
            raise NotAuthorised("dmarc")  # a failure, an error, or a verdict about some other domain
    # DMARC can pass on SPF alignment alone (shared sending infrastructure, forwarders), so a DMARC
    # pass is never enough: the domain's own signature must have verified.
    if not any(r.method == "dkim" and r.result == "pass" and domain_key(r.properties.get("header.d")) == domain
               for r in results):
        raise NotAuthorised("no-aligned-dkim")
    return domain


def authorise(raw: bytes, organizer: str | None, *, authserv_id: str, trust: TrustHeader | None = None) -> str:
    """The organizer's address, once the raw message is shown to come from exactly that address.

    Raises ``NotAuthorised`` otherwise. Says nothing about whether that organizer is allowed anything.
    """
    message = raw_headers(raw)
    verified_from_domain(message, authserv_id, trust)
    sender = from_address(message)
    if organizer is None or sender is None or address_key(organizer) != sender:
        raise NotAuthorised("from-is-not-organizer")
    return sender
