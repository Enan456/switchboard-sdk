"""A minimal switchboard: Twilio in front, ElevenLabs voice agents, one OpenAI-compatible backend.

Every value below is fake. Copy ``.env.example`` to ``.env``, fill it in, then:

    uv run --extra server --env-file .env uvicorn --factory examples.app:build --port 8080

Twilio's voice webhook for your number must point at ``$SWITCHBOARD_PUBLIC_URL/twilio/voice`` (POST)
and its status callback at ``$SWITCHBOARD_PUBLIC_URL/twilio/status``.

``SWITCHBOARD_MODE=turns`` (the default here) needs only Twilio and the backend. ``eleven`` also
needs the agent map that ``switchboard-elevenlabs-sync`` writes (docs/elevenlabs-sync.md).
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI

from switchboard_sdk import (
    AgentEndpoint, Directory, ElevenConfig, ElevenLabsCredentials, MemorySecretStore, QuietHours, ResultOptions,
    TwilioCredentials, create_app,
)

HERE = Path(__file__).resolve().parent


def build(env: Mapping[str, str] | None = None) -> FastAPI:
    env = os.environ if env is None else env
    directory = Directory.load(env.get("SWITCHBOARD_DIRECTORY") or HERE / "config" / "directory.example.json")

    # One backend serves every agent here. Give each agent its own URL and token in a real deployment.
    backend = AgentEndpoint(url=env.get("AGENT_BACKEND_URL", "http://127.0.0.1:9000"),
                            gateway_token=env.get("AGENT_BACKEND_TOKEN", "fake-backend-token"))
    secrets = MemorySecretStore(
        twilio=TwilioCredentials(account_sid=env.get("TWILIO_ACCOUNT_SID", "ACfake"),
                                 from_number=env.get("TWILIO_FROM_NUMBER", "+15550100000"),
                                 auth_token=env.get("TWILIO_AUTH_TOKEN", "fake-twilio-auth-token")),
        eleven=ElevenLabsCredentials(api_key=env.get("ELEVENLABS_API_KEY", "fake-elevenlabs-key"),
                                     tool_secret=env.get("SWITCHBOARD_TOOL_SECRET", "fake-tool-secret")),
        agents={agent.name: backend for agent in directory.agents},
        # base32 TOTP secrets by username, for callers who may reach tier admin with a code
        totp={},
    )

    mode = env.get("SWITCHBOARD_MODE", "turns")
    eleven_config = None
    if mode == "eleven":
        eleven_config = ElevenConfig.load(env.get("SWITCHBOARD_ELEVEN_CONFIG") or HERE / "config" / "elevenlabs.example.json")

    return create_app(
        public_url=env.get("SWITCHBOARD_PUBLIC_URL", "https://switchboard.example.com"),
        directory=directory,
        auth_token=secrets.twilio.auth_token,
        secrets=secrets,
        mode=mode,
        eleven_config=eleven_config,
        results=ResultOptions(quiet=QuietHours.parse(env.get("SWITCHBOARD_QUIET_HOURS", "22:00-07:00"),
                                                     env.get("SWITCHBOARD_TZ", "UTC"))),
        agent_model=env.get("SWITCHBOARD_AGENT_MODEL", "default"),
    )
