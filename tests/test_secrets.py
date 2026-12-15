import asyncio
import json

import httpx
import pytest

from switchboard_sdk.secrets import AgentEndpoint, ElevenLabsCredentials, OpenBaoStore, SecretError, TwilioCredentials

ADDR = "http://bao.test:8200"
BAO_TOKEN = "fake-bao-token-not-real"
GW_TOKEN = "fake-gateway-token-not-real"


def make_store(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenBaoStore(ADDR, BAO_TOKEN, client=client)


def kv(data):
    return httpx.Response(200, json={"data": {"data": data, "metadata": {"version": 1}}})


async def test_agent_endpoint_reads_kv2_path_with_token_header():
    seen = []

    def handler(request):
        seen.append(request)
        return kv({"url": "http://agent.test:8080", "gateway_token": GW_TOKEN})

    endpoint = await make_store(handler).agent_endpoint("finder")

    assert endpoint == AgentEndpoint(url="http://agent.test:8080", gateway_token=GW_TOKEN)
    assert seen[0].method == "GET"
    assert str(seen[0].url) == f"{ADDR}/v1/secret/data/switchboard/agents/finder"
    assert seen[0].headers["X-Vault-Token"] == BAO_TOKEN


async def test_addr_trailing_slash_is_tolerated():
    seen = []

    def handler(request):
        seen.append(request)
        return kv({"url": "http://agent.test", "gateway_token": GW_TOKEN})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await OpenBaoStore(ADDR + "/", BAO_TOKEN, client=client).agent_endpoint("finder")
    assert str(seen[0].url) == f"{ADDR}/v1/secret/data/switchboard/agents/finder"


async def test_totp_secret_reads_secret_field():
    seen = []

    def handler(request):
        seen.append(request)
        return kv({"secret": "FAKEBASE32SECRET"})

    assert await make_store(handler).totp_secret("alice") == "FAKEBASE32SECRET"
    assert str(seen[0].url) == f"{ADDR}/v1/secret/data/switchboard/totp/alice"
    assert seen[0].headers["X-Vault-Token"] == BAO_TOKEN


async def test_totp_secret_404_is_none():
    store = make_store(lambda request: httpx.Response(404, json={"errors": []}))
    assert await store.totp_secret("nobody") is None


async def test_agent_endpoint_404_raises():
    store = make_store(lambda request: httpx.Response(404, json={"errors": []}))
    with pytest.raises(SecretError):
        await store.agent_endpoint("nobody")


@pytest.mark.parametrize("method,arg", [("agent_endpoint", "finder"), ("totp_secret", "alice")])
async def test_error_status_raises_without_token_or_body(method, arg):
    body = "permission denied: body-marker-do-not-leak"
    store = make_store(lambda request: httpx.Response(403, text=body))

    with pytest.raises(SecretError) as excinfo:
        await getattr(store, method)(arg)

    message = str(excinfo.value)
    assert "403" in message
    assert BAO_TOKEN not in message
    assert "body-marker-do-not-leak" not in message
    assert "permission denied" not in message
    assert BAO_TOKEN not in repr(excinfo.value)


async def test_missing_field_raises_without_values():
    store = make_store(lambda request: kv({"url": "http://agent.test", "other": GW_TOKEN}))
    with pytest.raises(SecretError) as excinfo:
        await store.agent_endpoint("finder")
    assert GW_TOKEN not in str(excinfo.value)


def test_agent_endpoint_repr_hides_token():
    endpoint = AgentEndpoint(url="http://agent.test:8080", gateway_token=GW_TOKEN)
    assert GW_TOKEN not in repr(endpoint)
    assert GW_TOKEN not in str(endpoint)
    assert "http://agent.test:8080" in repr(endpoint)


# --- Twilio credentials -------------------------------------------------------

TWILIO_TOKEN = "fake-twilio-auth-token-not-real"
TWILIO = {"account_sid": "ACfake", "auth_token": TWILIO_TOKEN, "from_number": "+15550100006"}


async def test_twilio_credentials_reads_kv2_path():
    seen = []

    def handler(request):
        seen.append(request)
        return kv(TWILIO)

    creds = await make_store(handler).twilio_credentials()

    assert creds == TwilioCredentials(
        account_sid="ACfake", auth_token=TWILIO_TOKEN, from_number="+15550100006"
    )
    assert str(seen[0].url) == f"{ADDR}/v1/secret/data/switchboard/twilio"
    assert seen[0].headers["X-Vault-Token"] == BAO_TOKEN


def test_twilio_credentials_repr_hides_token_and_is_frozen():
    creds = TwilioCredentials(account_sid="ACfake", auth_token=TWILIO_TOKEN, from_number="+15550100006")
    assert TWILIO_TOKEN not in repr(creds)
    assert TWILIO_TOKEN not in str(creds)
    assert "ACfake" in repr(creds)
    with pytest.raises(AttributeError):
        creds.auth_token = "other"


async def test_twilio_credentials_404_raises():
    store = make_store(lambda request: httpx.Response(404, json={"errors": []}))
    with pytest.raises(SecretError):
        await store.twilio_credentials()


@pytest.mark.parametrize("missing", ["account_sid", "auth_token", "from_number"])
async def test_twilio_credentials_missing_field_raises_without_values(missing):
    data = {k: v for k, v in TWILIO.items() if k != missing}
    store = make_store(lambda request: kv(data))
    with pytest.raises(SecretError) as excinfo:
        await store.twilio_credentials()
    assert missing in str(excinfo.value)
    assert TWILIO_TOKEN not in str(excinfo.value)


# --- AppRole login ------------------------------------------------------------

ROLE_ID = "fake-role-id-not-real"
SECRET_ID = "fake-secret-id-not-real"
LOGIN_URL = f"{ADDR}/v1/auth/approle/login"


def login_ok(token):
    return httpx.Response(200, json={"auth": {"client_token": token, "lease_duration": 3600}})


async def approle_store(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return await OpenBaoStore.from_approle(ADDR + "/", ROLE_ID, SECRET_ID, client=client)


async def test_from_approle_logs_in_and_reads_with_the_client_token():
    seen = []

    def handler(request):
        seen.append(request)
        if request.method == "POST":
            return login_ok("fake-client-token-1")
        return kv(TWILIO)

    store = await approle_store(handler)
    await store.twilio_credentials()

    assert seen[0].method == "POST"
    assert str(seen[0].url) == LOGIN_URL
    assert json.loads(seen[0].content) == {"role_id": ROLE_ID, "secret_id": SECRET_ID}
    assert "X-Vault-Token" not in seen[0].headers
    assert seen[1].headers["X-Vault-Token"] == "fake-client-token-1"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, text="invalid role or secret ID: body-marker-do-not-leak"),
        httpx.Response(200, text="not json body-marker-do-not-leak"),
        httpx.Response(200, json={"auth": None}),
        httpx.Response(200, json={"auth": {"client_token": ""}}),
    ],
)
async def test_from_approle_failure_raises_without_secret_material(response):
    with pytest.raises(SecretError) as excinfo:
        await approle_store(lambda request: response)

    text = str(excinfo.value) + repr(excinfo.value)
    assert "approle login" in text
    assert ROLE_ID not in text
    assert SECRET_ID not in text
    assert "body-marker-do-not-leak" not in text
    assert excinfo.value.__cause__ is None


async def test_from_approle_transport_error_raises_secret_error():
    def handler(request):
        raise httpx.ConnectError(f"refused {SECRET_ID}")

    with pytest.raises(SecretError) as excinfo:
        await approle_store(handler)
    assert SECRET_ID not in str(excinfo.value)
    assert "ConnectError" in str(excinfo.value)
    assert excinfo.value.__cause__ is None


async def test_expired_token_logs_in_again_once_and_retries():
    logins = []
    reads = []

    def handler(request):
        if request.method == "POST":
            logins.append(request)
            return login_ok(f"fake-client-token-{len(logins)}")
        reads.append(request.headers["X-Vault-Token"])
        if request.headers["X-Vault-Token"] == "fake-client-token-1":
            return httpx.Response(403, json={"errors": ["permission denied"]})
        return kv({"secret": "FAKEBASE32SECRET"})

    store = await approle_store(handler)

    assert await store.totp_secret("alice") == "FAKEBASE32SECRET"
    assert await store.totp_secret("alice") == "FAKEBASE32SECRET"
    assert len(logins) == 2
    assert reads == ["fake-client-token-1", "fake-client-token-2", "fake-client-token-2"]


async def test_403_after_a_fresh_login_raises_and_does_not_loop():
    logins = []

    def handler(request):
        if request.method == "POST":
            logins.append(request)
            return login_ok(f"fake-client-token-{len(logins)}")
        return httpx.Response(403, json={"errors": ["permission denied"]})

    store = await approle_store(handler)
    with pytest.raises(SecretError) as excinfo:
        await store.agent_endpoint("finder")

    assert "403" in str(excinfo.value)
    assert "fake-client-token" not in str(excinfo.value)
    assert len(logins) == 2


async def test_concurrent_reads_with_an_expired_token_log_in_again_only_once():
    logins = []

    def handler(request):
        if request.method == "POST":
            logins.append(request)
            return login_ok(f"fake-client-token-{len(logins)}")
        if request.headers["X-Vault-Token"] == "fake-client-token-1":
            return httpx.Response(403, json={"errors": ["permission denied"]})
        return kv({"secret": "FAKEBASE32SECRET"})

    store = await approle_store(handler)
    results = await asyncio.gather(*(store.totp_secret(f"user{i}") for i in range(5)))

    assert results == ["FAKEBASE32SECRET"] * 5
    assert len(logins) == 2


async def test_static_token_store_does_not_attempt_login_on_403():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(403, json={"errors": ["permission denied"]})

    with pytest.raises(SecretError):
        await make_store(handler).twilio_credentials()
    assert [r.method for r in seen] == ["GET"]


# --- ElevenLabs credentials ---------------------------------------------------

ELEVEN_KEY = "fake-elevenlabs-api-key-not-real"
ELEVEN_TOOL = "fake-tool-secret-not-real"
ELEVEN = {"api_key": ELEVEN_KEY, "tool_secret": ELEVEN_TOOL}


async def test_elevenlabs_reads_kv2_path():
    seen = []

    def handler(request):
        seen.append(request)
        return kv(ELEVEN)

    creds = await make_store(handler).elevenlabs()

    assert creds == ElevenLabsCredentials(api_key=ELEVEN_KEY, tool_secret=ELEVEN_TOOL)
    assert str(seen[0].url) == f"{ADDR}/v1/secret/data/switchboard/elevenlabs"
    assert seen[0].headers["X-Vault-Token"] == BAO_TOKEN


def test_elevenlabs_repr_hides_both_values_and_is_frozen():
    creds = ElevenLabsCredentials(api_key=ELEVEN_KEY, tool_secret=ELEVEN_TOOL)
    for shown in (repr(creds), str(creds)):
        assert ELEVEN_KEY not in shown and ELEVEN_TOOL not in shown
    with pytest.raises(AttributeError):
        creds.api_key = "other"


ROUTINE_URL = "https://hooks.elevenlabs.example/v1/hooks/fake-not-real"
ROUTINE_SECRET = "fake-routine-webhook-secret-not-real"


async def test_elevenlabs_reads_the_optional_routine_keys():
    data = {**ELEVEN, "routine_webhook_url": ROUTINE_URL, "routine_webhook_secret": ROUTINE_SECRET}
    creds = await make_store(lambda request: kv(data)).elevenlabs()

    assert (creds.routine_webhook_url, creds.routine_webhook_secret) == (ROUTINE_URL, ROUTINE_SECRET)
    assert (creds.api_key, creds.tool_secret) == (ELEVEN_KEY, ELEVEN_TOOL)
    for shown in (repr(creds), str(creds)):
        assert ROUTINE_URL not in shown and ROUTINE_SECRET not in shown and "fake-not-real" not in shown


