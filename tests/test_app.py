import json
from pathlib import Path

from fastapi.testclient import TestClient

from switchboard_sdk.app import create_app
from switchboard_sdk.directory import Directory
from switchboard_sdk.telephony.signature import compute_signature


class NoSecrets:
    async def agent_endpoint(self, agent):
        raise AssertionError("not used")

    async def totp_secret(self, username):
        return None


def _app():
    example = Path(__file__).resolve().parents[1] / "examples" / "config" / "directory.example.json"
    directory = Directory.from_dict(json.loads(example.read_text(encoding="utf-8")))
    return create_app(public_url="https://voice.example.test/", directory=directory,
                 auth_token="fake-twilio-auth-token", secrets=NoSecrets(), mode="turns")


def test_healthz_reports_counts_without_auth():
    body = TestClient(_app()).get("/healthz").json()
    assert body["ok"] is True and body["mode"] == "turns" and body["agents"] >= 1


def test_unsigned_webhook_is_refused_and_signed_anonymous_call_is_answered():
    client = TestClient(_app())
    params = {"CallSid": "CAfake-app", "From": "anonymous"}
    assert client.post("/twilio/voice", data=params).status_code == 403
    sig = compute_signature("fake-twilio-auth-token", "https://voice.example.test/twilio/voice", params)
    ok = client.post("/twilio/voice", data=params, headers={"X-Twilio-Signature": sig})
    assert ok.status_code == 200 and "<Response>" in ok.text


def _eleven_app(tmp_path=None):
    from switchboard_sdk.voice.eleven import ElevenConfig

    example = Path(__file__).resolve().parents[1] / "examples" / "config" / "directory.example.json"
    directory = Directory.from_dict(json.loads(example.read_text(encoding="utf-8")))
    config = ElevenConfig.load(example.with_name("elevenlabs.example.json"))
    return create_app(public_url="https://voice.example.test/", directory=directory,
                 auth_token="fake-twilio-auth-token", secrets=NoSecrets(), mode="eleven", eleven_config=config)


def test_eleven_mode_builds_with_its_routes_alongside_the_turns_ones():
    client = TestClient(_eleven_app())
    assert client.get("/healthz").json()["mode"] == "eleven"
    assert client.post("/twilio/eleven/resume", data={"CallSid": "CAfake-app"}).status_code == 403
    assert client.post("/twilio/operator", data={"CallSid": "CAfake-app"}).status_code == 403


def test_eleven_mode_without_a_config_does_not_start():
    import pytest

    example = Path(__file__).resolve().parents[1] / "examples" / "config" / "directory.example.json"
    directory = Directory.from_dict(json.loads(example.read_text(encoding="utf-8")))
    with pytest.raises(ValueError):
        create_app(public_url="https://voice.example.test/", directory=directory,
              auth_token="fake-twilio-auth-token", secrets=NoSecrets(), mode="eleven")


def test_the_example_eleven_config_names_only_agents_in_the_example_directory():
    from switchboard_sdk.voice.eleven import ElevenConfig

    root = Path(__file__).resolve().parents[1] / "examples" / "config"
    directory = Directory.from_dict(json.loads((root / "directory.example.json").read_text(encoding="utf-8")))
    config = ElevenConfig.load(root / "elevenlabs.example.json")
    assert set(config.agents) <= {agent.name for agent in directory.agents}


def test_eleven_config_path_comes_from_the_environment_with_a_default():
    from switchboard_sdk.app import eleven_config_path

    assert eleven_config_path({}) == "config/elevenlabs.json"
    assert eleven_config_path({"SWITCHBOARD_ELEVEN_CONFIG": "/etc/sb/eleven.json"}) == "/etc/sb/eleven.json"


async def test_lazy_openbao_passes_the_eleven_mode_secrets_through(monkeypatch):
    from switchboard_sdk.secrets import openbao as app_module

    class Store:
        async def elevenlabs(self):
            return "eleven"

        async def twilio_credentials(self):
            return "twilio"

    async def from_approle(addr, role_id, secret_id, **where):
        return Store()

    monkeypatch.setattr(app_module.OpenBaoStore, "from_approle", from_approle)
    lazy = app_module.LazyOpenBao("http://bao.test:8200", "fake-role", "fake-secret-id")
    assert await lazy.elevenlabs() == "eleven" and await lazy.twilio_credentials() == "twilio"


# --- results kept past a hang-up ----------------------------------------------------------------


def test_quiet_hours_come_from_the_environment_with_defaults():
    import pytest
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from switchboard_sdk.app import result_options
    from switchboard_sdk.voice.results import QuietHours

    def at(hour, tz):
        return datetime(2026, 12, 14, hour, 30, tzinfo=ZoneInfo(tz)).timestamp()

    assert result_options({}).quiet == QuietHours.parse("22:00-07:00", "UTC")
    berlin = result_options({"SWITCHBOARD_QUIET_HOURS": "21:00-08:00", "SWITCHBOARD_TZ": "Europe/Berlin"}).quiet
    assert berlin.contains(at(21, "Europe/Berlin")) and not berlin.contains(at(20, "Europe/Berlin"))
    assert not berlin.contains(at(12, "America/Guatemala"))  # 19:30 in Berlin
    assert not result_options({"SWITCHBOARD_QUIET_HOURS": "off"}).quiet.contains(at(3, "America/Guatemala"))
    assert result_options({"SWITCHBOARD_TZ": ""}).quiet == result_options({}).quiet
    for bad in ({"SWITCHBOARD_QUIET_HOURS": "late"}, {"SWITCHBOARD_TZ": "Mars/Nowhere"}):
        with pytest.raises(ValueError):
            result_options(bad)


def test_eleven_mode_has_the_result_routes_and_they_want_the_secret():
    client = TestClient(_eleven_app())
    for path in ("/twilio/eleven/task/callback", "/twilio/eleven/callback/request",
                 "/twilio/eleven/callback/status", "/twilio/eleven/callback/missed"):
        assert client.post(path, json={}).status_code in (401, 503)  # these fake secrets hold no tool secret
    assert TestClient(_app()).post("/twilio/eleven/callback/request", json={}).status_code == 404


# --- meetings ---------------------------------------------------------------------------------


def test_meetings_are_off_without_a_bot_url_and_the_routes_do_not_exist():
    from switchboard_sdk.app import meet_options

    assert meet_options({}, NoSecrets()) is None
    client = TestClient(_app())
    assert client.get("/healthz").json()["meet"] is False
    assert client.post("/meet/webhook", json={}).status_code == 404
    assert client.post("/twilio/eleven/meet/join", json={}).status_code == 404


def test_meet_options_need_the_fast_model_and_read_paths_from_the_environment(tmp_path):
    import pytest

    from switchboard_sdk.app import meet_options

    with pytest.raises(RuntimeError, match="SWITCHBOARD_FAST_LLM_URL"):
        meet_options({"SWITCHBOARD_MEET_BOT_URL": "http://127.0.0.1:8000"}, NoSecrets())
    env = {"SWITCHBOARD_MEET_BOT_URL": "http://127.0.0.1:8000", "SWITCHBOARD_FAST_LLM_URL": "http://llm.test/v1",
           "SWITCHBOARD_FAST_LLM_MODEL": "small", "SWITCHBOARD_MEET_DATA": str(tmp_path / "m"),
           "SWITCHBOARD_PERSONAS": str(tmp_path / "p")}
    options = meet_options(env, NoSecrets())
    assert options.data_dir == tmp_path / "m" and options.personas_dir == tmp_path / "p"
    assert meet_options({**env, "SWITCHBOARD_MEET_DATA": ""}, NoSecrets()).data_dir.name == "meetings"


async def test_meet_keys_come_from_the_environment_or_else_from_openbao():
    from switchboard_sdk.app import MeetKeys
    from switchboard_sdk.secrets import MeetCredentials

    class Store:
        reads = 0

        async def meet(self):
            Store.reads += 1
            return MeetCredentials(api_key="fake-bao-key", webhook_secret="fake-bao-secret", fast_llm_key="fake-bao-llm")

    env_keys = MeetKeys({"SWITCHBOARD_MEET_BOT_KEY": "fake-env-key", "SWITCHBOARD_MEET_WEBHOOK_SECRET": "fake-env-secret"}, Store())
    assert (await env_keys.bot_key(), await env_keys.webhook_secret(), await env_keys.llm_key()) == (
        "fake-env-key", "fake-env-secret", None)
    assert Store.reads == 0 and "fake" not in repr(env_keys)
    bao_keys = MeetKeys({"SWITCHBOARD_MEET_BOT_KEY": "only-half-set"}, Store())
    assert (await bao_keys.bot_key(), await bao_keys.webhook_secret(), await bao_keys.llm_key()) == (
        "fake-bao-key", "fake-bao-secret", "fake-bao-llm")
    assert Store.reads == 1  # kept between reads
    assert await MeetKeys({"SWITCHBOARD_FAST_LLM_KEY": "fake-env-llm"}, Store()).llm_key() == "fake-env-llm"


def test_an_app_built_with_meet_options_has_the_webhook_and_tool_routes_in_every_mode(tmp_path):
    from switchboard_sdk.app import meet_options

    example = Path(__file__).resolve().parents[1] / "examples" / "config" / "directory.example.json"
    directory = Directory.from_dict(json.loads(example.read_text(encoding="utf-8")))
    env = {"SWITCHBOARD_MEET_BOT_URL": "http://127.0.0.1:8000", "SWITCHBOARD_FAST_LLM_URL": "http://llm.test/v1",
           "SWITCHBOARD_FAST_LLM_MODEL": "small", "SWITCHBOARD_MEET_DATA": str(tmp_path),
           "SWITCHBOARD_MEET_BOT_KEY": "fake-env-key", "SWITCHBOARD_MEET_WEBHOOK_SECRET": "ZmFrZS1zZWNyZXQ="}
    app = create_app(public_url="https://voice.example.test/", directory=directory, auth_token="fake-twilio-auth-token",
                secrets=NoSecrets(), mode="turns", meet=meet_options(env, NoSecrets()))
    client = TestClient(app)
    assert client.get("/healthz").json()["meet"] is True
    assert client.post("/meet/webhook", json={"trigger": "bot.state_change"}).status_code == 401  # unsigned
    assert client.post("/twilio/eleven/meet/join", json={"meeting": "abc-defg-hij"}).status_code in (401, 503)
    assert client.post("/twilio/eleven/meet/leave", json={}).status_code in (401, 503)
    assert app.state.meetings.active() == ()


async def test_lazy_openbao_passes_the_meet_secret_through(monkeypatch):
    from switchboard_sdk.secrets import openbao as app_module
    from switchboard_sdk.secrets import MeetCredentials

    class Store:
        async def meet(self):
            return MeetCredentials(api_key="fake-key", webhook_secret="fake-secret")

    async def from_approle(*args, **where):
        return Store()

    monkeypatch.setattr(app_module.OpenBaoStore, "from_approle", from_approle)
    creds = await app_module.LazyOpenBao("http://bao.test", "role", "secret").meet()
    assert creds.api_key == "fake-key" and "fake" not in repr(creds)


# --- invitations -------------------------------------------------------------------------------

_MEET_ENV = {"SWITCHBOARD_MEET_BOT_URL": "http://127.0.0.1:8000", "SWITCHBOARD_FAST_LLM_URL": "http://llm.test/v1",
             "SWITCHBOARD_FAST_LLM_MODEL": "small", "SWITCHBOARD_MEET_BOT_KEY": "fake-env-key",
             "SWITCHBOARD_MEET_WEBHOOK_SECRET": "ZmFrZS1zZWNyZXQ="}
