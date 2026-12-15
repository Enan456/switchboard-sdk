"""OpenBao / HashiCorp Vault implementation of the secret store (KV v2, AppRole or token)."""
import asyncio

import httpx

from switchboard_sdk.secrets.base import (
    AgentEndpoint, ElevenLabsCredentials, MailboxCredentials, MeetCredentials, SecretError, TwilioCredentials,
    _field, _optional,
)

DEFAULT_PREFIX = "switchboard"
DEFAULT_MOUNT = "secret"


class OpenBaoStore:
    """OpenBao / HashiCorp Vault KV v2 reader.

    Secrets are read from ``<mount>/data/<prefix>/...``: ``twilio``, ``elevenlabs``, ``meet``,
    ``agents/<agent name>`` and ``totp/<username>``. ``prefix`` defaults to ``switchboard``
    and ``mount`` to ``secret``.
    """

    def __init__(self, addr: str, token: str, client: httpx.AsyncClient | None = None, *,
                 prefix: str = DEFAULT_PREFIX, mount: str = DEFAULT_MOUNT):
        self._addr = addr.rstrip("/")
        self._prefix = prefix.strip("/")
        self._mount = mount.strip("/")
        self._token = token
        self._client = client or httpx.AsyncClient()
        self._approle: tuple[str, str] | None = None
        self._login_lock = asyncio.Lock()

    @classmethod
    async def from_approle(
        cls,
        addr: str,
        role_id: str,
        secret_id: str,
        client: httpx.AsyncClient | None = None,
        *,
        prefix: str = DEFAULT_PREFIX,
        mount: str = DEFAULT_MOUNT,
    ) -> "OpenBaoStore":
        """Log in with an AppRole and return a store holding the resulting client token.

        The store keeps the role credentials and logs in again, once per read, when
        OpenBao answers 403 (the token expired or was revoked), so a long-running
        service needs neither a static token nor a renewal loop.
        """
        store = cls(addr, "", client=client, prefix=prefix, mount=mount)
        store._approle = (role_id, secret_id)
        store._token = await store._login()
        return store

    async def twilio_credentials(self) -> TwilioCredentials:
        path = f"{self._prefix}/twilio"
        data = await self._read(path)
        if data is None:
            raise SecretError(f"secret {path} not found")
        return TwilioCredentials(
            account_sid=_field(data, "account_sid", path),
            from_number=_field(data, "from_number", path),
            auth_token=_field(data, "auth_token", path),
        )

    async def elevenlabs(self) -> ElevenLabsCredentials:
        path = f"{self._prefix}/elevenlabs"
        data = await self._read(path)
        if data is None:
            raise SecretError(f"secret {path} not found")
        return ElevenLabsCredentials(
            api_key=_field(data, "api_key", path),
            tool_secret=_field(data, "tool_secret", path),
            routine_webhook_url=_optional(data, "routine_webhook_url"),
            routine_webhook_secret=_optional(data, "routine_webhook_secret"),
        )

    async def meet(self) -> MeetCredentials:
        path = f"{self._prefix}/meet"
        data = await self._read(path)
        if data is None:
            raise SecretError(f"secret {path} not found")
        llm_key = _optional(data, "fast_llm_key")
        return MeetCredentials(
            api_key=_field(data, "api_key", path),
            webhook_secret=_field(data, "webhook_secret", path),
            fast_llm_key=llm_key,
        )

    async def meet_mailbox(self) -> MailboxCredentials:
        """``mail_user`` and ``mail_password`` (and optionally ``mail_trust_value``) of the meet secret."""
        path = f"{self._prefix}/meet"
        data = await self._read(path)
        if data is None:
            raise SecretError(f"secret {path} not found")
        trust = data.get("mail_trust_value")
        return MailboxCredentials(
            user=_field(data, "mail_user", path),
            password=_field(data, "mail_password", path),
            trust_value=trust if isinstance(trust, str) and trust else None,
        )

    async def agent_endpoint(self, agent: str) -> AgentEndpoint:
        path = f"{self._prefix}/agents/{agent}"
        data = await self._read(path)
        if data is None:
            raise SecretError(f"secret {path} not found")
        return AgentEndpoint(
            url=_field(data, "url", path),
            gateway_token=_field(data, "gateway_token", path),
        )

    async def totp_secret(self, username: str) -> str | None:
        path = f"{self._prefix}/totp/{username}"
        data = await self._read(path)
        if data is None:
            return None
        return _field(data, "secret", path)

    async def _read(self, path: str) -> dict | None:
        token = self._token
        response = await self._get(path, token)
        if response.status_code == 403 and self._approle is not None:
            async with self._login_lock:
                if self._token == token:  # nobody else has logged in again meanwhile
                    self._token = await self._login()
            response = await self._get(path, self._token)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise SecretError(f"secret {path}: status {response.status_code}")
        try:
            data = response.json()["data"]["data"]
        except (ValueError, KeyError, TypeError):
            data = None
        if not isinstance(data, dict):
            raise SecretError(f"secret {path}: malformed response")
        return data

    async def _get(self, path: str, token: str) -> httpx.Response:
        try:
            return await self._client.get(
                f"{self._addr}/v1/{self._mount}/data/{path}",
                headers={"X-Vault-Token": token},
            )
        except httpx.HTTPError as exc:
            raise SecretError(f"secret {path}: request failed ({type(exc).__name__})") from None

    async def _login(self) -> str:
        role_id, secret_id = self._approle
        try:
            response = await self._client.post(
                f"{self._addr}/v1/auth/approle/login",
                json={"role_id": role_id, "secret_id": secret_id},
            )
        except httpx.HTTPError as exc:
            raise SecretError(f"approle login: request failed ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise SecretError(f"approle login: status {response.status_code}")
        try:
            token = response.json()["auth"]["client_token"]
        except (ValueError, KeyError, TypeError):
            token = None
        if not isinstance(token, str) or not token:
            raise SecretError("approle login: malformed response")
        return token


class LazyOpenBao:
    """SecretStore that logs in on first use, inside the server's event loop."""

    def __init__(self, addr: str, role_id: str, secret_id: str, *, prefix: str = DEFAULT_PREFIX,
                 mount: str = DEFAULT_MOUNT):
        self._args = (addr, role_id, secret_id)
        self._kwargs = {"prefix": prefix, "mount": mount}
        self._store: OpenBaoStore | None = None
        self._lock = asyncio.Lock()

    async def _get(self) -> OpenBaoStore:
        async with self._lock:
            if self._store is None:
                self._store = await OpenBaoStore.from_approle(*self._args, **self._kwargs)
            return self._store

    async def agent_endpoint(self, agent: str) -> AgentEndpoint:
        return await (await self._get()).agent_endpoint(agent)

    async def totp_secret(self, username: str) -> str | None:
        return await (await self._get()).totp_secret(username)

    async def twilio_credentials(self) -> TwilioCredentials:
        return await (await self._get()).twilio_credentials()

    async def elevenlabs(self) -> ElevenLabsCredentials:
        return await (await self._get()).elevenlabs()

    async def meet(self) -> MeetCredentials:
        return await (await self._get()).meet()

    async def meet_mailbox(self) -> MailboxCredentials:
        return await (await self._get()).meet_mailbox()

    def __repr__(self) -> str:
        return "LazyOpenBao(...)"
