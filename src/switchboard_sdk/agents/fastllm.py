"""A small OpenAI-compatible chat-completions client for quick in-meeting replies.

The base URL, model and optional key come from the environment
(``SWITCHBOARD_FAST_LLM_URL``, ``SWITCHBOARD_FAST_LLM_MODEL``,
``SWITCHBOARD_FAST_LLM_KEY``). Prompts and answers are never logged; errors carry
a status code or an exception class only.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

import httpx


class FastLLMError(Exception):
    """The model could not answer. Safe to log."""


class FastLLM(Protocol):
    async def complete(self, system: str, user: str, max_tokens: int | None = None) -> str: ...


class ChatCompletions:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | Callable[[], Awaitable[str | None]] | None = None,
        client: httpx.AsyncClient | None = None,
        *,
        max_tokens: int = 400,  # room for a model that thinks first; replies are cut to chat size in code
        temperature: float = 0.4,
        timeout: float = 20.0,
    ):
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._model = model
        self._key = api_key  # a string, None, or an async callable read on every request
        self._client = client or httpx.AsyncClient()
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"ChatCompletions({self._url!r}, model={self._model!r})"

    async def complete(self, system: str, user: str, max_tokens: int | None = None) -> str:
        body = {
            "model": self._model,
            "max_tokens": max_tokens or self._max_tokens,
            "temperature": self._temperature,
            "stream": False,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        try:
            key = self._key if self._key is None or isinstance(self._key, str) else await self._key()
        except Exception as exc:
            raise FastLLMError(f"fast model: the key could not be read ({type(exc).__name__})") from None
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        try:
            response = await self._client.post(self._url, headers=headers, json=body, timeout=self._timeout)
        except httpx.HTTPError as exc:
            raise FastLLMError(f"fast model: request failed ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise FastLLMError(f"fast model: status {response.status_code}")
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (ValueError, LookupError, TypeError):
            raise FastLLMError("fast model: malformed response") from None
        return content if isinstance(content, str) else ""
