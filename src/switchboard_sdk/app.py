"""Composition: ``create_app(...)`` wires the parts into one FastAPI app; ``create_app_from_env``
does the same from environment variables (``uvicorn --factory switchboard_sdk.app:create_app_from_env``).

SWITCHBOARD_PUBLIC_URL  public base URL Twilio calls (signatures are checked against it)
SWITCHBOARD_DIRECTORY   path of the directory JSON (agents and people)
SWITCHBOARD_MODE        turns (Twilio speech, default), stream (media stream hand-off) or
                        eleven (ElevenLabs voice agents, with turns underneath as the fallback)
SWITCHBOARD_ELEVEN_CONFIG  eleven mode: path of the ElevenLabs agent map (default config/elevenlabs.json)
SWITCHBOARD_CALLBACK_PIN   "off": an admin calling from their number is rung straight back, no PIN
SWITCHBOARD_QUIET_HOURS    eleven mode: nobody is rung back with a result in this daily window
                           (default 22:00-07:00; "off" for none)
SWITCHBOARD_TZ             the timezone those hours are in (default UTC)
SWITCHBOARD_AGENT_MODEL    the ``model`` sent to every agent backend (default "default")

Secrets, one of two stores (SWITCHBOARD_SECRETS=openbao|env; default openbao when BAO_ADDR is set, else env):
BAO_ADDR, BAO_ROLE_ID, BAO_SECRET_ID   OpenBao/Vault AppRole with read on <mount>/<prefix>/*
SWITCHBOARD_SECRET_PREFIX, SWITCHBOARD_SECRET_MOUNT   default "switchboard" and "secret"
or the variables ``switchboard_sdk.secrets.EnvSecretStore`` reads (TWILIO_AUTH_TOKEN, ...).

Meetings (agents attending Google Meet) are on when SWITCHBOARD_MEET_BOT_URL is set:
SWITCHBOARD_MEET_BOT_URL      base URL of the bot layer (self-hosted Attendee), e.g. http://127.0.0.1:8000
SWITCHBOARD_MEET_BOT_KEY, SWITCHBOARD_MEET_WEBHOOK_SECRET
                              its API key and webhook signing secret; when either is unset both are
                              read from the secret store (``meet``: api_key, webhook_secret)
SWITCHBOARD_MEET_WEBHOOK_URL  optional: have each bot deliver its events here instead of to the bot
                              layer's project-level subscription (<this service>/meet/webhook)
SWITCHBOARD_MEET_DATA         where transcripts and notes are kept (default ~/switchboard-data/meetings)
SWITCHBOARD_PERSONAS          directory of personas/<agent>.md (default personas)
SWITCHBOARD_FAST_LLM_URL, SWITCHBOARD_FAST_LLM_MODEL
                              OpenAI-compatible base URL (ending /v1) and model for chat replies
SWITCHBOARD_FAST_LLM_KEY      optional bearer key for it (else fast_llm_key in the ``meet`` secret, if any)

Inviting an agent by calendar invitation is on when meetings are on, SWITCHBOARD_MEET_MAIL_HOST is set
and SWITCHBOARD_MEET_INVITE_ALLOW is not empty (docs/meetings.md):
SWITCHBOARD_MEET_INVITE_ALLOW      who may summon an agent: comma-separated exact addresses and exact domains
SWITCHBOARD_MEET_MAIL_HOST, _PORT  IMAP server of the invitations mailbox (port default 993, TLS always)
SWITCHBOARD_MEET_MAIL_TLS_NAME     name its certificate is checked against (default: the host)
SWITCHBOARD_MEET_MAIL_ADDRESS      the mailbox's address, e.g. meetings@example.org (for plus-addressing)
SWITCHBOARD_MEET_MAIL_AUTHSERV_ID  the authserv-id OUR mail server writes in Authentication-Results
SWITCHBOARD_MEET_DEFAULT_AGENT     the agent that joins when the invitation names none
SWITCHBOARD_MEET_MAIL_FOLDER, _PROCESSED, _POLL_SECONDS   default INBOX, Processed, 30
SWITCHBOARD_MEET_DEFAULT_TZ        zone for invitation times that carry none (default UTC)
SWITCHBOARD_MEET_TRUST_HEADER      optional: name of a marker header the mail server adds to inbound mail;
                                   its value is SWITCHBOARD_MEET_TRUST_VALUE or mail_trust_value in the store
SWITCHBOARD_MEET_MAIL_USER, SWITCHBOARD_MEET_MAIL_PASSWORD
                                   the login; when either is unset both are read from the secret
                                   store (``meet``: mail_user, mail_password)
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
from fastapi import FastAPI

from switchboard_sdk.agents.bridge import DEFAULT_MODEL, AgentBridge
from switchboard_sdk.directory import Directory
from switchboard_sdk.voice.eleven import ElevenConfig, ElevenOptions, ToolGate
from switchboard_sdk.agents.fastllm import ChatCompletions, FastLLM
from switchboard_sdk.telephony.calls import CallPlacer, CallRegistry, TwilioCallPlacer
from switchboard_sdk.telephony.frontdoor import create_front_door
from switchboard_sdk.telephony.turns import Bridge
from switchboard_sdk.meetings.inviteallow import InviteAllow, address_key
from switchboard_sdk.meetings.inviteauth import TrustHeader
from switchboard_sdk.auth.lockout import Lockout
from switchboard_sdk.meetings.mailbox import MailboxPoller, imap_connector
from switchboard_sdk.meetings.manager import MeetingManager, persona_files
from switchboard_sdk.meetings.http import add_meet_routes
from switchboard_sdk.meetings.bot import AttendeeClient, BotClient
from switchboard_sdk.meetings.intake import InviteGate, InviteIntake
from switchboard_sdk.meetings.schedule import FILE_NAME, MeetScheduler
from switchboard_sdk.voice.results import DEFAULT_QUIET_HOURS, DEFAULT_TZ, QuietHours, ResultOptions
from switchboard_sdk.secrets import (
    DEFAULT_MOUNT, DEFAULT_PREFIX, EnvSecretStore, LazyOpenBao, MailboxCredentials, MeetCredentials, SecretStore,
)
from switchboard_sdk.auth.tiers import Tier
from switchboard_sdk.auth.totp import TotpVerifier

log = logging.getLogger("switchboard")


@dataclass
class MeetOptions:
    """What the meeting worker needs beyond what the phone side already has."""

    bot: BotClient
    llm: FastLLM
    webhook_secret: Callable[[], Awaitable[str]]
    data_dir: Path
    personas_dir: Path


class MeetKeys:
    """The bot layer's key and webhook secret: from the environment, else OpenBao (kept five minutes)."""

    def __init__(self, env: Mapping[str, str], secrets: object, ttl: float = 300.0):
        self._bot_key = env.get("SWITCHBOARD_MEET_BOT_KEY") or None
        self._webhook = env.get("SWITCHBOARD_MEET_WEBHOOK_SECRET") or None
        self._llm_key = env.get("SWITCHBOARD_FAST_LLM_KEY") or None
        self._from_env = self._bot_key is not None and self._webhook is not None
        self._secrets = secrets
        self._ttl = ttl
        self._stored: MeetCredentials | None = None
        self._read_at = 0.0

    async def _store(self) -> MeetCredentials:
        now = time.monotonic()
        if self._stored is None or now - self._read_at > self._ttl:
            try:
                self._stored, self._read_at = await self._secrets.meet(), now
            except Exception as exc:
                if self._stored is None:
                    raise
                log.warning("meet credentials could not be re-read (%s); using the last ones", type(exc).__name__)
        return self._stored

    async def bot_key(self) -> str:
        return self._bot_key if self._from_env else (await self._store()).api_key

    async def webhook_secret(self) -> str:
        return self._webhook if self._from_env else (await self._store()).webhook_secret

    async def llm_key(self) -> str | None:
        if self._llm_key is not None or self._from_env:
            return self._llm_key
        try:
            return (await self._store()).fast_llm_key
        except Exception:
            return None

    def __repr__(self) -> str:
        return "MeetKeys(...)"


