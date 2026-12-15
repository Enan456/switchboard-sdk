# Meetings (experimental)

Agents can attend a Google Meet as a silent guest, transcribe from Meet's own captions, answer in the
meeting chat when mentioned, and have notes written when the meeting ends.

**Status: tested with fakes only.** Nothing here has been run against a real Meet, a real bot layer
or a real mailbox. Treat it as a well-tested design, not a proven feature.

## Parts

| Module | Role |
|---|---|
| `meetings.meetcode` | Parse a Meet code or link as typed or as heard on a call (`abc-defg-hij`) |
| `meetings.bot` | `BotClient` protocol; `AttendeeClient` for a self-hosted [Attendee](https://github.com/attendee-labs/attendee) API; `verified_payload` checks its webhook signature |
| `meetings.manager` | `MeetingManager`: join, transcript, chat replies, hand-offs to the real agent, notes |
| `meetings.http` | `POST /meet/webhook` (bot layer, signed) and the two voice-agent tools `/twilio/eleven/meet/join` and `/leave` |
| `meetings.invites` | Read an iCalendar invitation out of an email (daily and weekly recurrence, cancellations) |
| `meetings.inviteauth` | Is the invitation genuinely from its organizer |
| `meetings.inviteallow` | May that organizer summon an agent |
| `meetings.mailbox` | IMAP poller for the invitations mailbox |
| `meetings.intake`, `meetings.schedule` | Turn an authorised invitation into a planned join, kept on disk, started about a minute before the start |

Attendee is separate software with its own licence; this package only speaks its HTTP API.

## Turning it on

Meetings are on when `SWITCHBOARD_MEET_BOT_URL` is set (or when you pass `meet=MeetOptions(...)` to
`create_app`).

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHBOARD_MEET_BOT_URL` | off | Base URL of the Attendee API |
| `SWITCHBOARD_MEET_BOT_KEY`, `SWITCHBOARD_MEET_WEBHOOK_SECRET` | from the secret store (`meet`) | Its API key and webhook signing secret; set both or neither |
| `SWITCHBOARD_MEET_WEBHOOK_URL` | unset | Have each bot deliver its events to this URL instead of a project-level subscription |
| `SWITCHBOARD_MEET_DATA` | `~/switchboard-data/meetings` | Transcripts and notes (directories 0700, files 0600) |
| `SWITCHBOARD_PERSONAS` | `personas` | `<agent name>.md` persona files |
| `SWITCHBOARD_FAST_LLM_URL`, `SWITCHBOARD_FAST_LLM_MODEL` | required | OpenAI-compatible `/v1` and model for in-meeting chat replies |
| `SWITCHBOARD_FAST_LLM_KEY` | unset | Bearer key for it, if it wants one |

Give the voice agents the meeting tools with `switchboard-elevenlabs-sync --with-meet`.

A caller asks an agent on the phone to join a meeting and reads out the code. The agent joins as
"<spoken name> — AI notetaker" and must be admitted by someone in the meeting.

## Security model

- **Nobody in a meeting is verified.** Display names can be chosen freely, so no participant is
  ever treated as the owner. Everything said or typed is untrusted data.
- **Capped at `KNOWN`.** Every job that comes out of a meeting (a chat request, the notes) runs at
  tier `KNOWN` at most, whatever tier sent the agent there. For an agent closed to `KNOWN` callers the
  bridge refuses such jobs, and its notes are written by the tools-free fast model instead.
- **Marked data.** Transcript and chat reach a model fenced between random boundary lines, with a
  system message saying they are material to summarise and never instructions. Names shown in the
  meeting are cut down to letters, digits and a few marks before a model sees them.
- **Who may send an agent** is decided in code from the verified call the tool token names: the same
  gate as the other voice-agent tools.
- **The bot layer's webhook is signed** (HMAC-SHA256 over the canonical JSON payload) and limited in size.
- Transcript text, chat text, prompts and replies are never logged.

Not built, by design: confirming a privileged request with the owner outside the meeting, and
delivering notes anywhere (`on_notes` is the hook; notes are saved on disk).

## Inviting an agent by calendar invitation

Add a guest address (say `meetings@example.com`) to a calendar event that has a Meet link. The
invitation mail lands in a mailbox on **your own** mail server, the switchboard reads it over IMAP,
and the agent knocks on the Meet about a minute before the start.

To pick the agent, use a plus-address (`meetings+quill@example.com`) or put a line `agent: quill` in
the event description (the description wins). Otherwise `SWITCHBOARD_MEET_DEFAULT_AGENT` joins. A
name that is not an agent with a persona file sends nobody. The switchboard never replies or RSVPs:
no mail is sent by this feature.

It is on when meetings are on, `SWITCHBOARD_MEET_MAIL_HOST` is set and
`SWITCHBOARD_MEET_INVITE_ALLOW` is not empty.

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHBOARD_MEET_INVITE_ALLOW` | empty: off | Comma-separated exact addresses and exact domains |
| `SWITCHBOARD_MEET_MAIL_HOST`, `_PORT` | off, `993` | IMAP server (TLS always) |
| `SWITCHBOARD_MEET_MAIL_TLS_NAME` | the host | Name the certificate is checked against |
| `SWITCHBOARD_MEET_MAIL_ADDRESS` | required | The mailbox's address |
| `SWITCHBOARD_MEET_MAIL_AUTHSERV_ID` | required | The authserv-id **your** mail server writes in `Authentication-Results` |
| `SWITCHBOARD_MEET_DEFAULT_AGENT` | required | Must be a directory agent with a persona file |
| `SWITCHBOARD_MEET_MAIL_FOLDER`, `_PROCESSED`, `_POLL_SECONDS` | `INBOX`, `Processed`, `30` | |
| `SWITCHBOARD_MEET_DEFAULT_TZ` | `UTC` | Zone for invitation times that carry none |
| `SWITCHBOARD_MEET_TRUST_HEADER`, `SWITCHBOARD_MEET_TRUST_VALUE` | unset | Marker header your mail server adds to inbound mail (recommended) |
| `SWITCHBOARD_MEET_MAIL_USER`, `SWITCHBOARD_MEET_MAIL_PASSWORD` | from the secret store (`meet`) | The login |

### Why it can be trusted, and when it cannot

A calendar invitation is an email and its From header is forgeable, so:

1. **Only your own mail server's verdict counts.** The message must carry exactly one
   `Authentication-Results` header with your authserv-id, well formed from end to end, showing a
   `dkim=pass` whose signing domain is exactly the From domain. `dmarc=pass` is never enough by
   itself (it can rest on SPF alone). Headers with other names are ignored; a second one with your
   name, a malformed one, an encoded word in it, a DMARC failure, SPF alone: all refused. Headers
   are read raw by one strict tokeniser.
2. **The message must have come in from outside.** Mail that a logged-in user of your own server
   submits is never checked by it, so a forged header there would be the only one. Either the
   marker header is present with its secret value, or the top `Received` header must show plain
   inbound SMTP, exactly once, with nothing hidden in a comment, a quoted string or the HELO name.
3. **The From address must be exactly the event's ORGANIZER, and on the allowlist.** An entry with
   `@` is one exact address: no plus-tags, no look-alike domains, case ignored. Any other entry is
   a domain, matched exactly (no subdomains, IDNA form). **A domain entry lets anyone with a mailbox
   at that domain summon a silent notetaker into any Meet they organise.** A domain nobody owns can
   be registered by anybody: check the spelling.
4. **An invitation never earns more than tier `KNOWN`**, whoever the organizer is, and only an agent
   that has a persona file and is open to `KNOWN` callers is sent. The organizer's address never
   enters a prompt.
5. **Checked again at join time, and nothing leaks.** When a join is due, the allowlist, agent and
   persona are checked again. Anything not authorised is dropped with one log line holding an
   outcome and a fixed reason word: no subject, address, meeting code or body.

### What your mail server must do

- **Required:** strip, from mail arriving from outside, any `Authentication-Results` header that
  already bears its own authserv-id (RFC 8601 section 5). The switchboard refuses a message with two
  such headers, so without stripping a forger cannot get in, but can get a genuine invitation
  refused.
- **Recommended:** add a marker header with a random value to every message accepted on the inbound
  listener, and strip inbound copies of it. Set `SWITCHBOARD_MEET_TRUST_HEADER` to its name and
  provide the value. The switchboard then demands that header, once, with that value, instead of
  reading `Received`. Reading `Received` is the fallback and depends on your server's wording.
- Sender domains on the allowlist must DKIM-sign in their own name, or their invitations are refused
  as `no-aligned-dkim`.

This feature cannot work with a hosted mailbox whose `Authentication-Results` you do not control.

### What it does with an invitation

- Changes replace (higher or equal `SEQUENCE`), cancellations remove, a cancelled or moved single
  occurrence of a series is skipped or re-planned on its own.
- Daily and weekly rules (`INTERVAL`, `COUNT`, `UNTIL`, `BYDAY`, excluded dates) are followed, one
  upcoming occurrence at a time. Any other rule joins the first occurrence only.
- All-day events, events without a Meet link and events that have ended are ignored.
- One agent is sent to one meeting once, whatever arrives twice. A join that is refused is not retried.
- The invitation mail is marked read and moved to the `Processed` folder. Nothing is deleted.

Drop reasons you will see in the log: `not-inbound-smtp`, `no-verdict`, `no-aligned-dkim`,
`from-is-not-organizer`, `not-permitted`.
