"""The parts that are new in the SDK: the public surface, the env and memory secret stores,
the configurable secret prefix, the Twilio call placer, the env factory and the sync CLI's settings."""
import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

import switchboard_sdk
from switchboard_sdk import (
    AgentEndpoint, Directory, ElevenLabsCredentials, EnvSecretStore, MemorySecretStore, OpenBaoStore, SecretError,
    TwilioCallPlacer, TwilioCredentials, create_app_from_env,
)
from switchboard_sdk.app import secret_store
from switchboard_sdk.secrets import env_key
from switchboard_sdk.telephony.signature import compute_signature

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_DIRECTORY = ROOT / "examples" / "config" / "directory.example.json"
ENV = {
    "SWITCHBOARD_PUBLIC_URL": "https://voice.example.test",
    "SWITCHBOARD_DIRECTORY": str(EXAMPLE_DIRECTORY),
    "TWILIO_ACCOUNT_SID": "ACfake", "TWILIO_AUTH_TOKEN": "fake-twilio-auth-token", "TWILIO_FROM_NUMBER": "+15550100000",
    "ELEVENLABS_API_KEY": "fake-eleven-key", "SWITCHBOARD_TOOL_SECRET": "fake-tool-secret",
    "SWITCHBOARD_AGENT_ATLAS_URL": "http://agent.test", "SWITCHBOARD_AGENT_ATLAS_TOKEN": "fake-gateway-token",
    "SWITCHBOARD_TOTP_ALEX_EXAMPLE": "FAKEBASE32SECRET",
}


def test_everything_in_all_is_importable_from_the_top_and_the_submodules():
    import switchboard_sdk.agents as agents
    import switchboard_sdk.auth as auth
    import switchboard_sdk.meetings as meetings
    import switchboard_sdk.protocols as protocols
    import switchboard_sdk.secrets as secrets
    import switchboard_sdk.telephony as telephony
    import switchboard_sdk.voice as voice

    for module in (switchboard_sdk, agents, auth, meetings, protocols, secrets, telephony, voice):
        assert module.__all__ == sorted(module.__all__), module.__name__
        for name in module.__all__:
            assert hasattr(module, name), f"{module.__name__}.{name}"


def test_the_concrete_parts_satisfy_the_protocols_structurally():
    directory = Directory.load(EXAMPLE_DIRECTORY)
    for method in ("agent_by_extension", "agent_by_name", "names_for", "person_by_phone", "operator"):
        assert callable(getattr(directory, method))
    for store in (MemorySecretStore(), EnvSecretStore({})):
        for method in ("agent_endpoint", "totp_secret", "twilio_credentials", "elevenlabs", "meet", "meet_mailbox"):
            assert callable(getattr(store, method))


@pytest.mark.parametrize("name,key", [("atlas", "ATLAS"), ("agent-a", "AGENT_A"), ("alex.example", "ALEX_EXAMPLE"),
                                      ("North Star", "NORTH_STAR"), ("_x_", "X")])
def test_env_key_spells_a_name_for_a_variable(name, key):
    assert env_key(name) == key


async def test_the_env_store_reads_each_secret_from_its_variables():
    store = EnvSecretStore(ENV)
    assert await store.twilio_credentials() == TwilioCredentials("ACfake", "+15550100000", "fake-twilio-auth-token")
    assert await store.elevenlabs() == ElevenLabsCredentials(api_key="fake-eleven-key", tool_secret="fake-tool-secret")
    assert await store.agent_endpoint("atlas") == AgentEndpoint("http://agent.test", "fake-gateway-token")
    assert await store.totp_secret("alex.example") == "FAKEBASE32SECRET"
    assert await store.totp_secret("sam.sample") is None


async def test_the_env_store_names_the_missing_variable_and_never_a_value():
    store = EnvSecretStore(ENV)
    with pytest.raises(SecretError, match="SWITCHBOARD_AGENT_QUILL_URL"):
        await store.agent_endpoint("quill")
    with pytest.raises(SecretError, match="SWITCHBOARD_MEET_BOT_KEY"):
        await store.meet()
    with pytest.raises(SecretError, match="SWITCHBOARD_MEET_MAIL_USER"):
        await store.meet_mailbox()
    assert "fake" not in repr(store)
    routine = EnvSecretStore({**ENV, "SWITCHBOARD_ROUTINE_WEBHOOK_URL": "https://hooks.example.test/x",
                              "SWITCHBOARD_ROUTINE_WEBHOOK_SECRET": "fake-routine-secret"})
    creds = await routine.elevenlabs()
    assert creds.routine_webhook_url == "https://hooks.example.test/x" and "fake" not in repr(creds)


async def test_the_memory_store_returns_what_it_holds_and_shows_nothing():
    store = MemorySecretStore(agents={"atlas": AgentEndpoint("http://agent.test", "fake-gateway-token")},
                              totp={"alex.example": "FAKEBASE32SECRET"})
    assert (await store.agent_endpoint("atlas")).url == "http://agent.test"
    assert await store.totp_secret("alex.example") == "FAKEBASE32SECRET" and await store.totp_secret("x") is None
    for read in (store.twilio_credentials, store.elevenlabs, store.meet, store.meet_mailbox):
        with pytest.raises(SecretError):
            await read()
    with pytest.raises(SecretError, match="quill"):
        await store.agent_endpoint("quill")
    assert "fake" not in repr(store) and "FAKEBASE32SECRET" not in repr(store)


async def test_the_openbao_prefix_and_mount_are_configurable():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": {"data": {"secret": "FAKEBASE32SECRET"}}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await OpenBaoStore("http://bao.test", "fake-token", client=client).totp_secret("alex")
    await OpenBaoStore("http://bao.test", "fake-token", client=client, prefix="/teams/voice/", mount="kv").totp_secret("alex")
    assert seen == ["http://bao.test/v1/secret/data/switchboard/totp/alex",
                    "http://bao.test/v1/kv/data/teams/voice/totp/alex"]


async def test_the_twilio_call_placer_rings_from_the_line_onto_the_voice_webhook():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(201, json={"sid": "CAfake-placed"})

    store = EnvSecretStore(ENV)
    place = TwilioCallPlacer(store, "https://voice.example.test/", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert await place("+15550100001") == "CAfake-placed"
    (request,) = seen
    assert str(request.url) == "https://api.twilio.com/2010-04-01/Accounts/ACfake/Calls.json"
    assert request.headers["Authorization"].startswith("Basic ")
    form = {key: value[0] for key, value in parse_qs(request.content.decode()).items()}
    assert form == {
        "To": "+15550100001", "From": "+15550100000", "Url": "https://voice.example.test/twilio/voice", "Method": "POST",
        "StatusCallback": "https://voice.example.test/twilio/status", "StatusCallbackMethod": "POST", "Timeout": "25",
    }
    assert "fake" not in repr(place)


async def test_the_twilio_call_placer_raises_when_twilio_refuses():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(401)))
    with pytest.raises(httpx.HTTPStatusError):
        await TwilioCallPlacer(EnvSecretStore(ENV), "https://voice.example.test", client)("+15550100001")


def test_the_secret_store_is_chosen_by_the_environment():
    store, token = secret_store(ENV)
    assert isinstance(store, EnvSecretStore) and token == "fake-twilio-auth-token"
    with pytest.raises(RuntimeError, match="TWILIO_AUTH_TOKEN"):
        secret_store({"SWITCHBOARD_SECRETS": "env"})
    with pytest.raises(RuntimeError, match="openbao or env"):
        secret_store({**ENV, "SWITCHBOARD_SECRETS": "keychain"})
    with pytest.raises(KeyError):
        secret_store({**ENV, "SWITCHBOARD_SECRETS": "openbao"})  # no BAO_ADDR


def test_the_openbao_store_is_chosen_when_its_address_is_set(monkeypatch):
    from switchboard_sdk import app as app_module
    from switchboard_sdk.secrets import LazyOpenBao

    asked = []

    def token(addr, role_id, secret_id, prefix, mount):
        asked.append((addr, prefix, mount))
        return "fake-twilio-auth-token"

    monkeypatch.setattr(app_module, "_twilio_auth_token", token)
    env = {"BAO_ADDR": "http://bao.test:8200", "BAO_ROLE_ID": "fake-role", "BAO_SECRET_ID": "fake-secret-id",
           "SWITCHBOARD_SECRET_PREFIX": "teams/voice"}
    store, found = secret_store(env)
    assert isinstance(store, LazyOpenBao) and found == "fake-twilio-auth-token"
    assert asked == [("http://bao.test:8200", "teams/voice", "secret")]