def meet_options(env: Mapping[str, str], secrets: object) -> MeetOptions | None:
    """The meeting worker's configuration, or None when SWITCHBOARD_MEET_BOT_URL is not set."""
    bot_url = env.get("SWITCHBOARD_MEET_BOT_URL")
    if not bot_url:
        return None
    llm_url, llm_model = env.get("SWITCHBOARD_FAST_LLM_URL"), env.get("SWITCHBOARD_FAST_LLM_MODEL")
    if not llm_url or not llm_model:
        raise RuntimeError("meetings need SWITCHBOARD_FAST_LLM_URL and SWITCHBOARD_FAST_LLM_MODEL")
    keys = MeetKeys(env, secrets)
    return MeetOptions(
        bot=AttendeeClient(bot_url, keys.bot_key, httpx.AsyncClient(timeout=15.0),
                           webhook_url=env.get("SWITCHBOARD_MEET_WEBHOOK_URL") or None),
        llm=ChatCompletions(llm_url, llm_model, keys.llm_key, httpx.AsyncClient()),
        webhook_secret=keys.webhook_secret,
        data_dir=Path(env.get("SWITCHBOARD_MEET_DATA") or "~/switchboard-data/meetings").expanduser(),
        personas_dir=Path(env.get("SWITCHBOARD_PERSONAS") or "personas"),
    )


@dataclass
class InviteOptions:
    """What inviting an agent by calendar invitation needs: the mailbox, and who may do it."""

    connect: Callable[[], object]
    keys: "MailKeys"
    allow: InviteAllow
    authserv_id: str
    mailbox: str
    default_agent: str
    folder: str = "INBOX"
    processed: str = "Processed"
    interval: float = 30.0
    default_tz: str = "UTC"


class MailKeys:
    """The mailbox login and the trust header: from the environment, else OpenBao (kept five minutes)."""

    def __init__(self, env: Mapping[str, str], secrets: object, ttl: float = 300.0):
        user, password = env.get("SWITCHBOARD_MEET_MAIL_USER"), env.get("SWITCHBOARD_MEET_MAIL_PASSWORD")
        self._login = (user, password) if user and password else None
        self._trust_name = (env.get("SWITCHBOARD_MEET_TRUST_HEADER") or "").strip() or None
        self._trust_value = env.get("SWITCHBOARD_MEET_TRUST_VALUE") or None
        self._secrets = secrets
        self._ttl = ttl
        self._stored: MailboxCredentials | None = None
        self._read_at = 0.0

    @property
    def uses_trust_header(self) -> bool:
        return self._trust_name is not None

    async def _store(self) -> MailboxCredentials:
        now = time.monotonic()
        if self._stored is None or now - self._read_at > self._ttl:
            try:
                self._stored, self._read_at = await self._secrets.meet_mailbox(), now
            except Exception as exc:
                if self._stored is None:
                    raise
                log.warning("mailbox credentials could not be re-read (%s); using the last ones", type(exc).__name__)
        return self._stored

    async def login(self) -> tuple[str, str]:
        if self._login is not None:
            return self._login
        stored = await self._store()
        return stored.user, stored.password

    async def trust(self) -> TrustHeader:
        """The marker header to demand. A value that cannot be found is an error, never "no check"."""
        value = self._trust_value or (await self._store()).trust_value
        if not value:
            raise RuntimeError("the trust header is configured but its value is not set")
        return TrustHeader(self._trust_name or "", value)

    def __repr__(self) -> str:
        return "MailKeys(...)"


