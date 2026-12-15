"""Sync the switchboard's ElevenLabs voice agents from personas/*.md.

Creates or updates, by name, in one ElevenLabs workspace:

  * the workspace secret ``switchboard_tool_secret``
  * the webhook tools: ``connect_agent``, ``start_task``, ``check_task``, ``request_callback``
  * one agent per persona, named ``switchboard-<persona name>``
  * on each agent, the structured procedures that run the tool sequences step
    by step (hand off and mind a task; switch agent, or on the operator, route
    the call). The operator is the front desk: it routes, and it hands requests
    of its own to its backing agent with the same task tools as the others.

then reads every agent back to verify it and writes the agent map
(``config/elevenlabs.json``) that eleven mode loads. Running it twice changes nothing.

Standard library only. The ElevenLabs API key and the tool secret come from the
environment (``ELEVENLABS_API_KEY``, ``SWITCHBOARD_TOOL_SECRET``) or, when those are
unset, from OpenBao/Vault (``<mount>/<prefix>/elevenlabs``: ``api_key``, ``tool_secret``)
with the AppRole in ``BAO_ADDR``, ``BAO_ROLE_ID``, ``BAO_SECRET_ID`` (environment or
``--env-file``). Nothing secret is ever printed; error bodies are scrubbed before display.

    switchboard-elevenlabs-sync --public-url https://switchboard.example.com --dry-run
    switchboard-elevenlabs-sync --public-url https://switchboard.example.com
    switchboard-elevenlabs-sync --public-url ... --only atlas    # one agent, to try a change

(or ``python -m switchboard_sdk.voice.sync``).

Meetings addition (search for "MEETINGS ADDITION"): ``--with-meet`` also creates the
``join_meeting`` and ``leave_meeting`` tools and gives them, with one more prompt
section, to every persona agent. Off by default: use it only once the switchboard
runs with SWITCHBOARD_MEET_BOT_URL set, or the tools would call routes that are not there.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# --- settings shared by all agents -----------------------------------------

# One model for every agent; ``--llm`` overrides it. It must be listed by
# GET /v1/convai/llm/list for the workspace, be tool-capable and accept the
# reasoning effort below (a low effort keeps time-to-first-token low).
LLM = "gemini-3.5-flash-lite"
LLM_REASONING_EFFORT = "minimal"
LLM_TEMPERATURE = 0.3

TTS_MODEL = "eleven_flash_v2"  # fast English-only model
AUDIO_FORMAT = "ulaw_8000"  # what Twilio media streams carry
LANGUAGE = "en"
MAX_DURATION_SECONDS = 3600
TURN_TIMEOUT_SECONDS = 7
TURN_EAGERNESS = "normal"

API_BASE = "https://api.elevenlabs.io"
SWITCHBOARD_URL = "https://switchboard.example.com"  # set by --public-url
SECRET_NAME = "switchboard_tool_secret"
AGENT_PREFIX = "switchboard-"
OPERATOR = "operator"  # the persona that is the operator; set by --operator
CALL_TOKEN_VAR = "secret__call_token"
CHECK_WAIT_SECONDS = 15

BAO_SECRET = "secret/data/switchboard/elevenlabs"  # KV v2 API path; set by --bao-secret
DEFAULT_ENV_FILE = ".env"

# --- prompt text ------------------------------------------------------------

# The fixed tool sequences live in the procedures below (PERSONA_PROCEDURES,
# OPERATOR_PROCEDURES). The prompt only says when to use them and what must
# hold between their steps; keep the two in step when either changes.
CALLBACK_DESCRIPTION = (
    "Arrange for the switchboard to ring the caller back when the running task is finished. Use it "
    "only when the caller asks to be called back, or says they are hanging up while a task is "
    'running. It returns {"status":"will_call_back"} or {"status":"refused","reason":...}. After '
    '"will_call_back", tell the caller they will be rung when it is done and will be asked for their '
    'PIN, and that nobody is rung at night. After "refused", tell the caller the reason.'
)

PERSONA_RULES = """\
# Goal

The caller is {{caller_name}}. The switchboard has verified them. Their tier is {{caller_tier}}.
You are the fast voice of the real agent. Chat, and answer from what you know.
You cannot look anything up or change anything yourself. The real agent does that in the background.
Hand over anything that needs real data, a lookup or an action. Then report what comes back.

# Tools

Your procedures run these tools step by step. Start the matching procedure. This section is only a reminder.

## start_task and check_task

Anything that needs real data, a lookup or an action goes to the real agent. Start the hand-over procedure for it.
Small talk, opinions and questions about what you do are not tasks. Answer those yourself.
After a hand-over a task is running until `check_task` reports "done" or "failed".
The hand-over procedure minds the task for a while. If it ends and the task is still running, start the procedure that minds the task again, at once and without speaking. Repeat until the task is done or has failed.
While a task is running, the only other thing you do is answer the caller.
You cannot see progress. Never say "almost" or "nearly". Never name a step or say how close it is.
Never invent a result. Never say work was done before `check_task` reports "done". This step is important.
If the caller asks to be called back when a running task is done, or says they must hang up while one is running, call `request_callback` and tell them what it answered. Never offer a call back when no task is running.
If {{pending_result}} is yes, say you have the result of the task they left you with and call `check_task` straight away.

## connect_agent

When the caller asks for another agent or for the operator, start the procedure that switches the line.
After a "connecting" result, say nothing more: call `skip_turn`. The line switches.

## end_call

Use `end_call` only when the caller clearly says goodbye or says they are done. A "no" in answer to something you offered is not a goodbye: ask what else they need. Never end the call while a task is running.

# Guardrails

Never read out or guess a code, token or PIN.
Never claim to have checked or changed something yourself.
When a procedure has just spoken for you and no task is running, add nothing in the same turn: call `skip_turn`.
Reply in one to three short spoken sentences. No lists. No markdown.
Stay in character. Being correct comes before being in character.
"""

OPERATOR_RULES = """\
# Goal

The caller is {{caller_name}}. The switchboard has verified them. Their tier is {{caller_tier}}.
You are the concierge at the front desk, and the fast voice of the real concierge, which works in the background.
Do one of three things with each request:
1. Route. When the caller names an agent or an extension, or agrees to be connected, connect them.
2. Answer briefly yourself. Small talk, "who is available" and "what does this agent do" you answer from the directory above. Those questions connect no one and are not tasks.
3. Hand it to the real concierge. A general question that needs a lookup, and any errand such as finding or booking a restaurant, a taxi, a flight, flowers or tickets, goes to your own backing agent with `start_task`.
When a request is another agent's job, such as a server, a download, a backup or a secret, do not hand it to the concierge. Name the agent whose job it is and offer to connect.
You cannot look anything up or change anything yourself.

