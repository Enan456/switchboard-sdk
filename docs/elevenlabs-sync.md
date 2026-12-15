# The ElevenLabs sync CLI

`switchboard-elevenlabs-sync` (or `python -m switchboard_sdk.voice.sync`) builds the voice agents of
one ElevenLabs workspace from persona files. It creates or updates, by name:

- the workspace secret `switchboard_tool_secret`;
- the webhook tools `connect_agent`, `start_task`, `check_task` and `request_callback`, each a `POST`
  to `<public url>/twilio/eleven/...` carrying the shared secret and the call token;
- one agent per persona, named `switchboard-<persona name>`;
- on each agent, its structured procedures (below).

Then it reads everything back, compares it with what it sent, and writes the agent map that eleven
mode loads. It finds each object by name and updates it, so running it again creates nothing new and
the agent ids stay the same. It uses the standard library only.

## Inputs

| Input | Default | What |
|---|---|---|
| `--public-url` / `SWITCHBOARD_PUBLIC_URL` | required, `https://` | The switchboard the tools call |
| `--personas` | `personas/` | One `<name>.md` per agent; see `examples/personas/` |
| `--voices` | `config/voices.json` | `{"<persona name>": {"voice_id": "...", "voice_name": "..."}}`, one distinct voice each, all present in the workspace (`GET /v1/voices`); see `examples/config/voices.example.json` |
| `--out` | `config/elevenlabs.json` | The agent map: `{"operator": id, "agents": {name: id}}` |
| `--operator` | `operator` | Name of the persona that is the operator |
| `--llm` | see `LLM` in the module | The ElevenLabs LLM id for every agent |
| `--env-file` | `.env` | Optional file with the secret variables below |
| `--bao-secret` | `secret/data/switchboard/elevenlabs` | KV v2 API path, when the secrets come from OpenBao |

Secrets: `ELEVENLABS_API_KEY` and `SWITCHBOARD_TOOL_SECRET` from the environment or the env file. If
either is missing, the CLI logs in to OpenBao with `BAO_ADDR`, `BAO_ROLE_ID`, `BAO_SECRET_ID` and
reads `api_key` and `tool_secret` from `--bao-secret`. Neither value is ever printed; API error
bodies are scrubbed of them before display.

The tool secret must be the same value the switchboard reads (`tool_secret` in the secret store, or
`SWITCHBOARD_TOOL_SECRET`).

## Running it

```bash
switchboard-elevenlabs-sync --public-url https://switchboard.example.com --dry-run   # prints the plan, writes nothing
switchboard-elevenlabs-sync --public-url https://switchboard.example.com             # create or update, read back, write the ids
switchboard-elevenlabs-sync --public-url https://switchboard.example.com --only atlas  # write one agent only
switchboard-elevenlabs-sync --public-url https://switchboard.example.com --with-meet   # also the meeting tools
```

The last line reads `read-back ok: N tools, N agents, N procedures match`. Exit status 2 means the
API stored something different from what was sent; the differences are listed. Exit status 1 is an
API error.

The persona `name` values must equal the directory's agent names: the agent map is keyed by them.

The CLI deletes nothing. An agent whose persona file is removed stays in the workspace until it is
deleted by hand, and so does a procedure the CLI no longer defines (listed as `not managed by this
script`).

Do not run it during a live call, and note that it needs no restart of the switchboard unless the
agent map changed.

## Persona files

Front matter with `name`, `spoken_name`, `extension`, `voice_brief` and `greeting`, then four
sections: `# Personality`, `# Environment`, `# Tone`, `# What it knows`. The CLI appends the shared
rules (`PERSONA_RULES`, or `OPERATOR_RULES` for the operator). The operator's prompt also gets a
directory table built from the first bullet of every other persona's `What it knows`.

## Dynamic variables

Every hand-off from the switchboard sends `caller_name`, `caller_tier`, `agent_name`,
`pending_result` and `secret__call_token`. ElevenLabs refuses a conversation that leaves a variable
of the prompt unset, so every agent carries a placeholder for each; `tests/test_elevenlabs_sync.py`
checks that the two sides agree.

## Procedures

The tool sequences are ElevenLabs *structured procedures* (API type `deterministic`): a trigger and
a fixed list of steps that the platform runs in order. The prompt keeps the personality and free
conversation; the rules only say when a procedure applies.

| Agent | Procedure | Steps |
|---|---|---|
| personas, operator | `Hand off a task` | `start_task`; refused: say why and stop; busy: say so; else one line that it is handed over; then four `check_task` calls |
| personas, operator | `Mind the task` | six more `check_task` calls; the agent starts it again while the task is still running |
| personas | `Switch agent` | `connect_agent`; refused: give the reason |
| operator | `Route the call` | `connect_agent`; refused: give the reason, and for a caller on tier `known` suggest the call-back or authenticator step |

After each `check_task`: `done` gives the result, `failed` says so and offers a retry, `none` says
no task is running. After every second check that still says `running` the caller hears a fixed
line, unless the caller has spoken, in which case the procedure ends so the agent can answer.

What to keep in mind when changing them:

- Each tool copies the `status` of its response into a dynamic variable (`STATUS_VARS`), and the If
  steps compare that variable. The model does not decide which way a procedure goes after a tool
  call; it only words the replies.
- A structured procedure cannot loop. One pass is a fixed number of checks (`HANDOFF_WAITS`,
  `MIND_WAITS`); the next pass starts because the trigger of `Mind the task` matches, which is the
  model's choice. Two procedures that call each other pass validation and then hang the call.
- The procedure drafts and the prompt are published by the one `PATCH` of the agent. If a procedure
  fails validation, that `PATCH` fails, the CLI stops, and nothing on that agent has changed.
- The steps run on the agent's LLM, one model call per step, with the procedure text in context, so
  a long task costs many input tokens. Measure before choosing a larger model.

## Result call backs and routines

`request_callback` lets a caller ask to be rung when a running task is done. The switchboard's
built-in driver then rings them (after 10 and then 30 minutes if undelivered, 3 attempts in all).

Alternatively an external routine can drive the attempts: when the secret store holds both
`routine_webhook_url` and `routine_webhook_secret`, the switchboard fires that webhook once per
finished task

```
POST <routine_webhook_url>        X-Webhook-Secret: <routine_webhook_secret>
{"task_id": "...", "agent": "<directory agent name>", "caller_ref": "..."}
```

and the routine calls back with `X-Switchboard-Secret`:

| Route | Body | Answer |
|---|---|---|
| `POST /twilio/eleven/callback/request` | `{"task_id", "caller_ref"}` | `{"status": "dialing" \| "delivered" \| "unknown" \| "quiet_hours" \| "exhausted"}` |
| `POST /twilio/eleven/callback/status` | `{"task_id"}` | `{"outcome": "delivered" \| "no_answer" \| "busy" \| "auth_failed" \| "dialing" \| "unknown"}` |
| `POST /twilio/eleven/callback/missed` | `{"task_id"}` | `{"status": "noted"}` |

The CLI does not create the routine. If firing it fails, the built-in driver takes that task.

Result call backs and the routine endpoints have been tested with fakes only.
