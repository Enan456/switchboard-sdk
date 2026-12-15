"""The invitations mailbox, read over IMAP: unseen messages are handed on, then filed. Nothing is deleted.

    connect + login -> select INBOX -> every ``interval`` seconds:
        UID SEARCH UNSEEN -> for each: size check -> BODY.PEEK[] -> handle(raw bytes)
                          -> mark \\Seen and move to "Processed" (UID MOVE; where the server has
                             no MOVE: copy, and leave the seen original in place)

- A message is handed on before it is filed, so a crash in between hands it on again after the
  restart; the intake and the scheduler are built for that (same UID and SEQUENCE change nothing).
- A message over ``max_bytes`` is filed unread.
- ``\\Deleted`` is never set by this module and EXPUNGE is never sent on its own; UID MOVE is the
  only way a message leaves the inbox, and it leaves for "Processed".
- Any failure drops the connection and the next attempt waits longer, up to five minutes.
- The blocking ``imaplib`` calls run in a worker thread, one at a time.

Log lines carry counts, the stage that failed and the exception's class. Never a subject, an
address, a body, a server response or a credential.
"""
from __future__ import annotations

import asyncio
import imaplib
import logging
import re
import ssl
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

_SIZE = re.compile(rb"RFC822\.SIZE (\d+)")
_UID = re.compile(rb"[0-9]+")


class MailboxError(Exception):
    """The mailbox could not be used. The message names the stage, nothing else."""


class _Imap(imaplib.IMAP4_SSL):
    """IMAP over TLS, verifying the certificate against ``tls_name`` whatever address is dialled.

    The mail server is on this host's loopback but its certificate is for its public name.
    """

    def __init__(self, host: str, port: int, tls_name: str, context: ssl.SSLContext, timeout: float):
        self._tls_name = tls_name
        super().__init__(host, port, ssl_context=context, timeout=timeout)

    def _create_socket(self, timeout):  # noqa: D401 - imaplib hook
        sock = imaplib.IMAP4._create_socket(self, timeout)
        return self.ssl_context.wrap_socket(sock, server_hostname=self._tls_name)


def imap_connector(host: str, port: int = 993, tls_name: str | None = None, timeout: float = 30.0) -> Callable[[], Any]:
    """A factory of connected, not yet logged-in IMAP clients. Certificates are always verified."""
    context = ssl.create_default_context()

    def connect() -> Any:
        return _Imap(host, port, tls_name or host, context, timeout)

    return connect