_HEADER_NAME = re.compile(r"[A-Za-z0-9-]{1,64}")
_PERSONA_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def invite_options(env: Mapping[str, str], secrets: object) -> InviteOptions | None:
    """The invitation intake's configuration, or None when it is off (no mail host, or an empty allowlist)."""
    host = env.get("SWITCHBOARD_MEET_MAIL_HOST")
    if not host:
        return None
    allow = InviteAllow.parse(env.get("SWITCHBOARD_MEET_INVITE_ALLOW"))  # a malformed entry stops the service
    if not allow:
        log.warning("invitations: SWITCHBOARD_MEET_INVITE_ALLOW is empty, so the mailbox is not read")
        return None
    needed = ("SWITCHBOARD_MEET_MAIL_ADDRESS", "SWITCHBOARD_MEET_MAIL_AUTHSERV_ID", "SWITCHBOARD_MEET_DEFAULT_AGENT")
    missing = [name for name in needed if not (env.get(name) or "").strip()]
    if missing:
        raise RuntimeError("invitations need " + ", ".join(missing))
    mailbox = address_key(env["SWITCHBOARD_MEET_MAIL_ADDRESS"])
    if mailbox is None:
        raise RuntimeError("SWITCHBOARD_MEET_MAIL_ADDRESS is not an email address")
    trust_name = (env.get("SWITCHBOARD_MEET_TRUST_HEADER") or "").strip()
    if trust_name and not _HEADER_NAME.fullmatch(trust_name):
        raise RuntimeError("SWITCHBOARD_MEET_TRUST_HEADER is not a header name")
    try:
        port = int(env.get("SWITCHBOARD_MEET_MAIL_PORT") or 993)
        interval = max(5.0, float(env.get("SWITCHBOARD_MEET_MAIL_POLL_SECONDS") or 30))
    except ValueError:
        raise RuntimeError("SWITCHBOARD_MEET_MAIL_PORT and SWITCHBOARD_MEET_MAIL_POLL_SECONDS must be numbers") from None
    return InviteOptions(
        connect=imap_connector(host, port, env.get("SWITCHBOARD_MEET_MAIL_TLS_NAME") or host),
        keys=MailKeys(env, secrets), allow=allow,
        authserv_id=env["SWITCHBOARD_MEET_MAIL_AUTHSERV_ID"].strip(), mailbox=mailbox,
        default_agent=env["SWITCHBOARD_MEET_DEFAULT_AGENT"].strip(),
        folder=env.get("SWITCHBOARD_MEET_MAIL_FOLDER") or "INBOX",
        processed=env.get("SWITCHBOARD_MEET_MAIL_PROCESSED") or "Processed",
        interval=interval, default_tz=env.get("SWITCHBOARD_MEET_DEFAULT_TZ") or "UTC",
    )


def add_invites(app: FastAPI, *, manager: MeetingManager, directory: Directory, meet: MeetOptions,
                invites: InviteOptions) -> None:
    """Read the invitations mailbox and join what it plans, for as long as the app runs."""
    def has_persona(name: str) -> bool:
        return bool(_PERSONA_NAME.fullmatch(name)) and (meet.personas_dir / f"{name}.md").is_file()

    gate = InviteGate(directory, invites.allow, has_persona)
    if gate.agent(invites.default_agent) is None:
        raise RuntimeError("SWITCHBOARD_MEET_DEFAULT_AGENT is not a directory agent with a persona file")
    # join_by_invite checks the allowlist once more and records the meeting at tier KNOWN, always
    scheduler = MeetScheduler(path=meet.data_dir / FILE_NAME, join=manager.join_by_invite, recheck=gate.recheck)
    intake = InviteIntake(
        directory=directory, scheduler=scheduler, authserv_id=invites.authserv_id, mailbox=invites.mailbox,
        default_agent=invites.default_agent, gate=gate, default_tz=invites.default_tz,
        trust=invites.keys.trust if invites.keys.uses_trust_header else None,
    )
    poller = MailboxPoller(connect=invites.connect, credentials=invites.keys.login, handle=intake.handle,
                           folder=invites.folder, processed=invites.processed, interval=invites.interval)
    app.state.invites = (scheduler, intake, poller)
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(running: FastAPI):
        async with inner(running) as state:
            tasks = [asyncio.create_task(scheduler.run()), asyncio.create_task(poller.run())]
            try:
                yield state
            finally:
                scheduler.stop()
                poller.stop()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    app.router.lifespan_context = lifespan


