"""The mailbox poller against a fake IMAP server object: no network, no real mailbox."""
import logging

import pytest

from switchboard_sdk.meetings.mailbox import MailboxPoller, imap_connector

SECRET_SUBJECT = b"Subject: Secret merger talks\r\nFrom: alex@mail.example\r\n\r\nbody text"


class FakeImap:
    """Just enough of imaplib.IMAP4: records every command, keeps messages by UID."""

    def __init__(self, server):
        self.server = server
        self.selected = None
        server.connections.append(self)

    def login(self, user, password):
        self.server.log.append(("LOGIN", user))
        if self.server.fail_at == "login":
            raise self.server.error("[AUTHENTICATIONFAILED] bad password hunter2")
        self.server.logins.append((user, password))
        return "OK", [b"done"]

    def capability(self):
        return "OK", [b"IMAP4rev2 IMAP4rev1 MOVE IDLE" if self.server.move else b"IMAP4rev1 IDLE"]

    def create(self, name):
        self.server.log.append(("CREATE", name))
        return "NO", [b"exists"]

    def select(self, name):
        self.server.log.append(("SELECT", name))
        self.selected = name
        return ("NO", [b"nope"]) if self.server.fail_at == "select" else ("OK", [b"1"])

    def noop(self):
        if self.server.fail_at == "noop":
            raise OSError("connection reset")
        return "OK", [b"done"]

    def uid(self, command, *args):
        self.server.log.append((command, *args))
        inbox = self.server.inbox
        if command == "SEARCH":
            unseen = sorted(uid for uid, (_, flags) in inbox.items() if "\\Seen" not in flags)
            return "OK", [b" ".join(str(uid).encode() for uid in unseen)]
        uid = int(args[0])
        if command == "FETCH" and args[1] == "(RFC822.SIZE)":
            size = self.server.sizes.get(uid, len(inbox[uid][0]))
            return "OK", [f"1 (UID {uid} RFC822.SIZE {size})".encode()]
        if command == "FETCH":
            if self.server.fail_at == "fetch":
                raise OSError("connection reset")
            return "OK", [(f"1 (UID {uid} BODY[] {{{len(inbox[uid][0])}}}".encode(), inbox[uid][0]), b")"]
        if command == "STORE":
            inbox[uid][1].add(args[2].strip("()"))
            return "OK", [b"done"]
        if command in ("MOVE", "COPY"):
            if self.server.fail_at == "file":
                return "NO", [b"quota"]
            self.server.processed[uid] = inbox[uid][0]
            if command == "MOVE":
                del inbox[uid]
            return "OK", [b"done"]
        raise AssertionError(f"unexpected command {command}")

    def logout(self):
        self.server.log.append(("LOGOUT",))
        return "BYE", [b"bye"]


class Server:
    error = type("error", (Exception,), {})

    def __init__(self, *messages, move=True):
        self.inbox = {i: (raw, set()) for i, raw in enumerate(messages, 1)}
        self.processed = {}
        self.sizes = {}
        self.move = move
        self.fail_at = None
        self.log, self.logins, self.connections = [], [], []

    def commands(self):
        return [entry[0] for entry in self.log]


def poller(server, **kw):
    handled = []

    async def handle(raw):
        handled.append(raw)

    async def credentials():
        return "meetings", "fake-app-password"

    slept = []
    stop_after = kw.pop("stop_after", 1)

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) >= stop_after:
            p.stop()

    settings = dict(connect=lambda: FakeImap(server), credentials=credentials, handle=handle, sleep=sleep)
    settings.update(kw)
    p = MailboxPoller(**settings)
    return p, handled, slept


async def test_unseen_messages_are_handed_on_then_marked_seen_and_moved_to_processed():
    server = Server(b"first", b"second")
    server.inbox[2][1].add("\\Seen")  # already read: left alone
    p, handled, _ = poller(server)
    assert await p.poll_once() == 1
    assert handled == [b"first"]
    assert server.processed == {1: b"first"} and list(server.inbox) == [2]
    assert ("CREATE", '"Processed"') in server.log and ("SELECT", '"INBOX"') in server.log
    assert server.logins == [("meetings", "fake-app-password")]
    assert await p.poll_once() == 0 and len(server.connections) == 1  # the connection is kept


async def test_the_body_is_fetched_with_peek_and_nothing_is_ever_deleted_or_expunged():
    server = Server(b"first")
    p, _, _ = poller(server)
    await p.poll_once()
    assert ("FETCH", "1", "(BODY.PEEK[])") in server.log
    assert not {"EXPUNGE", "DELETE", "CLOSE"} & set(server.commands())
    assert all("Deleted" not in str(entry) for entry in server.log)