class MailboxPoller:
    def __init__(
        self,
        *,
        connect: Callable[[], Any],
        credentials: Callable[[], Awaitable[tuple[str, str]]],
        handle: Callable[[bytes], Awaitable[object]],
        folder: str = "INBOX",
        processed: str = "Processed",
        max_bytes: int = 2_000_000,
        interval: float = 30.0,
        batch: int = 20,
        backoff: tuple[float, float] = (5.0, 300.0),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._connect = connect
        self._credentials = credentials
        self._handle = handle
        self._folder = folder
        self._processed = processed
        self._max_bytes = max_bytes
        self._interval = interval
        self._batch = batch
        self._backoff = backoff
        self._sleep = sleep
        self._conn: Any = None
        self._can_move = False
        self._stage = "idle"
        self._handled: set[bytes] = set()  # handed on, not yet filed: never handed on twice by this process
        self._stopped = False
        self.failures = 0

    # --- blocking, in a worker thread --------------------------------------------------------

    def _ok(self, response: Any, stage: str) -> list:
        kind, data = response
        if kind != "OK":
            raise MailboxError(stage)
        return data

    def _open(self, user: str, password: str) -> Any:
        self._stage = "connect"
        conn = self._connect()
        try:
            self._stage = "login"
            conn.login(user, password)
            self._stage = "capability"
            words = b" ".join(part for part in self._ok(conn.capability(), "capability") if isinstance(part, bytes))
            self._can_move = b"MOVE" in words.upper().split()
            self._stage = "create"
            conn.create(self._quoted(self._processed))  # "NO, it exists" is the usual answer
            self._stage = "select"
            self._ok(conn.select(self._quoted(self._folder)), "select")
        except BaseException:
            self._hang_up(conn)
            raise
        return conn

    @staticmethod
    def _quoted(name: str) -> str:
        return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _fetch(self) -> list[tuple[bytes, bytes | None]]:
        """Up to ``batch`` unseen messages as (uid, raw bytes), raw None for one that is too large."""
        conn = self._conn
        self._stage = "noop"
        self._ok(conn.noop(), "noop")
        self._stage = "search"
        found = self._ok(conn.uid("SEARCH", None, "UNSEEN"), "search")
        uids = _UID.findall(found[0]) if found and isinstance(found[0], bytes) else []
        items: list[tuple[bytes, bytes | None]] = []
        for uid in uids[: self._batch]:
            self._stage = "size"
            sizes = self._ok(conn.uid("FETCH", uid.decode(), "(RFC822.SIZE)"), "size")
            match = next((m for m in (_SIZE.search(part) for part in sizes if isinstance(part, bytes)) if m), None)
            if match is None or int(match.group(1)) > self._max_bytes:
                items.append((uid, None))
                continue
            if uid in self._handled:
                items.append((uid, b""))
                continue
            self._stage = "fetch"
            parts = self._ok(conn.uid("FETCH", uid.decode(), "(BODY.PEEK[])"), "fetch")
            raw = next((part[1] for part in parts if isinstance(part, tuple) and len(part) > 1
                        and isinstance(part[1], bytes)), None)
            items.append((uid, raw if raw is not None and len(raw) <= self._max_bytes else None))
        return items

    def _file(self, uid: bytes) -> None:
        """Seen, and into the processed folder. The message is never deleted."""
        conn = self._conn
        number = uid.decode()
        self._stage = "file"
        self._ok(conn.uid("STORE", number, "+FLAGS", "(\\Seen)"), "file")
        if self._can_move:
            self._ok(conn.uid("MOVE", number, self._quoted(self._processed)), "file")
        else:
            self._ok(conn.uid("COPY", number, self._quoted(self._processed)), "file")

    @staticmethod
    def _hang_up(conn: Any) -> None:
        try:
            conn.logout()
        except Exception:
            try:
                conn.shutdown()
            except Exception:
                pass

    # --- the loop ----------------------------------------------------------------------------

    async def poll_once(self) -> int:
        """Hand on and file what is unseen. Returns how many messages were filed; raises on any failure."""
        if self._conn is None:
            self._stage = "credentials"
            user, password = await self._credentials()
            self._conn = await asyncio.to_thread(self._open, user, password)
            log.info("mailbox: connected folder=%s move=%s", self._folder, "yes" if self._can_move else "no")
        items = await asyncio.to_thread(self._fetch)
        oversize = 0
        for uid, raw in items:
            if raw is None:
                oversize += 1
            elif uid not in self._handled:
                self._stage = "handle"
                await self._handle(raw)
                if len(self._handled) > 10_000:
                    self._handled.clear()
                self._handled.add(uid)
            await asyncio.to_thread(self._file, uid)
            self._handled.discard(uid)
        if items:
            log.info("mailbox: filed=%d oversize=%d", len(items), oversize)
        self._stage = "idle"
        return len(items)

    async def run(self) -> None:
        while not self._stopped:
            try:
                filed = await self.poll_once()
            except asyncio.CancelledError:
                await self.close()
                raise
            except Exception as exc:
                self.failures += 1
                low, high = self._backoff
                delay = min(low * 2 ** min(self.failures - 1, 16), high)
                log.warning("mailbox: failed at %s (%s); retry in %.0fs", self._stage, type(exc).__name__, delay)
                await self.close()
                await self._sleep(delay)
                continue
            self.failures = 0
            if filed < self._batch:
                await self._sleep(self._interval)
        await self.close()

    def stop(self) -> None:
        self._stopped = True

    async def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            await asyncio.to_thread(self._hang_up, conn)

    def __repr__(self) -> str:
        return "MailboxPoller(...)"
