"""Переключение одного запроса Chat Completions без повтора инструментов."""
from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TypeVar

from openai import APIConnectionError, APIStatusError, AsyncOpenAI

from core import config

T = TypeVar("T")


@dataclass
class Provider:
    name: str
    model: str
    client: AsyncOpenAI
    price: float
    blocked_until: float = 0


@dataclass(frozen=True)
class Attempt:
    provider: str
    model: str
    price: float
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    outcome: str


_attempts: ContextVar[list[Attempt] | None] = ContextVar("llm_attempts", default=None)


@contextmanager
def meter():
    attempts = []
    token = _attempts.set(attempts)
    try:
        yield attempts
    finally:
        _attempts.reset(token)


class Pool:
    """Узкий адаптер для используемого в проекте Chat Completions API."""

    def __init__(self, primary: Provider, secondary: Provider, cooldown: float):
        self.providers = (primary, secondary)
        self.cooldown = cooldown
        self.base_url = primary.client.base_url
        self.chat = SimpleNamespace(completions=self)

    async def close(self):
        for provider in self.providers:
            await provider.client.close()

    async def create(self, **params):
        async def send(provider):
            return await provider.client.chat.completions.create(**{**params, "model": provider.model})

        return await self.call(send)

    async def call(self, fn: Callable[[Provider], Awaitable[T]]) -> T:
        last_error = None
        for provider in self.providers:
            started = time.monotonic()
            if started < provider.blocked_until:
                continue
            response = None
            outcome = "error"
            try:
                response = await fn(provider)
                outcome = "ok"
                return response
            except (APIStatusError, APIConnectionError, TimeoutError) as exc:
                if isinstance(exc, APIStatusError):
                    outcome = f"http_{exc.status_code}"
                    if exc.status_code != 429 and not 500 <= exc.status_code <= 599:
                        raise
                else:
                    outcome = "connection_error"
                provider.blocked_until = time.monotonic() + self.cooldown
                last_error = exc
            finally:
                if (attempts := _attempts.get()) is not None:
                    usage = getattr(response, "usage", None)
                    attempts.append(Attempt(
                        provider.name, provider.model, provider.price,
                        getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None),
                        round((time.monotonic() - started) * 1000), outcome,
                    ))
        if last_error is not None:
            raise last_error
        raise RuntimeError("Оба провайдера модели временно недоступны")


def build_pool(primary: AsyncOpenAI, model: str) -> Pool:
    secondary = config.model_client(config.LLM_SECONDARY_BASE_URL, config.LLM_SECONDARY_API_KEY)
    return Pool(Provider("primary", model, primary, config.LLM_PRICE_RUB_PER_1M),
                Provider("secondary", config.LLM_SECONDARY_MODEL or model, secondary,
                         config.LLM_SECONDARY_PRICE_RUB_PER_1M), config.LLM_FAILOVER_COOLDOWN_SEC)
