"""Invitation mail shaped like what Google Calendar sends, for tests. Fictional people and domains only.

``ics`` builds the calendar object, ``message`` wraps it the way Google does (text, HTML and
``text/calendar`` alternatives plus an ``invite.ics`` attachment) and puts the trace headers a
receiving mail server adds on top, in the order given.
"""
import base64

SERVER = "mail.switchboard.example"
MAILBOX = "meetings@switchboard.example"
ALEX = "alex.example@mail.example"  # on the allowlist by address
SAM = "sam.sample@team.example"  # on the allowlist by domain
ALLOW = "alex.example@mail.example, team.example"
CODE = "abc-defg-hij"

RECEIVED = (f"from mail-sor-f41.mail.example (mail-sor-f41.mail.example [203.0.113.41])\r\n"
            f"\t(using TLSv1.3 with cipher TLS13_AES_256_GCM_SHA384)\r\n"
            f"\tby {SERVER} (Example SMTP) with ESMTPS id 1A2B3C4D;\r\n\tTue, 15 Dec 2026 10:00:02 +0000")


def auth_results(domain="mail.example", *, server=SERVER, dkim="pass", dmarc="pass", signed_by=None):
    return (f"{server};\r\n\tdkim={dkim} header.d={signed_by or domain} header.s=20230601 header.b=AbCdEfGh;\r\n"
            f"\tspf=pass (sender is authorised) smtp.mailfrom=bounce@calendar-server.bounces.mail.example;\r\n"
            f"\tdmarc={dmarc} header.from={domain} policy.dmarc=none")


def fold(line):
    """Fold at 75 octets the way RFC 5545 asks (CRLF then a space)."""
    out = []
    while len(line.encode()) > 75:
        cut = 75 if not out else 74
        out.append(line[:cut])
        line = line[cut:]
    out.append(line)
    return "\r\n ".join(out)


def ics(*, method="REQUEST", uid="7kq2m9d0v1example@google.com", sequence=0, start="DTSTART:20261215T170000Z",
        end="DTEND:20261215T180000Z", organizer=ALEX, attendees=(ALEX, MAILBOX), code=CODE, description=None,
        summary="Weekly sync", status="CONFIRMED", extra=(), conference=True, location=None, timezone_block=False):
    link = f"https://meet.google.com/{code}" if code else None
    if description is None:
        description = (f"Join with Google Meet: {link}\\n\\nLearn more about Meet at: "
                       "https://support.google.com/a/users/answer/9282720" if link else "No video call.")
    lines = ["BEGIN:VCALENDAR", "PRODID:-//Google Inc//Google Calendar 70.9054//EN", "VERSION:2.0",
             "CALSCALE:GREGORIAN", f"METHOD:{method}"]
    if timezone_block:
        lines += ["BEGIN:VTIMEZONE", "TZID:America/New_York", "X-LIC-LOCATION:America/New_York", "BEGIN:STANDARD",
                  "TZOFFSETFROM:-0400", "TZOFFSETTO:-0500", "TZNAME:EST", "DTSTART:19701101T020000",
                  "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", "END:STANDARD", "END:VTIMEZONE"]
    lines += ["BEGIN:VEVENT", start, end, "DTSTAMP:20261214T100000Z",
              f"ORGANIZER;CN=Alex Example:mailto:{organizer}", f"UID:{uid}"]
    for address in attendees:
        lines.append("ATTENDEE;CUTYPE=INDIVIDUAL;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE;"
                     f"CN=\"{address}\";X-NUM-GUESTS=0:mailto:{address}")
    if conference and link:
        lines.append(f"X-GOOGLE-CONFERENCE:{link}")
    lines += ["CREATED:20261214T095900Z", f"DESCRIPTION:{description}", "LAST-MODIFIED:20261214T100000Z",
              f"LOCATION:{location or ''}", f"SEQUENCE:{sequence}", f"STATUS:{status}", f"SUMMARY:{summary}",
              "TRANSP:OPAQUE", *extra,
              "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:This is an event reminder", "TRIGGER:-P0DT0H10M0S",
              "END:VALARM", "END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(fold(line) for line in lines) + "\r\n"


def message(calendar, *, sender=ALEX, to=MAILBOX, trace=None, method="REQUEST", attachment=True, inline=True,
            body="You have been invited to the following event.", html=None, extra_headers=()):
    """Raw message bytes. ``trace`` is the list of (name, value) headers on top, top-most first."""
    if trace is None:
        trace = [("Received", RECEIVED), ("Authentication-Results", auth_results((sender or ALEX).rsplit("@", 1)[1]))]
    head = [f"{name}: {value}" for name, value in trace]
    head += [
        "Received: by mail-sor-f41.mail.example with SMTP id x1sor123456; Tue, 15 Dec 2026 02:00:01 -0800 (PST)",
        "DKIM-Signature: v=1; a=rsa-sha256; c=relaxed/relaxed; d=mail.example; s=20230601; bh=AAAA; b=BBBB",
        *extra_headers,
        "MIME-Version: 1.0",
        "Reply-To: Alex Example <" + (sender or ALEX) + ">",
        "Sender: Google Calendar <calendar-notification@calendar.example>",
        "Message-ID: <calendar-0001@calendar.example>",
        "Date: Tue, 15 Dec 2026 10:00:01 +0000",
        "Subject: Invitation: Weekly sync @ Tue Dec 15, 2026 12pm - 1pm (EST) (" + to + ")",
        f"From: Alex Example <{sender}>" if sender else "X-No-From: 1",
        f"To: {to}",
        'Content-Type: multipart/mixed; boundary="outer"',
    ]
    html = html or f"<html><body><p>{body}</p></body></html>"
    parts = ['--outer\r\nContent-Type: multipart/alternative; boundary="inner"\r\n',
             f'--inner\r\nContent-Type: text/plain; charset="UTF-8"\r\n\r\n{body}\r\n',
             f'--inner\r\nContent-Type: text/html; charset="UTF-8"\r\n\r\n{html}\r\n']
    encoded = base64.encodebytes(calendar.encode()).decode().replace("\n", "\r\n")
    if inline:
        parts.append(f'--inner\r\nContent-Type: text/calendar; charset="UTF-8"; method={method}\r\n'
                     f"Content-Transfer-Encoding: base64\r\n\r\n{encoded}")
    parts.append("--inner--\r\n")
    if attachment:
        parts.append('--outer\r\nContent-Type: application/ics; name="invite.ics"\r\n'
                     'Content-Disposition: attachment; filename="invite.ics"\r\n'
                     f"Content-Transfer-Encoding: base64\r\n\r\n{encoded}")
    parts.append("--outer--\r\n")
    return ("\r\n".join(head) + "\r\n\r\n" + "\r\n".join(parts)).encode()


def directory():
    from switchboard_sdk.directory import Directory

    def agent(name, ext, known_ok=True, aliases=()):
        return {"name": name, "extension": ext, "voice_id": f"voice-{ext}", "persona": "", "chat_username": name,
                "known_tier_allowed": known_ok, "capabilities": "", "aliases": list(aliases)}

    return Directory.from_dict({
        "agents": [agent("Operator", "0"), agent("north-star", "101", aliases=["north"]), agent("quill", "102"),
                   agent("no-persona", "103")],
        "people": [
            {"username": "alex.example", "display_name": "Alex", "phone": "+15550100001", "tier": "admin"},
            {"username": "sam.sample", "display_name": "Sam", "phone": "+15550100002", "tier": "known"},
        ],
    })
