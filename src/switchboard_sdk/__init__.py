"""switchboard-sdk: a telephone switchboard for AI agents.

One Twilio number, tiered caller verification (PIN, TOTP, call-back), an operator and an
extension per agent, hand-off of verified calls to ElevenLabs voice agents, background jobs on
any OpenAI-compatible chat-completions backend, and (experimental) agents attending Google Meet.

    from switchboard_sdk import Directory, EnvSecretStore, create_app

Submodules: ``auth``, ``telephony``, ``voice``, ``agents``, ``meetings``, ``secrets``,
``directory``, ``protocols``.
"""
# Import order matters: telephony.frontdoor and voice.eleven refer to each other.
from switchboard_sdk.auth import Lockout, Tier, TotpVerifier, hash_pin, verify_pin
from switchboard_sdk.directory import Agent, Directory, DirectoryError, Person
from switchboard_sdk.secrets import (
    AgentEndpoint, ElevenLabsCredentials, EnvSecretStore, LazyOpenBao, MemorySecretStore, OpenBaoStore, SecretError,
    SecretStore, TwilioCredentials,
)
from switchboard_sdk.agents import AgentBridge, BridgeDenied, BridgeError, ChatCompletions, Job
from switchboard_sdk.telephony import CallPlacer, CallRegistry, CallState, TwilioCallPlacer, valid_signature
from switchboard_sdk.telephony.frontdoor import create_front_door
from switchboard_sdk.voice import ElevenConfig, ElevenOptions, QuietHours, ResultOptions, ToolGate
from switchboard_sdk.app import InviteOptions, MeetOptions, create_app, create_app_from_env

__version__ = "0.1.0"

__all__ = [
    "Agent", "AgentBridge", "AgentEndpoint", "BridgeDenied", "BridgeError", "CallPlacer", "CallRegistry",
    "CallState", "ChatCompletions", "Directory", "DirectoryError", "ElevenConfig", "ElevenLabsCredentials",
    "ElevenOptions", "EnvSecretStore", "InviteOptions", "Job", "LazyOpenBao", "Lockout", "MeetOptions",
    "MemorySecretStore", "OpenBaoStore", "Person", "QuietHours", "ResultOptions", "SecretError", "SecretStore",
    "Tier", "ToolGate", "TotpVerifier", "TwilioCallPlacer", "TwilioCredentials", "__version__", "create_app",
    "create_app_from_env", "create_front_door", "hash_pin", "valid_signature", "verify_pin",
]