_INVITE_ENV = {"SWITCHBOARD_MEET_MAIL_HOST": "127.0.0.1", "SWITCHBOARD_MEET_MAIL_TLS_NAME": "mail.switchboard.example",
               "SWITCHBOARD_MEET_MAIL_ADDRESS": "Meetings@Switchboard.Example",
               "SWITCHBOARD_MEET_MAIL_AUTHSERV_ID": "mail.switchboard.example",
               "SWITCHBOARD_MEET_DEFAULT_AGENT": "atlas",
               "SWITCHBOARD_MEET_INVITE_ALLOW": "owner17@mail.example, studio.example"}


def test_invitations_are_off_without_a_mail_host_or_with_an_empty_allowlist():
    from switchboard_sdk.app import invite_options

    assert invite_options({}, NoSecrets()) is None
    assert invite_options({**_INVITE_ENV, "SWITCHBOARD_MEET_INVITE_ALLOW": " , "}, NoSecrets()) is None
    assert invite_options({k: v for k, v in _INVITE_ENV.items() if k != "SWITCHBOARD_MEET_INVITE_ALLOW"}, NoSecrets()) is None
    assert TestClient(_app()).get("/healthz").json()["invites"] is False


def test_invite_options_are_read_from_the_environment_and_bad_ones_stop_the_service():
    import pytest

    from switchboard_sdk.app import invite_options

    options = invite_options(_INVITE_ENV, NoSecrets())
    assert (options.mailbox, options.authserv_id, options.default_agent) == (
        "meetings@switchboard.example", "mail.switchboard.example", "atlas")
    assert (options.folder, options.processed, options.interval, options.default_tz) == ("INBOX", "Processed", 30.0, "UTC")
    assert options.allow.permits("OWNER17@mail.example") and options.allow.permits("x@studio.example")
    assert not options.keys.uses_trust_header
    for change, complaint in (({"SWITCHBOARD_MEET_INVITE_ALLOW": "owner17@mail.example, not a domain"}, "entry 2"),
                              ({"SWITCHBOARD_MEET_MAIL_AUTHSERV_ID": " "}, "SWITCHBOARD_MEET_MAIL_AUTHSERV_ID"),
                              ({"SWITCHBOARD_MEET_DEFAULT_AGENT": ""}, "SWITCHBOARD_MEET_DEFAULT_AGENT"),
                              ({"SWITCHBOARD_MEET_MAIL_ADDRESS": "nonsense"}, "not an email address"),
                              ({"SWITCHBOARD_MEET_MAIL_PORT": "imap"}, "must be numbers"),
                              ({"SWITCHBOARD_MEET_TRUST_HEADER": "Bad Name:"}, "not a header name")):
        with pytest.raises((RuntimeError, ValueError), match=complaint):
            invite_options({**_INVITE_ENV, **change}, NoSecrets())


async def test_mail_keys_come_from_the_environment_or_else_from_openbao_and_a_missing_trust_value_is_an_error():
    import pytest

    from switchboard_sdk.app import MailKeys
    from switchboard_sdk.secrets import MailboxCredentials

    class Store:
        trust = "fake-bao-marker"

        async def meet_mailbox(self):
            return MailboxCredentials(user="meetings", password="fake-bao-password", trust_value=Store.trust)

    assert await MailKeys({}, Store()).login() == ("meetings", "fake-bao-password")
    env = {"SWITCHBOARD_MEET_MAIL_USER": "u", "SWITCHBOARD_MEET_MAIL_PASSWORD": "fake-env-password"}
    assert await MailKeys(env, NoSecrets()).login() == ("u", "fake-env-password")
    assert await MailKeys({"SWITCHBOARD_MEET_MAIL_USER": "only-half"}, Store()).login() == ("meetings", "fake-bao-password")
    keys = MailKeys({"SWITCHBOARD_MEET_TRUST_HEADER": "X-Switchboard-Inbound"}, Store())
    marker = await keys.trust()
    assert keys.uses_trust_header and (marker.name, marker.value) == ("X-Switchboard-Inbound", "fake-bao-marker")
    assert "fake" not in repr(keys) and "fake" not in repr(marker)
    Store.trust = None
    with pytest.raises(RuntimeError, match="value is not set"):
        await MailKeys({"SWITCHBOARD_MEET_TRUST_HEADER": "X-Switchboard-Inbound"}, Store()).trust()