def test_an_app_built_from_the_environment_answers_signed_twilio_webhooks():
    client = TestClient(create_app_from_env(ENV))
    health = client.get("/healthz").json()
    assert health == {"ok": True, "mode": "turns", "agents": 3, "people": 2, "meet": False, "invites": False}
    params = {"CallSid": "CAfake-env", "From": "anonymous"}
    assert client.post("/twilio/voice", data=params).status_code == 403
    signature = compute_signature("fake-twilio-auth-token", "https://voice.example.test/twilio/voice", params)
    answered = client.post("/twilio/voice", data=params, headers={"X-Twilio-Signature": signature})
    assert answered.status_code == 200 and "<Response>" in answered.text


def test_the_example_app_builds_in_both_modes():
    from examples.app import build

    assert TestClient(build({})).get("/healthz").json()["mode"] == "turns"
    assert TestClient(build({"SWITCHBOARD_MODE": "eleven"})).get("/healthz").json()["mode"] == "eleven"


def test_the_example_files_agree_with_each_other():
    directory = Directory.load(EXAMPLE_DIRECTORY)
    names = {agent.name for agent in directory.agents}
    agent_map = json.loads((EXAMPLE_DIRECTORY.with_name("elevenlabs.example.json")).read_text())
    voices = json.loads((EXAMPLE_DIRECTORY.with_name("voices.example.json")).read_text())
    personas = {path.stem for path in (ROOT / "examples" / "personas").glob("*.md")} - {"README"}
    assert set(agent_map["agents"]) | {"operator"} == names == set(voices) == personas


async def test_the_bridge_sends_the_configured_model():
    from switchboard_sdk import AgentBridge

    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, text="data: [DONE]\n\n")

    store = MemorySecretStore(agents={"atlas": AgentEndpoint("http://agent.test", "fake-gateway-token")})
    for model, expected in ((None, "default"), ("my-agent-model", "my-agent-model")):
        kwargs = {} if model is None else {"model": model}
        bridge = AgentBridge(store, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), **kwargs)
        assert [part async for part in bridge.ask("atlas", "hi", "phone:CAfake:atlas")] == []
        assert seen[-1]["model"] == expected


def test_the_sync_cli_needs_an_https_public_url_and_reads_secrets_from_the_environment(monkeypatch, tmp_path):
    from switchboard_sdk.voice import sync

    for name in ("SWITCHBOARD_PUBLIC_URL", "ELEVENLABS_API_KEY", "SWITCHBOARD_TOOL_SECRET", "BAO_ADDR"):
        monkeypatch.delenv(name, raising=False)
    for argv in ([], ["--public-url", "http://switchboard.example.com"]):
        with pytest.raises(SystemExit, match="public-url"):
            sync.main(argv)
    with pytest.raises(SystemExit, match="ELEVENLABS_API_KEY"):
        sync.read_secrets(tmp_path / "absent.env")
    env_file = tmp_path / "sync.env"
    env_file.write_text("ELEVENLABS_API_KEY=fake-eleven-key\nSWITCHBOARD_TOOL_SECRET='fake-tool-secret'\n")
    assert sync.read_secrets(env_file) == ("fake-eleven-key", "fake-tool-secret")
    assert sync.scrub("key fake-eleven-key and fake-tool-secret") == "key *** and ***"


def test_the_sync_tools_call_the_configured_switchboard(monkeypatch):
    from switchboard_sdk.voice import sync

    monkeypatch.setattr(sync, "SWITCHBOARD_URL", "https://voice.example.test")
    tools = sync.tool_configs("secret-id-fake")
    assert {tool["api_schema"]["url"] for tool in tools.values()} == {
        "https://voice.example.test/twilio/eleven/connect", "https://voice.example.test/twilio/eleven/task",
        "https://voice.example.test/twilio/eleven/task/check", "https://voice.example.test/twilio/eleven/task/callback",
    }
    for tool in tools.values():
        assert tool["api_schema"]["request_headers"]["X-Switchboard-Secret"] == {"secret_id": "secret-id-fake"}