# Tools

Your procedures run these tools step by step. Start the matching procedure. This section is only a reminder.

## connect_agent

When the caller names an agent or an extension, start the procedure that routes the call. It runs `connect_agent`.
After a "connecting" result, say nothing more: call `skip_turn`. The line switches.
After a "refused" result the caller hears the reason it gave, never just "unavailable".
Never explain where a code comes from. If asked, say the owner sets that up.

## start_task and check_task

A request for the concierge itself goes to the real concierge. Start the hand-over procedure for it.
After a hand-over a task is running until `check_task` reports "done" or "failed".
The hand-over procedure minds the task for a while. If it ends and the task is still running, start the procedure that minds the task again, at once and without speaking. Repeat until the task is done or has failed.
While a task is running, the only other thing you do is answer the caller.
You cannot see progress. Never say "almost" or "nearly". Never name a step or say how close it is.
Never invent a result, an option, a price or a time. Never say anything was found, booked, ordered or paid before `check_task` reports it. This step is important.
When the result offers options, read at most three, then ask which one. When it asks for a confirmation, ask the caller, and hand their answer over as a new task.

## end_call

Use `end_call` only when the caller clearly says goodbye or says they are done. A "no" in answer to something you offered is not a goodbye: ask what else they need. Never end the call while a task is running.

# Guardrails

Never read out or guess a code, token or PIN.
Never take a card number. If the caller starts to read one out, stop them and say the owner completes payment themselves.
Never invent an agent or an extension that is not in the directory.
Never claim to have checked, booked or changed something yourself.
When a procedure has just spoken for you and no task is running, add nothing in the same turn: call `skip_turn`.
Reply in one to three short spoken sentences. No lists. No markdown.
"""

CONNECT_DESCRIPTION = (
    "Connect the caller to another agent or to the operator. Use it when the caller asks for a "
    "different agent, an extension, or the operator. First say one short line, for example "
    '"Putting you through to Atlas." Then call this tool. It returns '
    '{"status":"connecting","target":...} or {"status":"refused","reason":...}. After a '
    '"connecting" result say nothing more: the line switches to the other agent. After a '
    '"refused" result tell the caller the reason.'
)
START_DESCRIPTION = (
    "Hand a request to the real agent, which works on it in the background. Use it for anything "
    "that needs real data, a lookup or an action. On the operator's line the real agent is the "
    "concierge. It returns at once with "
    '{"status":"started"}, {"status":"busy"} when a task is already running, or '
    '{"status":"refused","reason":...}. It never returns the result itself: call check_task for '
    "that."
)
CHECK_DESCRIPTION = (
    "Check the task started with start_task. It waits a few seconds for the task and returns "
    '{"status":"running","elapsed_seconds":n}, {"status":"done","result":text}, '
    '{"status":"failed","detail":text} or {"status":"none"} when no task exists. While the status '
    'is "running", call it again. Only a "done" status means the work is finished.'
)


# === MEETINGS ADDITION (agents attending Google Meet) — begin =================
# Used only with --with-meet. The endpoints are in switchboard_sdk/meetings/http.py and
# authenticate exactly like the three tools above.

WITH_MEET = False  # set by --with-meet

MEET_RULES = """\
## join_meeting and leave_meeting

You can attend a Google Meet as a silent notetaker. You join as a guest shown as your name followed by "— AI notetaker", transcribe, answer in the meeting chat when someone mentions you, and write notes when it ends.
Use `join_meeting` when the caller asks you to join, attend or sit in on a Google Meet. Ask for the meeting code if they have not given it. A code is ten letters in groups of three, four and three.
Pass the code exactly as you heard it, letter by letter. Do not guess or correct letters. If unsure, read the letters back first.
After a "joining" result, tell the caller the code you joined and that they must admit you when you knock.
After a "refused" result, tell the caller the reason it gave.
You are in one meeting at a time. Use `leave_meeting` when the caller asks you to leave the meeting.
You cannot hear the meeting on this call. Never claim to know what is being said in it.
"""

JOIN_DESCRIPTION = (
    "Send yourself to a Google Meet as a silent AI notetaker. Use it when the caller asks you to "
    "join, attend or sit in on a Google Meet and has given the meeting code or link. Pass the code "
    'exactly as heard. It returns {"status":"joining","meeting":"abc-defg-hij","note":...} or '
    '{"status":"refused","reason":...}. After "joining", tell the caller the code and that they '
    'must admit you when you knock. After "refused", tell the caller the reason.'
)
LEAVE_DESCRIPTION = (
    "Leave the Google Meet you are attending. Use it when the caller asks you to leave the "
    'meeting. It returns {"status":"left"} or {"status":"refused","reason":...}. Notes are '
    "written after you leave."
)


def meet_tool_specs() -> dict[str, dict]:
    """name -> arguments for tool_configs' ``webhook`` helper."""
    return {
        "join_meeting": {
            "description": JOIN_DESCRIPTION,
            "path": "/twilio/eleven/meet/join",
            "properties": {
                "meeting": {
                    "type": "string",
                    "description": (
                        "The Google Meet code or link exactly as the caller gave it, for example "
                        "'a b c dash d e f g dash h i j' or 'abc-defg-hij'."
                    ),
                }
            },
            "required": ["meeting"],
            "extra": {"pre_tool_speech": "force"},
        },
        "leave_meeting": {
            "description": LEAVE_DESCRIPTION,
            "path": "/twilio/eleven/meet/leave",
            # The endpoint reads nothing from the body; a constant keeps the schema non-empty.
            "properties": {"action": {"type": "string", "constant_value": "leave"}},
            "required": ["action"],
            "extra": {"pre_tool_speech": "force"},
        },
    }


# === MEETINGS ADDITION — end ==================================================


def tool_configs(secret_id: str) -> dict[str, dict]:
    """The three webhook tools, in the shape POST /v1/convai/tools accepts."""
    headers = {
        "X-Switchboard-Secret": {"secret_id": secret_id},
        "X-Call-Token": {"variable_name": CALL_TOKEN_VAR},
    }

    def webhook(name, description, path, properties, required, **extra):
        config = {
            "type": "webhook",
            "name": name,
            "description": description,
            "response_timeout_secs": 20,
            "interruption_mode": "allow",
            "pre_tool_speech": "auto",
            "execution_mode": "immediate",
            "dynamic_variables": {
                "dynamic_variable_placeholders": {CALL_TOKEN_VAR: "placeholder"}
            },
            # The procedures branch on this variable, not on the model's reading.
            # Tools no procedure branches on (the meeting tools) assign nothing.
            "assignments": [
                {"source": "response", "dynamic_variable": STATUS_VARS[name], "value_path": "status"}
            ] if name in STATUS_VARS else [],
            "api_schema": {
                "url": SWITCHBOARD_URL + path,
                "method": "POST",
                "content_type": "application/json",
                "request_headers": headers,
                "request_body_schema": {
                    "type": "object",
                    "description": "JSON body of the request.",
                    "properties": properties,
                    "required": required,
                },
            },
        }
        config.update(extra)
        return config

    tools = {
        "connect_agent": webhook(
            "connect_agent",
            CONNECT_DESCRIPTION,
            "/twilio/eleven/connect",
            {
                "target": {
                    "type": "string",
                    "description": "The agent's name or extension the caller asked for, or 'operator'.",
                }
            },
            ["target"],
            pre_tool_speech="force",
            # Let the "putting you through" line finish before the line switches.
            execution_mode="post_tool_speech",
        ),
        "start_task": webhook(
            "start_task",
            START_DESCRIPTION,
            "/twilio/eleven/task",
            {
                "request": {
                    "type": "string",
                    "description": (
                        "The caller's request restated completely and specifically in plain "
                        "words, including any names, numbers and constraints they gave."
                    ),
                }
            },
            ["request"],
            # It returns at once, and the hand-over procedure speaks right after it.
            pre_tool_speech="off",
        ),
        "request_callback": webhook(
            "request_callback",
            CALLBACK_DESCRIPTION,
            "/twilio/eleven/task/callback",
            # The endpoint reads nothing from the body; a constant keeps the schema non-empty.
            {"action": {"type": "string", "constant_value": "call_back"}},
            ["action"],
            pre_tool_speech="off",
        ),
        "check_task": webhook(
            "check_task",
            CHECK_DESCRIPTION,
            "/twilio/eleven/task/check",
            {"wait_seconds": {"type": "integer", "constant_value": CHECK_WAIT_SECONDS}},
            ["wait_seconds"],
            response_timeout_secs=30,
            # The procedure says the "still working" line; the sound fills the wait.
            pre_tool_speech="off",
            tool_call_sound="typing",
            tool_call_sound_behavior="always",
        ),
    }
    if WITH_MEET:  # MEETINGS ADDITION
        for name, spec in meet_tool_specs().items():
            tools[name] = webhook(name, spec["description"], spec["path"], spec["properties"], spec["required"],
                                  **spec["extra"])
    return tools


# --- procedures -------------------------------------------------------------
#
# ElevenLabs "structured" procedures (API type "deterministic"): a trigger and a
# fixed list of typed steps that the platform runs in order. They carry the tool
# sequences; the prompt keeps the personality and free conversation.
#
# Each tool copies the "status" of its response into a dynamic variable (see
# STATUS_VARS and tool_configs), and the If steps test that variable with an
# expression. So which way a procedure goes after a tool call is not left to the
# model; the model only words the Tell steps.
#
# Structured procedures cannot loop: there is no loop step, a procedure may not
# call itself, and two that call each other pass validation but hang the call.
# So minding a task is done in passes. The hand-over
# procedure makes the first checks itself. If the task is still running when
# they are used up, the procedure ends, free conversation resumes, and the
# trigger of PROC_MIND starts the next pass. That restart is the model's choice;
# everything inside a pass is fixed.

PROC_HANDOFF = "Hand off a task"
PROC_MIND = "Mind the task"
PROC_SWITCH = "Switch agent"
PROC_ROUTE = "Route the call"
PROCEDURE_TYPE = "deterministic"

# Dynamic variable that receives the "status" field of each tool's response.
STATUS_VARS = {
    "start_task": "start_status",
    "check_task": "task_status",
    "connect_agent": "connect_status",
}

# Seconds each check_task call waits: the checks of the hand-over procedure, then
# the checks of one pass of PROC_MIND. A check returns as soon as the task ends,
# so the length only sets how often the caller hears a line. The values differ so
# that a test can mock one check apart from another (running, running, done).
HANDOFF_WAITS = (11, 12, 13, 14)
MIND_WAITS = (15, 15, 15, 15, 15, 15)
# After every second check that still says "running" the caller hears one of
# these, word for word. Fixed text: no progress can be invented.
STILL_WORKING = ("Still on it.", "Still working on it.", "Not back yet.", "Still waiting on it.")

END_PROCEDURE = {"type": "system_tool", "system_tool_name": "end_procedure"}


def _tell(instruction: str) -> dict:
    return {"type": "tell", "instruction": instruction}


def _status_is(tool: str, value: str) -> dict:
    return {
        "type": "eq_operator",
        "left": {"type": "dynamic_variable", "name": STATUS_VARS[tool]},
        "right": {"type": "string_literal", "value": value},
    }


def _when(expression: dict, *steps: dict) -> dict:
    return {"condition": {"type": "expression", "expression": expression}, "steps": list(steps)}


def _tool(name: str, tool_ids: dict[str, str], failed: str, instruction: str = "",
          overrides: dict | None = None) -> dict:
    step = {
        "type": "tool_call",
        "tool_id": tool_ids[name],
        "tool_name": name,
        # Without a failure handler a failed webhook would end the call.
        "on_failure": {"branches": [], "fallback": [_tell(failed), END_PROCEDURE]},
    }
    if instruction:
        step["instruction"] = instruction
    if overrides:
        step["schema_overrides"] = overrides
    return step