def _invite_app(tmp_path, monkeypatch, **changes):
    from switchboard_sdk import app as app_module
    from switchboard_sdk.app import invite_options, meet_options

    started = []

    async def run(self):
        started.append(type(self).__name__)

    monkeypatch.setattr(app_module.MeetScheduler, "run", run)
    monkeypatch.setattr(app_module.MailboxPoller, "run", run)
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "atlas.md").write_text("x")
    (personas / "quill.md").write_text("---\nspoken_name: Ops\n---\nYou are Ops.")
    example = Path(__file__).resolve().parents[1] / "examples" / "config" / "directory.example.json"
    directory = Directory.from_dict(json.loads(example.read_text(encoding="utf-8")))
    meet_env = {**_MEET_ENV, "SWITCHBOARD_MEET_DATA": str(tmp_path / "data"), "SWITCHBOARD_PERSONAS": str(personas)}
    app = create_app(public_url="https://voice.example.test/", directory=directory, auth_token="fake-twilio-auth-token",
                secrets=NoSecrets(), mode="turns", meet=meet_options(meet_env, NoSecrets()),
                invites=invite_options({**_INVITE_ENV, **changes}, NoSecrets()))
    return app, started


def test_an_app_with_invitations_runs_the_poller_and_the_scheduler_while_it_is_up(tmp_path, monkeypatch):
    app, started = _invite_app(tmp_path, monkeypatch, SWITCHBOARD_MEET_DEFAULT_AGENT="quill")
    assert started == []  # nothing runs before the app starts
    with TestClient(app) as client:
        assert client.get("/healthz").json()["invites"] is True
        assert sorted(started) == ["MailboxPoller", "MeetScheduler"]


async def test_the_scheduler_joins_through_the_invite_path_at_tier_known(tmp_path, monkeypatch):
    from switchboard_sdk.meetings.manager import MeetError

    app, _ = _invite_app(tmp_path, monkeypatch, SWITCHBOARD_MEET_DEFAULT_AGENT="quill")
    scheduler, intake, poller = app.state.invites
    assert scheduler._join == app.state.meetings.join_by_invite
    import pytest
    with pytest.raises(MeetError, match="may not send an agent"):  # the manager holds the same allowlist
        await app.state.meetings.join_by_invite("abc-defg-hij", "quill", "stranger@mail.example")


def test_a_default_agent_without_a_persona_file_or_invitations_without_meetings_stop_the_service(tmp_path, monkeypatch):
    import pytest

    from switchboard_sdk.app import invite_options

    with pytest.raises(RuntimeError, match="not a directory agent with a persona file"):
        _invite_app(tmp_path, monkeypatch, SWITCHBOARD_MEET_DEFAULT_AGENT="operator")
    example = Path(__file__).resolve().parents[1] / "examples" / "config" / "directory.example.json"
    directory = Directory.from_dict(json.loads(example.read_text(encoding="utf-8")))
    with pytest.raises(RuntimeError, match="invitations need meetings"):
        create_app(public_url="https://voice.example.test/", directory=directory, auth_token="t", secrets=NoSecrets(),
              mode="turns", invites=invite_options(_INVITE_ENV, NoSecrets()))