def eleven_config_path(env: Mapping[str, str]) -> str:
    return env.get("SWITCHBOARD_ELEVEN_CONFIG", "config/elevenlabs.json")


def _callback_pin(env: Mapping[str, str]) -> bool:
    value = (env.get("SWITCHBOARD_CALLBACK_PIN") or "on").strip().lower()
    if value not in ("on", "off"):
        raise RuntimeError("SWITCHBOARD_CALLBACK_PIN must be on or off")
    return value == "on"


def result_options(env: Mapping[str, str]) -> ResultOptions:
    """When nobody is rung back with a result; a malformed setting stops the service at start-up."""
    quiet = QuietHours.parse(
        env.get("SWITCHBOARD_QUIET_HOURS", DEFAULT_QUIET_HOURS), env.get("SWITCHBOARD_TZ") or DEFAULT_TZ
    )
    return ResultOptions(quiet=quiet)


def create_app(
    *,
    public_url: str,
    directory: Directory,
    auth_token: str,
    secrets: SecretStore,
    mode: str = "turns",
    eleven_config: ElevenConfig | None = None,
    meet: MeetOptions | None = None,
    invites: InviteOptions | None = None,
    results: ResultOptions | None = None,
    callback_pin: bool = True,
    bridge: Bridge | None = None,
    place_call: CallPlacer | None = None,
    agent_model: str = DEFAULT_MODEL,
) -> FastAPI:
    """One FastAPI app: the front door, the turn-based flow, eleven mode and (optionally) meetings.

    ``auth_token`` is the Twilio auth token webhook signatures are checked with. ``bridge`` and
    ``place_call`` default to ``AgentBridge`` over ``secrets`` and to ``TwilioCallPlacer``.
    """
    base = public_url.rstrip("/")
    eleven = None
    if mode == "eleven" and eleven_config is not None:
        eleven = ElevenOptions(config=eleven_config, http=httpx.AsyncClient(timeout=10.0),
                               results=results or ResultOptions())
    if place_call is None:
        place_call = TwilioCallPlacer(secrets, base)

    registry = CallRegistry()
    # agents take seconds to minutes to answer: no read timeout shorter than the job timeout
    if bridge is None:
        bridge = AgentBridge(secrets, client=httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=620.0)),
                             model=agent_model)
    app = create_front_door(
        place_call=place_call,
        callback_pin=callback_pin,
        auth_token=auth_token,
        public_url=base,
        stream_url=base.replace("https://", "wss://", 1) + "/twilio/stream",
        directory=directory,
        secrets=secrets,
        verifier=TotpVerifier(),
        lockout=Lockout(),
        registry=registry,
        mode=mode,
        pin_tier=Tier.KNOWN,
        bridge=bridge,
        eleven=eleven,
    )
    if meet is not None:
        manager = MeetingManager(
            bot=meet.bot, bridge=bridge, directory=directory, personas=persona_files(meet.personas_dir),
            llm=meet.llm, data_dir=meet.data_dir, invite_allow=invites.allow if invites is not None else None,
        )
        # The voice agents' meeting tools authenticate exactly like their other tools.
        add_meet_routes(app, manager=manager, directory=directory, gate=ToolGate(secrets, registry),
                        webhook_secret=meet.webhook_secret)
        app.state.meetings = manager
        if invites is not None:
            add_invites(app, manager=manager, directory=directory, meet=meet, invites=invites)
    elif invites is not None:
        raise RuntimeError("invitations need meetings: set SWITCHBOARD_MEET_BOT_URL")

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "mode": mode, "agents": len(directory.agents), "people": len(directory.people),
                "meet": meet is not None, "invites": meet is not None and invites is not None}

    return app


def _twilio_auth_token(addr: str, role_id: str, secret_id: str, prefix: str = DEFAULT_PREFIX,
                       mount: str = DEFAULT_MOUNT) -> str:
    """Read the Twilio auth token once at start-up. Synchronous: the factory runs inside uvicorn's loop."""
    base = addr.rstrip("/")
    with httpx.Client(timeout=10.0) as client:
        login = client.post(f"{base}/v1/auth/approle/login", json={"role_id": role_id, "secret_id": secret_id})
        if login.status_code != 200:
            raise RuntimeError(f"OpenBao AppRole login failed with status {login.status_code}")
        token = login.json()["auth"]["client_token"]
        read = client.get(f"{base}/v1/{mount}/data/{prefix}/twilio", headers={"X-Vault-Token": token})
        if read.status_code != 200:
            raise RuntimeError(f"OpenBao read of {prefix}/twilio failed with status {read.status_code}")
        return read.json()["data"]["data"]["auth_token"]


def secret_store(env: Mapping[str, str]) -> tuple[SecretStore, str]:
    """The secret store the environment asks for, and the Twilio auth token read from it."""
    kind = (env.get("SWITCHBOARD_SECRETS") or ("openbao" if env.get("BAO_ADDR") else "env")).strip().lower()
    if kind == "env":
        token = env.get("TWILIO_AUTH_TOKEN")
        if not token:
            raise RuntimeError("TWILIO_AUTH_TOKEN is not set")
        return EnvSecretStore(env), token
    if kind != "openbao":
        raise RuntimeError("SWITCHBOARD_SECRETS must be openbao or env")
    addr, role_id, secret_id = env["BAO_ADDR"], env["BAO_ROLE_ID"], env["BAO_SECRET_ID"]
    prefix = (env.get("SWITCHBOARD_SECRET_PREFIX") or DEFAULT_PREFIX).strip("/")
    mount = (env.get("SWITCHBOARD_SECRET_MOUNT") or DEFAULT_MOUNT).strip("/")
    token = _twilio_auth_token(addr, role_id, secret_id, prefix, mount)
    return LazyOpenBao(addr, role_id, secret_id, prefix=prefix, mount=mount), token


def create_app_from_env(env: Mapping[str, str] | None = None) -> FastAPI:
    env = os.environ if env is None else env
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs every request URL at INFO. The routine's webhook URL is a secret in itself.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    directory = Directory.load(env["SWITCHBOARD_DIRECTORY"])
    secrets, token = secret_store(env)
    mode = env.get("SWITCHBOARD_MODE", "turns")
    eleven_config = None
    if mode == "eleven":
        # A missing or malformed map stops the service here rather than on the first call.
        eleven_config = ElevenConfig.load(eleven_config_path(env))
        unknown = sorted(set(eleven_config.agents) - {agent.name for agent in directory.agents})
        if unknown:
            log.warning("eleven config names agents that are not in the directory: %s", ", ".join(unknown))
        if eleven_config.operator is None:
            log.warning("eleven config has no operator: verified callers will get the turns flow")
        log.info("eleven: operator and %d agents mapped", len(eleven_config.agents))
    meet = meet_options(env, secrets)
    invites = invite_options(env, secrets)
    results = result_options(env)
    log.info("starting: mode=%s agents=%d people=%d meet=%s invites=%s callback_pin=%s", mode, len(directory.agents),
             len(directory.people), "on" if meet is not None else "off", "on" if invites is not None else "off",
             "on" if _callback_pin(env) else "off")
    return create_app(
        public_url=env["SWITCHBOARD_PUBLIC_URL"],
        directory=directory,
        auth_token=token,
        secrets=secrets,
        mode=mode,
        eleven_config=eleven_config,
        meet=meet,
        invites=invites,
        results=results,
        callback_pin=_callback_pin(env),
        agent_model=env.get("SWITCHBOARD_AGENT_MODEL") or DEFAULT_MODEL,
    )
