"""The sync script and the switchboard must agree on the dynamic variables of a hand-off.

ElevenLabs refuses a conversation that leaves a variable of the prompt unset, so every agent
needs a placeholder for each variable a hand-off sends, and every hand-off sends them all.
"""
import json
import re
from pathlib import Path

from test_eleven import SAM, SAM_PIN, Door

REPO = Path(__file__).resolve().parents[1]


def _sync():
    from switchboard_sdk.voice import sync

    return sync


def _bodies(sync):
    personas = sync.load_personas(REPO / "examples" / "personas")
    tool_ids = {name: f"tool_{name}" for name in ("connect_agent", "start_task", "check_task", "request_callback")}
    return [sync.agent_body(persona, personas, "voice_fake", tool_ids) for persona in personas.values()]


async def test_every_agent_has_a_placeholder_for_each_variable_a_hand_off_sends():
    door = Door()
    await door.call_in(SAM, SAM_PIN)
    request = json.loads(door.outside.registers[-1].content)
    sent = set(request["conversation_initiation_client_data"]["dynamic_variables"])
    assert "pending_result" in sent

    bodies = _bodies(_sync())
    assert len(bodies) >= 2
    for body in bodies:
        agent = body["conversation_config"]["agent"]
        placeholders = agent["dynamic_variables"]["dynamic_variable_placeholders"]
        assert sent <= set(placeholders), body["name"]
        assert placeholders["pending_result"] == "no"
        used = set(re.findall(r"\{\{(\w+)\}\}", agent["prompt"]["prompt"]))
        assert used <= set(placeholders), body["name"]


def test_the_persona_prompt_says_what_to_do_with_a_pending_result():
    sync = _sync()
    rule = next(line for line in sync.PERSONA_RULES.splitlines() if "{{pending_result}}" in line)
    assert "yes" in rule and "check_task" in rule and "straight away" in rule
    assert "{{pending_result}}" not in sync.OPERATOR_RULES  # the operator never has one