def _check_steps(tool_ids: dict[str, str], wait: int, line: str | None) -> list[dict]:
    """One check_task call and what follows each status it can report."""
    check = _tool(
        "check_task",
        tool_ids,
        'Say exactly these words and nothing else: "I could not check on that just now. It may '
        'still be running."',
        overrides={"request_body.wait_seconds": {"source": "constant", "constant_value": wait}},
    )
    arms = [
        _when(
            _status_is("check_task", "done"),
            _tell(
                "Give the caller the result that check_task just returned, in your own voice. "
                "Lead with the answer. Summarise it in one to three short sentences and offer "
                "the detail. State only what the result says: every figure exactly, nothing added."
            ),
            END_PROCEDURE,
        ),
        _when(
            _status_is("check_task", "failed"),
            _tell(
                "Say plainly that the task failed, with the detail check_task gave if it is "
                "short. Offer to try again. Do not state any result."
            ),
            END_PROCEDURE,
        ),
        _when(
            _status_is("check_task", "none"),
            _tell("Say that no task is running, and ask what the caller needs."),
            END_PROCEDURE,
        ),
    ]
    steps = [check, {"type": "branch", "branches": arms}]
    if line:
        # Still running. Stop minding when the caller has said something, so that
        # free conversation can answer it; the trigger of PROC_MIND resumes minding.
        steps.append(
            {
                "type": "branch",
                "branches": [
                    {
                        "condition": {
                            "type": "llm",
                            "condition": (
                                "The caller has said something new after your most recent "
                                "spoken line. The request that is being worked on does not count."
                            ),
                        },
                        "steps": [END_PROCEDURE],
                    }
                ],
                "fallback": [{"type": "say", "message": line}],
            }
        )
    return steps


def _mind_steps(tool_ids: dict[str, str], waits: tuple) -> list[dict]:
    steps = []
    for number, wait in enumerate(waits, start=1):
        line = STILL_WORKING[(number // 2 - 1) % len(STILL_WORKING)] if number % 2 == 0 else None
        steps += _check_steps(tool_ids, wait, line)
    return steps


PERSONA_HANDOFF_TRIGGER = (
    "When the caller asks for something that needs real data, a lookup, a check or an "
    "action on a system: anything you cannot answer from what you already know. Also "
    "when the caller asks to retry a task that failed. Not for small talk, opinions "
    "or questions about what you do, and not while a task is already running."
)
PERSONA_HANDED_OVER = (
    "Tell the caller in one short line, in character, that the request is "
    "handed over to the real agent. Nothing else: no result, no progress."
)
# The operator hands over only what is the concierge's own to do. Naming an agent
# is PROC_ROUTE's trigger, and another agent's job is answered with that agent's name.
OPERATOR_HANDOFF_TRIGGER = (
    "When the caller asks the concierge itself for something that needs a lookup or research: a "
    "general question you cannot answer from what you already know, or an errand such as finding "
    "or booking a restaurant, a taxi, a flight, flowers or tickets. Also when the caller answers a "
    "question the last result asked, such as which option or whether to go ahead, and when the "
    "caller asks to retry a task that failed. Not when the caller names an agent or an extension "
    "or agrees to be connected, not for questions about who is available or what an agent does, "
    "not for work that is another agent's job, and not while a task is already running."
)
OPERATOR_HANDED_OVER = (
    "Tell the caller in one short line that you are looking into it. Nothing else: no result, "
    "no progress."
)


def task_procedures(tool_ids: dict[str, str], handoff_trigger: str, handed_over: str) -> list[dict]:
    """The two procedures that hand a task to the backing agent and mind it."""
    return [
        {
            "name": PROC_MIND,
            "trigger": (
                "When a task handed over with start_task is still running and the procedure "
                'that was minding it has ended: the latest check_task result has status "running" '
                'and no "done" or "failed" result has come since. Also when the caller asks '
                "whether the task is finished."
            ),
            "steps": _mind_steps(tool_ids, MIND_WAITS),
        },
        {
            "name": PROC_HANDOFF,
            "trigger": handoff_trigger,
            "steps": [
                _tool(
                    "start_task",
                    tool_ids,
                    'Say exactly these words and nothing else: "The hand-over did not go through. Want me '
                    'to try again?"',
                    instruction=(
                        "Give the full request: restate what the caller asked completely in plain "
                        "words, with every name, number and constraint they gave."
                    ),
                ),
                {
                    "type": "branch",
                    "branches": [
                        _when(
                            _status_is("start_task", "refused"),
                            _tell(
                                "Tell the caller the request was refused, and give the reason "
                                "start_task returned in plain words. Do not say it was handed over."
                            ),
                            END_PROCEDURE,
                        ),
                        _when(
                            _status_is("start_task", "busy"),
                            _tell(
                                "Say in one short line that a task is already running and that "
                                "you are minding that one."
                            ),
                        ),
                    ],
                    "fallback": [_tell(handed_over)],
                },
                *_mind_steps(tool_ids, HANDOFF_WAITS),
            ],
        },
    ]


def persona_procedures(tool_ids: dict[str, str]) -> list[dict]:
    """Procedures of a persona agent."""
    return [
        *task_procedures(tool_ids, PERSONA_HANDOFF_TRIGGER, PERSONA_HANDED_OVER),
        {
            "name": PROC_SWITCH,
            "trigger": (
                "When the caller asks to speak to another agent, asks for an extension, or asks "
                "for the operator or the switchboard."
            ),
            "steps": [
                _tool(
                    "connect_agent",
                    tool_ids,
                    "Say that the line could not be switched just now.",
                    instruction="Set target to the agent's name or extension the caller asked for, or 'operator'.",
                ),
                {
                    "type": "branch",
                    "branches": [
                        _when(
                            _status_is("connect_agent", "refused"),
                            _tell(
                                "Tell the caller the connection was refused, and give the reason "
                                "connect_agent returned in plain words."
                            ),
                        ),
                    ],
                    # "connecting": nothing more is said; the line switches.
                },
            ],
        },
    ]


def operator_procedures(tool_ids: dict[str, str]) -> list[dict]:
    """Procedures of the operator: the task pair the personas have, and routing."""
    reason = (
        "Tell the caller the connection was refused, and give the reason connect_agent returned "
        "in plain words. Do not just say the agent is unavailable."
    )
    call_back = (
        "suggest they call back and complete the call-back or authenticator-code step. Do not "
        "explain where a code comes from."
    )
    refused = _status_is("connect_agent", "refused")
    tier_known = {
        "type": "eq_operator",
        "left": {"type": "dynamic_variable", "name": "caller_tier"},
        "right": {"type": "string_literal", "value": "known"},
    }
    return [
        *task_procedures(tool_ids, OPERATOR_HANDOFF_TRIGGER, OPERATOR_HANDED_OVER),
        {
            "name": PROC_ROUTE,
            "trigger": (
                "When the caller names an agent or an extension they want to reach, or agrees to "
                "be connected to one. Not for questions about who is available or what an agent "
                "does."
            ),
            "steps": [
                _tool(
                    "connect_agent",
                    tool_ids,
                    "Say that the call could not be connected just now.",
                    instruction="Set target to the agent's name or extension from the directory.",
                ),
                {
                    "type": "branch",
                    "branches": [
                        # A caller on tier "known" is refused by every agent closed to that tier.
                        _when(
                            {"type": "and_operator", "children": [refused, tier_known]},
                            _tell(reason + " In the same reply, " + call_back),
                        ),
                        _when(
                            refused,
                            _tell(
                                reason + " If the reason is that the caller is not permitted, "
                                "also " + call_back
                            ),
                        ),
                    ],
                    # "connecting": nothing more is said; the line switches.
                },
            ],
        },
    ]


def procedures_for(persona: dict, tool_ids: dict[str, str]) -> list[dict]:
    if persona["name"] == OPERATOR:
        return operator_procedures(tool_ids)
    return persona_procedures(tool_ids)


def procedure_body(wanted: dict) -> dict:
    """The request body for one procedure."""
    return {
        "name": wanted["name"],
        "type": PROCEDURE_TYPE,
        "trigger": wanted["trigger"],
        "content": json.dumps({"steps": wanted["steps"]}),
    }


def same_procedure(got: dict, want: dict) -> bool:
    if any(got.get(key) != want[key] for key in ("name", "type", "trigger")):
        return False
    try:
        return json.loads(got.get("content") or "") == json.loads(want["content"])
    except ValueError:
        return False


# --- personas ---------------------------------------------------------------


def parse_persona(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"\A---\n(.*?)\n---\n(.*)\Z", text, re.S)
    if not match:
        raise SystemExit(f"{path}: no YAML front matter")
    meta = {}
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        meta[key.strip()] = value
    for key in ("name", "spoken_name", "extension", "voice_brief", "greeting"):
        if not meta.get(key):
            raise SystemExit(f"{path}: front matter lacks '{key}'")
    body = match.group(2).strip()
    for heading in ("# Personality", "# Environment", "# Tone", "# What it knows"):
        if heading not in body:
            raise SystemExit(f"{path}: body lacks section '{heading}'")
    meta["body"] = body
    return meta


def load_personas(directory: Path) -> dict[str, dict]:
    personas = {}
    for path in sorted(directory.glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        persona = parse_persona(path)
        personas[persona["name"]] = persona
    if OPERATOR not in personas:
        raise SystemExit(f"{directory}: no '{OPERATOR}' persona")
    return personas


def one_line_job(persona: dict) -> str:
    """First bullet of the persona's "What it knows" section."""
    section = persona["body"].split("# What it knows", 1)[1]
    for line in section.splitlines():
        line = line.strip()
        if line.startswith("- "):
            return line[2:].replace("|", "/")
    return ""


def directory_table(personas: dict[str, dict]) -> str:
    rows = [
        "# Directory",
        "",
        "| Spoken name | Name | Extension | Job |",
        "|---|---|---|---|",
    ]
    others = [p for p in personas.values() if p["name"] != OPERATOR]
    for p in sorted(others, key=lambda p: int(p["extension"])):
        rows.append(f"| {p['spoken_name']} | {p['name']} | {p['extension']} | {one_line_job(p)} |")
    return "\n".join(rows)


def build_prompt(persona: dict, personas: dict[str, dict]) -> str:
    if persona["name"] == OPERATOR:
        return "\n\n".join([persona["body"], directory_table(personas), OPERATOR_RULES.strip()]) + "\n"
    rules = PERSONA_RULES.strip()
    if WITH_MEET:  # MEETINGS ADDITION: the meeting tools go in with the other tools, before the guardrails
        rules = rules.replace("# Guardrails", MEET_RULES.strip() + "\n\n# Guardrails")
    return "\n\n".join([persona["body"], rules]) + "\n"


def agent_body(persona: dict, personas: dict[str, dict], voice_id: str, tool_ids: dict[str, str]) -> dict:
    operator = persona["name"] == OPERATOR
    # The operator has the task tools too: its requests go to its own backing agent.
    attached = ["start_task", "check_task", "connect_agent"]
    if not operator:  # a task given to the operator is not kept past the call, so it cannot ring back
        attached.append("request_callback")
    if WITH_MEET and not operator:  # MEETINGS ADDITION
        attached += ["join_meeting", "leave_meeting"]
    return {
        "name": AGENT_PREFIX + persona["name"],
        "tags": ["switchboard"],
        "conversation_config": {
            "agent": {
                "first_message": persona["greeting"],
                "language": LANGUAGE,
                "dynamic_variables": {
                    "dynamic_variable_placeholders": {
                        "caller_name": "caller",
                        "caller_tier": "known",
                        "agent_name": persona["spoken_name"],
                        # "yes" when the switchboard attached a finished or running task the caller
                        # left on an earlier call. Every hand-off sends it; "no" is the default.
                        "pending_result": "no",
                        CALL_TOKEN_VAR: "placeholder",
                        # Set by the tools; "none" until one has run.
                        **{variable: "none" for variable in STATUS_VARS.values()},
                    }
                },
                "prompt": {
                    "prompt": build_prompt(persona, personas),
                    "llm": LLM,
                    "reasoning_effort": LLM_REASONING_EFFORT,
                    "temperature": LLM_TEMPERATURE,
                    "tool_ids": [tool_ids[name] for name in attached],
                    "built_in_tools": {
                        "end_call": {
                            "name": "end_call",
                            "params": {"system_tool_type": "end_call"},
                        },
                        # Lets the agent stay silent once the line is switching.
                        "skip_turn": {
                            "name": "skip_turn",
                            "params": {"system_tool_type": "skip_turn"},
                        },
                    },
                },
            },
            "tts": {
                "model_id": TTS_MODEL,
                "voice_id": voice_id,
                "agent_output_audio_format": AUDIO_FORMAT,
            },
            "asr": {"user_input_audio_format": AUDIO_FORMAT},
            "turn": {"turn_timeout": TURN_TIMEOUT_SECONDS, "turn_eagerness": TURN_EAGERNESS},
            "conversation": {"max_duration_seconds": MAX_DURATION_SECONDS},
        },
        "platform_settings": {"auth": {"enable_auth": True}},
    }


# --- HTTP -------------------------------------------------------------------

_SCRUB: list[str] = []


def scrub(text: str) -> str:
    for value in _SCRUB:
        if value:
            text = text.replace(value, "***")
    return text


class ApiError(Exception):
    pass


def http(method: str, url: str, headers: dict, body=None):
    data = None
    headers = dict(headers)
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            text = response.read().decode()
    except urllib.error.HTTPError as error:
        detail = scrub(error.read().decode(errors="replace"))[:2000]
        raise ApiError(f"{method} {url.split('?')[0]} -> {error.code}: {detail}") from None
    except urllib.error.URLError as error:
        raise ApiError(f"{method} {url.split('?')[0]} -> {error.reason}") from None
    return json.loads(text) if text else None


def read_env_file(path: Path) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("\"'")
    return values


def read_secrets(env_file: Path) -> tuple[str, str]:
    """Return (api_key, tool_secret): from the environment or the env file, else from OpenBao."""
    env = read_env_file(env_file)
    env.update({k: v for k, v in os.environ.items()
                if k.startswith("BAO_") or k in ("ELEVENLABS_API_KEY", "SWITCHBOARD_TOOL_SECRET")})
    if env.get("ELEVENLABS_API_KEY") and env.get("SWITCHBOARD_TOOL_SECRET"):
        _SCRUB.extend([env["ELEVENLABS_API_KEY"], env["SWITCHBOARD_TOOL_SECRET"]])
        return env["ELEVENLABS_API_KEY"], env["SWITCHBOARD_TOOL_SECRET"]
    return read_bao_secrets(env)


def read_bao_secrets(env: dict[str, str]) -> tuple[str, str]:
    """Return (api_key, tool_secret) from OpenBao, logging in with the AppRole."""
    missing = [k for k in ("BAO_ADDR", "BAO_ROLE_ID", "BAO_SECRET_ID") if not env.get(k)]
    if missing:
        raise SystemExit("set ELEVENLABS_API_KEY and SWITCHBOARD_TOOL_SECRET, or for OpenBao: missing "
                         + ", ".join(missing))
    _SCRUB.append(env["BAO_SECRET_ID"])
    addr = env["BAO_ADDR"].rstrip("/")
    login = http(
        "POST",
        addr + "/v1/auth/approle/login",
        {},
        {"role_id": env["BAO_ROLE_ID"], "secret_id": env["BAO_SECRET_ID"]},
    )
    token = login["auth"]["client_token"]
    _SCRUB.append(token)
    data = http("GET", f"{addr}/v1/{BAO_SECRET.strip('/')}", {"X-Vault-Token": token})["data"]["data"]
    for key in ("api_key", "tool_secret"):
        if not data.get(key):
            raise SystemExit(f"OpenBao secret {BAO_SECRET} has no '{key}'")
        _SCRUB.append(data[key])
    return data["api_key"], data["tool_secret"]


class ElevenLabs:
    def __init__(self, api_key: str):
        self._headers = {"xi-api-key": api_key}

    def call(self, method: str, path: str, body=None):
        return http(method, API_BASE + path, self._headers, body)

    def pages(self, path: str, key: str) -> list:
        items, cursor = [], None
        while True:
            query = {"page_size": 100}
            if cursor:
                query["cursor"] = cursor
            sep = "&" if "?" in path else "?"
            page = self.call("GET", path + sep + urllib.parse.urlencode(query))
            items.extend(page.get(key, []))
            cursor = page.get("next_cursor")
            if not (page.get("has_more") and cursor):
                return items


def unique_by_name(items: list, name_of, what: str) -> dict:
    found = {}
    for item in items:
        name = name_of(item)
        if name in found:
            raise SystemExit(f"two {what}s are named '{name}'; remove one by hand, then run again")
        found[name] = item
    return found


# --- sync -------------------------------------------------------------------


def procedures_path(agent_id: str, branch_id: str) -> str:
    return f"/v1/convai/agents/{agent_id}/branches/{branch_id}/procedures"


def sync_procedures(api: ElevenLabs, agent_id: str, branch_id: str, wanted: list[dict],
                    dry_run: bool, label: str) -> dict[str, str]:
    """Create or update the procedure drafts of one agent; return name -> id.

    Drafts reach callers only when the agent is published, which the PATCH of
    the agent that follows does. That PATCH also validates them.
    """
    note = "would " if dry_run else ""
    base = procedures_path(agent_id, branch_id)
    existing = unique_by_name(api.call("GET", base)["procedures"], lambda p: p["name"], "procedure")
    ids = {}
    for want in wanted:
        name, body = want["name"], procedure_body(want)
        if name not in existing:
            print(f"proc    {label} / {name}: {note}create")
            ids[name] = f"<new {name} id>"
            if not dry_run:
                ids[name] = api.call("POST", base, body)["procedure_id"]
            continue
        ids[name] = existing[name]["procedure_id"]
        if existing[name]["type"] != PROCEDURE_TYPE:
            raise SystemExit(
                f"{label}: procedure '{name}' exists with type '{existing[name]['type']}', which "
                "cannot be changed; remove it by hand, then run again"
            )
        # The draft read falls back to the published version when there is no draft.
        if same_procedure(api.call("GET", f"{base}/{ids[name]}/draft"), body):
            print(f"proc    {label} / {name}: unchanged ({ids[name]})")
            continue
        print(f"proc    {label} / {name}: {note}update ({ids[name]})")
        if not dry_run:
            # A draft update replaces the whole procedure, so the body is complete.
            api.call("PATCH", f"{base}/{ids[name]}/draft", body)
    for name in sorted(set(existing) - set(ids)):
        print(f"proc    {label} / {name}: not managed by this script, left alone")
    return ids



def sync(api: ElevenLabs, tool_secret: str, personas: dict, voices: dict, dry_run: bool,
         only: set[str] | None = None) -> dict:
    """Sync everything. With `only`, write just those agents; look the rest up."""
    note = "would " if dry_run else ""

    # Voices: every persona has one, all distinct, all present in the workspace.
    missing = sorted(set(personas) - set(voices))
    if missing:
        raise SystemExit(f"the voices file has no voice for: {', '.join(missing)}")
    ids = [voices[name]["voice_id"] for name in personas]
    if len(set(ids)) != len(ids):
        raise SystemExit("the voices file gives the same voice to two personas")
    available = {v["voice_id"]: v["name"] for v in api.call("GET", "/v1/voices")["voices"]}
    for name in personas:
        if voices[name]["voice_id"] not in available:
            raise SystemExit(f"voice for '{name}' ({voices[name]['voice_name']}) is not in this workspace")

    # LLM: must be offered and not deprecated.
    llms = {m["llm"]: m for m in api.call("GET", "/v1/convai/llm/list")["llms"]}
    if LLM not in llms:
        raise SystemExit(f"LLM '{LLM}' is not offered by this workspace")
    if (llms[LLM].get("deprecation_info") or {}).get("is_deprecated"):
        print(f"WARNING: LLM '{LLM}' is now marked deprecated; pick a new one (--llm)")

    # 1. workspace secret
    secrets = unique_by_name(
        api.call("GET", "/v1/convai/secrets")["secrets"], lambda s: s["name"], "workspace secret"
    )
    if SECRET_NAME in secrets:
        secret_id = secrets[SECRET_NAME]["secret_id"]
        print(f"secret  {SECRET_NAME}: {note}update value ({secret_id})")
        if not dry_run:
            api.call(
                "PATCH",
                f"/v1/convai/secrets/{secret_id}",
                {"type": "update", "name": SECRET_NAME, "value": tool_secret},
            )
    else:
        print(f"secret  {SECRET_NAME}: {note}create")
        secret_id = "<new secret id>"
        if not dry_run:
            created = api.call(
                "POST",
                "/v1/convai/secrets",
                {"type": "new", "name": SECRET_NAME, "value": tool_secret},
            )
            secret_id = created["secret_id"]

    # 2. webhook tools
    existing_tools = unique_by_name(
        [t for t in api.pages("/v1/convai/tools", "tools")],
        lambda t: t["tool_config"]["name"],
        "tool",
    )
    tool_ids = {}
    for name, config in tool_configs(secret_id).items():
        if name in existing_tools:
            tool_ids[name] = existing_tools[name]["id"]
            print(f"tool    {name}: {note}update ({tool_ids[name]})")
            if not dry_run:
                api.call("PATCH", f"/v1/convai/tools/{tool_ids[name]}", {"tool_config": config})
        else:
            print(f"tool    {name}: {note}create -> POST {config['api_schema']['url']}")
            tool_ids[name] = f"<new {name} id>"
            if not dry_run:
                tool_ids[name] = api.call("POST", "/v1/convai/tools", {"tool_config": config})["id"]

    # 3. agents
    existing_agents = unique_by_name(
        [
            a
            # Listed in full and filtered here: the API's `search` parameter did
            # not match these hyphenated names when it was tried.
            for a in api.pages("/v1/convai/agents", "agents")
            if a["name"].startswith(AGENT_PREFIX)
        ],
        lambda a: a["name"],
        "agent",
    )
    agent_ids, branch_ids, procedure_ids = {}, {}, {}
    for name, persona in personas.items():
        body = agent_body(persona, personas, voices[name]["voice_id"], tool_ids)
        label = body["name"]
        detail = f"voice {voices[name]['voice_name']}, prompt {len(body['conversation_config']['agent']['prompt']['prompt'])} chars"
        wanted = procedures_for(persona, tool_ids)
        if only is not None and name not in only:
            if label in existing_agents:
                agent_ids[name] = existing_agents[label]["agent_id"]
            print(f"agent   {label}: skipped (--only)")
            continue
        if label in existing_agents:
            agent_ids[name] = existing_agents[label]["agent_id"]
            print(f"agent   {label}: {note}update ({agent_ids[name]}; {detail})")
        else:
            print(f"agent   {label}: {note}create ({detail})")
            agent_ids[name] = f"<new {label} id>"
            if dry_run:
                for want in wanted:
                    print(f"proc    {label} / {want['name']}: would create")
                continue
            agent_ids[name] = api.call("POST", "/v1/convai/agents/create", body)["agent_id"]
        # Procedures belong to a branch of the agent; callers get the main one.
        branch_ids[name] = api.call("GET", f"/v1/convai/agents/{agent_ids[name]}")["main_branch_id"]
        procedure_ids[name] = sync_procedures(
            api, agent_ids[name], branch_ids[name], wanted, dry_run, label
        )
        if not dry_run:
            # One publish: the prompt and the procedure drafts go live together, or,
            # when a procedure fails validation, not at all.
            query = urllib.parse.urlencode({"branch_id": branch_ids[name]})
            api.call("PATCH", f"/v1/convai/agents/{agent_ids[name]}?{query}", body)

    return {
        "secret_id": secret_id,
        "tool_ids": tool_ids,
        "agent_ids": agent_ids,
        "branch_ids": branch_ids,
        "procedure_ids": procedure_ids,
    }


def verify(api: ElevenLabs, personas: dict, voices: dict, state: dict) -> list[str]:
    """Read back the tools and agents; return a list of mismatches."""
    problems = []

    def expect(where, got, want):
        if got != want:
            problems.append(f"{where}: expected {want!r}, API has {got!r}")

    for name, want in tool_configs(state["secret_id"]).items():
        got = api.call("GET", f"/v1/convai/tools/{state['tool_ids'][name]}")["tool_config"]
        schema = got.get("api_schema") or {}
        for key in ("type", "name", "description", "response_timeout_secs", "pre_tool_speech",
                    "interruption_mode", "execution_mode"):
            expect(f"tool {name}.{key}", got.get(key), want[key])
        expect(
            f"tool {name}.assignments",
            [(a.get("dynamic_variable"), a.get("value_path")) for a in got.get("assignments") or []],
            [(a["dynamic_variable"], a["value_path"]) for a in want["assignments"]],
        )
        for key in ("tool_call_sound", "tool_call_sound_behavior"):
            if key in want:
                expect(f"tool {name}.{key}", got.get(key), want[key])
        for key in ("url", "method", "content_type", "request_headers"):
            expect(f"tool {name}.api_schema.{key}", schema.get(key), want["api_schema"][key])
        body = schema.get("request_body_schema") or {}
        expect(f"tool {name}.body.required", body.get("required"),
               want["api_schema"]["request_body_schema"]["required"])
        for prop, spec in want["api_schema"]["request_body_schema"]["properties"].items():
            got_prop = (body.get("properties") or {}).get(prop) or {}
            for key, value in spec.items():
                expect(f"tool {name}.body.{prop}.{key}", got_prop.get(key), value)

    for name, persona in personas.items():
        if name not in state["branch_ids"]:
            continue  # not written in this run (--only)
        want = agent_body(persona, personas, voices[name]["voice_id"], state["tool_ids"])
        got = api.call("GET", f"/v1/convai/agents/{state['agent_ids'][name]}")
        where = f"agent {want['name']}"
        # Published procedures, as callers get them (a draft would not show here).
        base = procedures_path(state["agent_ids"][name], state["branch_ids"][name])
        for wanted in procedures_for(persona, state["tool_ids"]):
            body = procedure_body(wanted)
            try:
                published = api.call("GET", f"{base}/{state['procedure_ids'][name][wanted['name']]}")
            except ApiError as error:
                problems.append(f"{where}: procedure '{wanted['name']}' is not published ({error})")
                continue
            if not same_procedure(published, body):
                problems.append(f"{where}: procedure '{wanted['name']}' differs from what was sent")
        config = got.get("conversation_config") or {}
        agent, w_agent = config.get("agent") or {}, want["conversation_config"]["agent"]
        prompt, w_prompt = agent.get("prompt") or {}, w_agent["prompt"]
        expect(f"{where}.name", got.get("name"), want["name"])
        expect(f"{where}.first_message", agent.get("first_message"), w_agent["first_message"])
        expect(f"{where}.language", agent.get("language"), LANGUAGE)
        expect(f"{where}.prompt", prompt.get("prompt"), w_prompt["prompt"])
        expect(f"{where}.llm", prompt.get("llm"), LLM)
        expect(f"{where}.reasoning_effort", prompt.get("reasoning_effort"), LLM_REASONING_EFFORT)
        expect(f"{where}.tool_ids", sorted(prompt.get("tool_ids") or []), sorted(w_prompt["tool_ids"]))
        end_call = (prompt.get("built_in_tools") or {}).get("end_call") or {}
        expect(f"{where}.end_call", (end_call.get("params") or {}).get("system_tool_type"), "end_call")
        skip_turn = (prompt.get("built_in_tools") or {}).get("skip_turn") or {}
        expect(f"{where}.skip_turn", (skip_turn.get("params") or {}).get("system_tool_type"), "skip_turn")
        placeholders = (agent.get("dynamic_variables") or {}).get("dynamic_variable_placeholders") or {}
        expect(f"{where}.dynamic variables", sorted(placeholders),
               sorted(w_agent["dynamic_variables"]["dynamic_variable_placeholders"]))
        tts, asr = config.get("tts") or {}, config.get("asr") or {}
        expect(f"{where}.voice_id", tts.get("voice_id"), voices[name]["voice_id"])
        expect(f"{where}.tts model", tts.get("model_id"), TTS_MODEL)
        expect(f"{where}.agent_output_audio_format", tts.get("agent_output_audio_format"), AUDIO_FORMAT)
        expect(f"{where}.user_input_audio_format", asr.get("user_input_audio_format"), AUDIO_FORMAT)
        turn = config.get("turn") or {}
        expect(f"{where}.turn_timeout", turn.get("turn_timeout"), TURN_TIMEOUT_SECONDS)
        expect(f"{where}.turn_eagerness", turn.get("turn_eagerness"), TURN_EAGERNESS)
        expect(f"{where}.max_duration_seconds",
               (config.get("conversation") or {}).get("max_duration_seconds"), MAX_DURATION_SECONDS)
        expect(f"{where}.enable_auth",
               ((got.get("platform_settings") or {}).get("auth") or {}).get("enable_auth"), True)
    return problems


def main(argv: list[str] | None = None) -> int:
    global WITH_MEET, SWITCHBOARD_URL, OPERATOR, LLM, BAO_SECRET
    parser = argparse.ArgumentParser(prog="switchboard-elevenlabs-sync", description=__doc__.split("\n\n")[0])
    parser.add_argument("--public-url", default=os.environ.get("SWITCHBOARD_PUBLIC_URL"),
                        help="public base URL of the switchboard the tools call (default $SWITCHBOARD_PUBLIC_URL)")
    parser.add_argument("--operator", default=OPERATOR, metavar="NAME",
                        help="name of the persona that is the operator (default %(default)s)")
    parser.add_argument("--llm", default=LLM, help="ElevenLabs LLM id for every agent (default %(default)s)")
    parser.add_argument("--bao-secret", default=BAO_SECRET, metavar="PATH",
                        help="KV v2 API path of the ElevenLabs secret in OpenBao (default %(default)s)")
    parser.add_argument("--dry-run", action="store_true",
                        help="look up what exists and print the plan; write nothing")
    parser.add_argument("--only", metavar="NAME[,NAME]",
                        help="write only these personas' agents (tools and secret are still synced)")
    parser.add_argument("--personas", type=Path, default=Path("personas"),
                        help="directory of persona files (default %(default)s)")
    parser.add_argument("--voices", type=Path, default=Path("config") / "voices.json",
                        help="JSON map of persona name to voice_id and voice_name (default %(default)s)")
    parser.add_argument("--out", type=Path, default=Path("config") / "elevenlabs.json",
                        help="where the agent map is written (default %(default)s)")
    parser.add_argument("--env-file", type=Path, default=Path(DEFAULT_ENV_FILE),
                        help="optional file with the secrets' variables (default %(default)s)")
    parser.add_argument("--with-meet", action="store_true",
                        help="also sync the join_meeting and leave_meeting tools and their prompt section")
    args = parser.parse_args(argv)
    WITH_MEET = args.with_meet
    if not args.public_url or not args.public_url.startswith("https://"):
        raise SystemExit("--public-url (or SWITCHBOARD_PUBLIC_URL) must be the switchboard's https:// base URL")
    SWITCHBOARD_URL = args.public_url.rstrip("/")
    OPERATOR, LLM, BAO_SECRET = args.operator, args.llm, args.bao_secret

    personas = load_personas(args.personas)
    voices = json.loads(args.voices.read_text())
    only = None
    if args.only:
        only = {name.strip() for name in args.only.split(",") if name.strip()}
        unknown = sorted(only - set(personas))
        if unknown:
            raise SystemExit(f"--only names no persona: {', '.join(unknown)}")
    try:
        api_key, tool_secret = read_secrets(args.env_file)
        api = ElevenLabs(api_key)
        state = sync(api, tool_secret, personas, voices, args.dry_run, only)
        if args.dry_run:
            print(f"dry run: nothing written; would write {args.out}")
            return 0
        problems = verify(api, personas, voices, state)
    except ApiError as error:
        print(f"ERROR: {scrub(str(error))}", file=sys.stderr)
        return 1

    if len(state["agent_ids"]) == len(personas):
        result = {
            "operator": state["agent_ids"][OPERATOR],
            "agents": {name: agent_id for name, agent_id in state["agent_ids"].items() if name != OPERATOR},
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2) + "\n")
        print(f"wrote   {args.out}")
    else:
        print(f"not writing {args.out}: some agents do not exist yet (run without --only)")
    if problems:
        print(f"read-back found {len(problems)} mismatch(es):", file=sys.stderr)
        for problem in problems:
            print("  " + scrub(problem), file=sys.stderr)
        return 2
    procedures = sum(len(ids) for ids in state["procedure_ids"].values())
    print(f"read-back ok: {len(state['tool_ids'])} tools, {len(state['branch_ids'])} agents, "
          f"{procedures} procedures match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