async def test_without_move_the_message_is_copied_and_the_seen_original_stays():
    server = Server(b"first", move=False)
    p, handled, _ = poller(server)
    await p.poll_once()
    assert server.processed == {1: b"first"} and server.inbox[1][1] == {"\\Seen"}
    assert "MOVE" not in server.commands() and not {"EXPUNGE"} & set(server.commands())
    assert await p.poll_once() == 0 and handled == [b"first"]  # seen: not handed on again


async def test_a_message_over_the_size_limit_is_filed_unread():
    server = Server(b"small", b"x" * 50)
    server.sizes[2] = 5_000_000
    p, handled, _ = poller(server, max_bytes=1000)
    assert await p.poll_once() == 2
    assert handled == [b"small"] and set(server.processed) == {1, 2}
    assert ("FETCH", "2", "(BODY.PEEK[])") not in server.log
    lying = Server(b"y" * 5000)  # the server says it is small; the bytes say otherwise
    lying.sizes[1] = 10
    p, handled, _ = poller(lying, max_bytes=1000)
    await p.poll_once()
    assert handled == [] and set(lying.processed) == {1}


async def test_a_message_is_handed_on_before_it_is_filed_and_not_twice_when_filing_fails():
    server = Server(b"first")
    server.fail_at = "file"
    p, handled, _ = poller(server)
    with pytest.raises(Exception):
        await p.poll_once()
    assert handled == [b"first"] and server.processed == {}
    server.fail_at = None
    server.inbox[1][1].discard("\\Seen")  # still unseen after the failure, say
    assert await p.poll_once() == 1
    assert handled == [b"first"] and server.processed == {1: b"first"}  # filed, not handed on again


async def test_a_handler_that_raises_leaves_the_message_unseen_for_the_next_attempt():
    server = Server(b"first")
    p, _, _ = poller(server)

    async def broken(raw):
        raise RuntimeError("the trust secret could not be read")

    p._handle = broken
    with pytest.raises(RuntimeError):
        await p.poll_once()
    assert server.processed == {} and server.inbox[1][1] == set()


async def test_a_batch_is_bounded_and_a_full_one_is_followed_at_once():
    server = Server(*(f"m{i}".encode() for i in range(5)))
    p, handled, slept = poller(server, batch=2, interval=30.0)
    await p.run()
    assert len(handled) == 5 and slept == [30.0]  # 2 + 2 + 1, then the first sleep


@pytest.mark.parametrize("stage", ["login", "select", "noop", "fetch"])
async def test_failures_reconnect_with_a_growing_wait_and_log_nothing_private(stage, caplog):
    caplog.set_level(logging.DEBUG)
    server = Server(SECRET_SUBJECT)
    server.fail_at = stage
    p, handled, slept = poller(server, stop_after=4, backoff=(5.0, 15.0))
    await p.run()
    assert slept == [5.0, 10.0, 15.0, 15.0] and p.failures == 4
    assert len(server.connections) == 4  # a fresh connection each time
    assert f"failed at {stage}" in caplog.text
    for private in ("Secret", "merger", "alex", "@", "hunter2", "fake-app-password", "quota", "body text"):
        assert private not in caplog.text


async def test_after_a_failure_the_next_success_resets_the_wait():
    server = Server(b"first")
    server.fail_at = "noop"
    p, handled, slept = poller(server, stop_after=2, interval=30.0)

    async def sleep(seconds):
        slept.append(seconds)
        server.fail_at = None
        if len(slept) >= 2:
            p.stop()

    p._sleep = sleep
    await p.run()
    assert slept == [5.0, 30.0] and handled == [b"first"] and p.failures == 0
    assert server.commands()[-1] == "LOGOUT"


async def test_folder_names_are_quoted_and_the_repr_is_blank():
    server = Server()
    p, _, _ = poller(server, folder='In "box"', processed="Done\\Meetings")
    await p.poll_once()
    assert ("SELECT", '"In \\"box\\""') in server.log and ("CREATE", '"Done\\\\Meetings"') in server.log
    assert repr(p) == "MailboxPoller(...)"


def test_the_connector_verifies_certificates_against_the_tls_name():
    import ssl

    connect = imap_connector("127.0.0.1", 993, "mail.switchboard.example")
    context = next(c.cell_contents for c in connect.__closure__ if isinstance(c.cell_contents, ssl.SSLContext))
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname
