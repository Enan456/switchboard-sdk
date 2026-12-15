# switchboard-sdk

A telephone switchboard for AI agents, as a Python library.

One phone number. A caller rings in, proves who they are (PIN, authenticator code, or a call back to
the number on record), and is put through to an agent by name or extension. The agent's fast voice is
an ElevenLabs voice agent; the real work runs in the background on any OpenAI-compatible
chat-completions backend, and the result is read out on the call, or brought back with a call later.

The switchboard decides who the caller is and what they may reach. No model ever does.

[![Watch: switchboard-sdk in 23 seconds](media/switchboard-sdk.jpg)](https://youtu.be/PB84_yZaQwo)

*A 23-second tour: click to watch on YouTube, or [download the file](media/switchboard-sdk.mp4). The call shown is illustrative. Music: Sascha Ende, ende.app (CC BY 4.0).*

- Python 3.12+, FastAPI, httpx. No other runtime dependencies.
- Proprietary; see `LICENSE`.

## Architecture

```
                 PSTN
                  |
              +--------+   signed webhooks    +----------------------------------------------+
   caller <-->| Twilio |--------------------->| switchboard_sdk (one FastAPI app)            |
              +--------+   TwiML back         |                                              |
                  ^                           |  telephony.frontdoor   signature, tier, PIN, |
                  | media                     |                        TOTP, call-back       |
                  v                           |  telephony.turns       Twilio speech fallback|
          +----------------+  register-call   |  voice.eleven          hand-off, tool gate,  |
          | ElevenLabs     |<-----------------|                        connect / task / check|
          | voice agents   |  tool webhooks   |  voice.results         results kept past the |
          | (one per agent)|----------------->|                        call, quiet hours,    |
          +----------------+  secret + token  |                        the call back         |
                                              |  agents.bridge         tier check, jobs      |
                                              |  meetings.*            (experimental)        |
                                              +---------+-------------+----------------------+
                                                        |             |
                                 chat-completions (SSE) |             | KV reads
                                                        v             v
                                         +---------------------+  +--------------------------+
                                         | your agents:        |  | SecretStore:             |
                                         | any OpenAI-         |  | OpenBao/Vault, env vars, |
                                         | compatible gateway  |  | or your own              |
                                         +---------------------+  +--------------------------+
```

| Module | What it holds |
|---|---|
| `switchboard_sdk.auth` | `Tier`, PIN hashing and verification, TOTP, the failed-attempt `Lockout` |
| `switchboard_sdk.telephony` | Twilio signature validation, TwiML helpers, `CallState`/`CallRegistry`, `TwilioCallPlacer`, the turn-based flow, and the front door (`telephony.frontdoor.create_front_door`) |
| `switchboard_sdk.voice` | ElevenLabs hand-off (`register-call`), per-call tokens, `ToolGate`, the task endpoints, `ResultDesk` (pending results, quiet hours, retries, routine endpoints), and the sync CLI (`voice.sync`) |
| `switchboard_sdk.agents` | `AgentBridge` (tier-aware background jobs, session keys), `ChatCompletions` |
| `switchboard_sdk.meetings` | Meet code parsing, the Attendee bot client and webhook verification, `MeetingManager`, calendar-invitation parsing, invitation authentication and allowlist, the IMAP poller, the join scheduler |
| `switchboard_sdk.secrets` | `SecretStore` protocol; `OpenBaoStore`, `EnvSecretStore`, `MemorySecretStore` |
| `switchboard_sdk.directory` | `Directory`, `Agent`, `Person`, loaded from JSON |
| `switchboard_sdk.protocols` | The pluggable parts in one place: `SecretStore`, `DirectoryLike`, `Bridge`, `CallPlacer`, `BotClient`, `FastLLM` |
| `switchboard_sdk.app` | `create_app(...)` and `create_app_from_env(...)` |

## Quick start

```bash
uv sync                      # creates .venv with the dev tools
uv run pytest -q
uv run ruff check
```

Run the example (every value in it is fake until you fill in `.env`):

```bash
cp .env.example .env         # then edit; chmod 600 .env
uv run --env-file .env uvicorn --factory examples.app:build --port 8080
curl -s http://127.0.0.1:8080/healthz
```

Or compose it yourself:

```python
from switchboard_sdk import Directory, EnvSecretStore, create_app
import os

app = create_app(
    public_url="https://switchboard.example.com",     # what Twilio calls; signatures are checked against it
    directory=Directory.load("config/directory.json"),
    auth_token=os.environ["TWILIO_AUTH_TOKEN"],
    secrets=EnvSecretStore(os.environ),
    mode="turns",                                     # or "eleven" with eleven_config=ElevenConfig.load(...)
)
```

or let the environment decide everything: `uvicorn --factory switchboard_sdk.app:create_app_from_env`.

Point your Twilio number's voice webhook at `<public_url>/twilio/voice` and its status callback at
`<public_url>/twilio/status` (both POST). Without the status callback the switchboard never learns
that an inbound call ended, and nothing is kept for a call back.

For eleven mode, build the voice agents with the sync CLI first: [docs/elevenlabs-sync.md](docs/elevenlabs-sync.md).

### The directory

`examples/config/directory.example.json` shows the shape. Agents have a name, an all-digit
extension (`"0"` is the operator and must exist), optional spoken `aliases`, and
`known_tier_allowed` (may a caller on tier `known` reach it). People have a username, an E.164
phone number, the **maximum** tier they can reach (`known` or `admin`), and optionally a
`pin_hash` (`switchboard_sdk.auth.hash_pin("4826")`). Where the JSON comes from is up to you: an HR
system, a spreadsheet, a file you edit.

## Security model in brief

Full text: [docs/security.md](docs/security.md).

- Every Twilio request is checked against `X-Twilio-Signature`; unsigned requests get 403.
- Tiers (`ANONYMOUS < KNOWN < ADMIN < ADMIN_DESTRUCTIVE`) are decided in code and kept in
  `CallRegistry`. A tier is never put in TwiML and never read from a request body.
- Caller ID is a hint. It grants `KNOWN` only while the number's owner has no PIN; once a PIN
  exists the number alone is worth nothing.
- A PIN gives `KNOWN`. `ADMIN` needs a second factor: an authenticator code, or the call back
  (give the PIN, hang up, the switchboard rings the number on record, press a key).
- Wrong codes: 3 per call, 5 per hour per person, then locked for a day.
- An ElevenLabs tool call must carry the shared secret (constant-time compare) and the token of a
  live, verified call. Who the caller is, their tier and the agent they are with come from the
  call that token names.
- The agent backend is told the tier in a system message; the caller's words are marked untrusted.
  Each call, agent and tier gets its own session key.
- A result call back grants at most the tier the job ran at, only on the very call the switchboard
  placed, once, within ten minutes.
- Logs never carry tokens, secrets, PINs, phone numbers, or what was said.

## Configuration reference

`create_app_from_env` reads these. `.env.example` lists them with comments.

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHBOARD_PUBLIC_URL` | required | Public base URL Twilio calls |
| `SWITCHBOARD_DIRECTORY` | required | Path of the directory JSON |
| `SWITCHBOARD_MODE` | `turns` | `turns`, `eleven`, or `stream` |
| `SWITCHBOARD_ELEVEN_CONFIG` | `config/elevenlabs.json` | Eleven mode: agent map written by the sync CLI |
| `SWITCHBOARD_CALLBACK_PIN` | `on` | `off`: an admin calling from their number is rung straight back without a PIN |
| `SWITCHBOARD_QUIET_HOURS` | `22:00-07:00` | Nobody is rung back with a result in this window; `off` for none. A default, not a recommendation |
| `SWITCHBOARD_TZ` | `UTC` | IANA zone of the quiet hours. Set it to where your callers are |
| `SWITCHBOARD_AGENT_MODEL` | `default` | The `model` field sent to agent backends |
| `SWITCHBOARD_SECRETS` | `openbao` if `BAO_ADDR` is set, else `env` | Which secret store |
| `BAO_ADDR`, `BAO_ROLE_ID`, `BAO_SECRET_ID` | | OpenBao/Vault AppRole |
| `SWITCHBOARD_SECRET_PREFIX`, `SWITCHBOARD_SECRET_MOUNT` | `switchboard`, `secret` | Where the secrets live in the KV v2 store |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` | | Env store: Twilio |
| `ELEVENLABS_API_KEY`, `SWITCHBOARD_TOOL_SECRET` | | Env store: ElevenLabs key, and the shared secret its tools send back |
| `SWITCHBOARD_AGENT_<NAME>_URL`, `_TOKEN` | | Env store: one backend per agent |
| `SWITCHBOARD_TOTP_<USERNAME>` | | Env store: a person's base32 TOTP secret |
| `SWITCHBOARD_ROUTINE_WEBHOOK_URL`, `_SECRET` | | Env store, optional, only together: a routine that drives result call backs |
| `SWITCHBOARD_MEET_*`, `SWITCHBOARD_FAST_LLM_*`, `SWITCHBOARD_PERSONAS` | | Meetings and invitations: [docs/meetings.md](docs/meetings.md) |

Secrets in the OpenBao store, under `<mount>/<prefix>/`:

| Path | Keys |
|---|---|
| `twilio` | `account_sid`, `auth_token`, `from_number` |
| `elevenlabs` | `api_key`, `tool_secret`; optional `routine_webhook_url`, `routine_webhook_secret` |
| `agents/<agent name>` | `url`, `gateway_token` |
| `totp/<username>` | `secret` |
| `meet` | `api_key`, `webhook_secret`; optional `fast_llm_key`, `mail_user`, `mail_password`, `mail_trust_value` |

### HTTP routes

| Route | From | Check |
|---|---|---|
| `POST /twilio/voice`, `/status`, `/auth`, `/callback` | Twilio | signature |
| `POST /twilio/operator`, `/route`, `/turn`, `/said`, `/wait` | Twilio | signature |
| `POST /twilio/eleven/resume` | Twilio | signature |
| `POST /twilio/eleven/connect`, `/task`, `/task/check`, `/task/callback` | ElevenLabs tools | shared secret and call token |
| `POST /twilio/eleven/callback/request`, `/status`, `/missed` | a routine | shared secret |
| `POST /twilio/eleven/meet/join`, `/leave` | ElevenLabs tools | shared secret and call token |
| `POST /meet/webhook` | the meeting bot layer | HMAC signature |
| `GET /healthz` | anyone | none; counts only |

Only `/twilio/*` needs to be reachable from the internet. Keep `/meet/webhook` and `/healthz` private.

## What is proven and what is not

This code was extracted from one private deployment. Be clear about what that does and does not show.

**Proven on real phone calls, in the deployment it came from:**

- The call-back verification: PIN, hang up, the switchboard rings the number on record, key press, admin.
- The task hand-off in eleven mode: a verified call handed to an ElevenLabs voice agent, `start_task`
  and `check_task` against a real agent backend, and the result read out on the call.

**Tested only with fakes (unit tests against stand-ins; never run against the real services):**

- Meetings: joining a Google Meet through the Attendee bot layer, transcripts, chat replies, notes.
- Inviting an agent by calendar email: the IMAP poller, invitation authentication, the scheduler.
- Result call backs: ringing the caller back with a finished job, the PIN on that call, the retries.
- The routine endpoints (`/twilio/eleven/callback/*`) and firing an external routine.

**New in this package and not yet run live at all:** the packaging itself. `EnvSecretStore`,
`MemorySecretStore`, the configurable secret prefix and mount, `TwilioCallPlacer` as a class,
`create_app_from_env`'s store selection, the sync CLI's new flags (`--public-url`, `--operator`,
`--llm`, `--bao-secret`, secrets from the environment) and the example app are covered by unit
tests only. The ported logic is unchanged, but nobody has placed a call through this tree.

Other limits worth knowing:

- All call state, jobs and pending results are in memory. A restart during a call strands it, and a
  caller who was promised a call back before a restart does not get one. One process only.
- `stream` mode answers with `<Connect><Stream>` pointing at `<public_url>/twilio/stream`; the
  media-stream consumer itself is not part of this package.
- The sync CLI talks to ElevenLabs API surfaces (structured procedures) that may change.
- English only: prompts, spoken-digit parsing and the voice settings.

## Development

```bash
uv run pytest -q        # all tests; no network, no secrets
uv run ruff check
```

`tests/` holds the source project's tests, ported with the code, plus `tests/test_sdk.py` for what is
new here. CI (`.github/workflows/tests.yml`) runs both commands on every push and pull request.
