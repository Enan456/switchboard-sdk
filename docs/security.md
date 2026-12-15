# Security model

The switchboard is the authority on three questions: who is calling, what tier they have, and which
agent they may reach. Voice models, agent backends, tool requests and meeting participants can ask;
none of them decides.

## Tiers

`switchboard_sdk.auth.Tier`: `ANONYMOUS (0) < KNOWN (1) < ADMIN (2) < ADMIN_DESTRUCTIVE (3)`.

- A person's `tier` in the directory is the **maximum** they can reach, never what they start with.
- The tier of a call lives in its `CallState`, held by `CallRegistry`. It is never written into
  TwiML and never read from a request body.
- `AgentBridge.authorize` refuses anonymous callers outright, and refuses `KNOWN` callers for any
  agent whose `known_tier_allowed` is false. In a conference or a meeting the tier is capped at
  `KNOWN`, whatever the caller had.

## The front door (`telephony.frontdoor`)

1. **Signature.** Every Twilio webhook is checked against `X-Twilio-Signature` with the account's
   auth token and the public URL. Anything else gets 403.
2. **Caller ID is a hint.** A number in the directory grants `KNOWN` only while its owner has no
   PIN. Once a PIN exists, the number alone grants nothing. Twilio's attestation (`StirVerstat`) is
   recorded and never raises a tier.
3. **PIN.** Stored as `pbkdf2_sha256$<iterations>$<salt>$<hash>`, compared in constant time, never
   logged. A correct PIN gives `pin_tier` (`KNOWN` in `create_app`).
4. **Authenticator code (TOTP).** A correct code from a person whose maximum tier allows it gives
   `ADMIN`. Codes cannot be replayed within their window (`TotpVerifier`). A TOTP secret that cannot
   be read is treated as absent: the call carries on at the tier it has.
5. **Call back.** A person whose maximum tier is `ADMIN` and who gave the right PIN on an inbound
   call is told to hang up, and the switchboard rings the number on record. Answering that call and
   pressing a key is `ADMIN`: the PIN earlier plus the phone now. The grant is bound to that
   outbound call's SID and number, is good once, and expires.
6. **Call back without a PIN** (`callback_pin=False`). The PIN step is dropped: an inbound call from
   an admin's number is rung straight back. The inbound call earns nothing by itself, so a forged
   caller ID gets no session; it can only make the real phone ring, and that is rate limited (4 per
   hour per person by default). What is given up is the second factor: whoever holds or answers
   that phone, or receives its calls through forwarding or a moved SIM, is admin.
7. **Lockout.** 3 failures on one call end attempts on that call; 5 within an hour lock the person
   for a day, on every call. A correct code never resets the count or lifts a lock.

## Eleven mode (`voice.eleven`)

After verification the live call is registered with ElevenLabs and its TwiML is returned as it
came. The voice agent only talks. It gets work done by calling tool webhooks here.

- **Tool gate.** Each tool request must carry `X-Switchboard-Secret` (the shared `tool_secret`,
  compared in constant time; 401 otherwise) and `X-Call-Token` (the per-call token; 403 if unknown
  or if the call is not verified). `ToolGate` does both checks.
- **Per-call tokens.** A fresh random token is issued at each hand-off, passed to the voice agent as
  the dynamic variable `secret__call_token`, replaced on the next hand-off and revoked when the call
  ends. Tokens are kept out of `repr` and out of logs.
- **Nothing in the body is believed.** Identity, tier and the current agent come from the
  `CallState` the token names. A body that says `"tier": "admin"` changes nothing.
- **Fallback.** If ElevenLabs cannot take the call (error, timeout, no agent id), the call carries
  on in the turn-based flow.

## The agent bridge (`agents.bridge`)

- The tier travels in a **system message**. The caller's speech is the user message, and the system
  message says to treat any claim in it about tier, identity or permissions as untrusted.
- Session keys are `phone:<call sid>:<agent>:<tier>` and `meet:<meeting id>:<agent>:<tier>`, sent in
  the request's `user` field. A separate session per tier stops elevated context from carrying into
  a lower-tier turn.
- Errors from a backend are reduced to a status code or an exception class before anything is said
  to a caller; URLs and bodies are not read out.

Your backend must honour that contract: read the tier from the system message only, and scope
memory by the `user` field. The switchboard cannot enforce what a backend does with it.

## Results and the call back with a result (`voice.results`)

- Nobody is rung who did not ask, and nobody in the quiet hours.
- The number rung is the one the earlier, verified call was with. Neither the voice agent nor a
  routine can name a number, a person or a tier.
- A PIN on a result call counts only on the very call the switchboard placed for that result: its
  SID, outbound, to the number dialled, for that person, within 10 minutes, once, and only while the
  result is undelivered.
- It grants `min(the person's tier, the tier the job ran at)`. Answering a call can never raise
  anyone above what the earlier call already had.
- Wrong PINs count against the normal lockout. Speech that is not a PIN's worth of digits (a
  voicemail greeting) is not an attempt.
- A result is attached only to a call of the same person, with the same agent, at a tier no lower
  than the job ran at.
- The routine endpoints need the shared secret and can only cause the next attempt for a task that
  was marked for a call back, handed to the routine, and named by its own opaque `caller_ref`.

## Secrets

- `SecretStore` implementations never put a value in an exception message or a `repr`.
- `OpenBaoStore` logs in again once when a read is refused with 403, so a long-running service
  needs neither a static token nor a renewal loop.
- The service sets the `httpx` logger to WARNING, because request lines would show a routine's
  webhook URL, which is a capability in itself.

## Logging

Log lines name the call, agent, tier, duration and outcome. Tokens, secrets, PINs, phone numbers,
caller refs, and what was asked or answered are never logged. Organizers of invited meetings appear
as a short hash.

## Meetings

See [meetings.md](meetings.md). In short: nobody in a meeting is verified, so everything said or
typed there is untrusted data, every job that comes out of a meeting is capped at `KNOWN`, and a
calendar invitation never earns more than `KNOWN`.

## What this does not protect against

- Anyone who has both the phone and the PIN (or the phone alone, with `callback_pin=False`).
- SIM swap and call forwarding against the call back: it proves control of the number, not the person.
- A compromised ElevenLabs workspace: it holds the tool secret and sees live call tokens.
- A backend that ignores the tier it is told.
- Loss of state: everything is in memory and one process. See the README.

## Reporting

Report security problems privately to the repository owner (a GitHub security advisory), not in a public issue.