@pytest.mark.parametrize("value", [None, "", 5, ["x"], {"url": "x"}, True])
async def test_elevenlabs_puts_up_with_routine_keys_that_are_absent_or_not_strings(value):
    data = {**ELEVEN, "routine_webhook_url": value, "routine_webhook_secret": value, "some_other_key": "ignored"}
    creds = await make_store(lambda request: kv(data)).elevenlabs()
    assert creds.routine_webhook_url is None and creds.routine_webhook_secret is None
    assert creds == ElevenLabsCredentials(api_key=ELEVEN_KEY, tool_secret=ELEVEN_TOOL)

    without = await make_store(lambda request: kv(ELEVEN)).elevenlabs()
    assert without.routine_webhook_url is None and without.routine_webhook_secret is None


async def test_elevenlabs_404_raises():
    store = make_store(lambda request: httpx.Response(404, json={"errors": []}))
    with pytest.raises(SecretError, match="switchboard/elevenlabs"):
        await store.elevenlabs()


@pytest.mark.parametrize("missing", ["api_key", "tool_secret"])
async def test_elevenlabs_missing_field_raises_without_values(missing):
    data = {k: v for k, v in ELEVEN.items() if k != missing}
    store = make_store(lambda request: kv(data))
    with pytest.raises(SecretError) as excinfo:
        await store.elevenlabs()
    assert missing in str(excinfo.value)
    assert ELEVEN_KEY not in str(excinfo.value) and ELEVEN_TOOL not in str(excinfo.value)


# --- meeting bot layer ------------------------------------------------------------------------


async def test_meet_reads_kv2_path_and_the_llm_key_is_optional():
    seen = []

    def handler(request):
        seen.append(request)
        return kv({"api_key": "fake-attendee-key", "webhook_secret": "ZmFrZQ=="})

    creds = await make_store(handler).meet()

    assert str(seen[0].url) == f"{ADDR}/v1/secret/data/switchboard/meet"
    assert (creds.api_key, creds.webhook_secret, creds.fast_llm_key) == ("fake-attendee-key", "ZmFrZQ==", None)
    assert "fake-attendee-key" not in repr(creds) and "ZmFrZQ" not in repr(creds)


async def test_meet_missing_secret_or_field_raises_without_values():
    with pytest.raises(SecretError, match="switchboard/meet"):
        await make_store(lambda request: httpx.Response(404)).meet()
    with pytest.raises(SecretError, match="webhook_secret") as failed:
        await make_store(lambda request: kv({"api_key": "fake-attendee-key"})).meet()
    assert "fake-attendee-key" not in str(failed.value)


async def test_meet_mailbox_reads_the_login_and_the_optional_trust_value_from_the_meet_secret():
    seen = []

    def handler(request):
        seen.append(request)
        return kv({"api_key": "k", "webhook_secret": "w", "mail_user": "meetings", "mail_password": "fake-app-password"})

    creds = await make_store(handler).meet_mailbox()
    assert str(seen[0].url) == f"{ADDR}/v1/secret/data/switchboard/meet"
    assert (creds.user, creds.password, creds.trust_value) == ("meetings", "fake-app-password", None)
    assert "fake-app-password" not in repr(creds)
    marked = await make_store(lambda r: kv({"mail_user": "m", "mail_password": "p", "mail_trust_value": "fake-marker"})).meet_mailbox()
    assert marked.trust_value == "fake-marker" and "fake-marker" not in repr(marked)
    with pytest.raises(SecretError, match="mail_password") as failed:
        await make_store(lambda request: kv({"mail_user": "meetings"})).meet_mailbox()
    assert "meetings" not in str(failed.value)
