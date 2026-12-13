"""HTTP-адаптер guardrail для приложения и MCP-сервера действий."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal

import httpx

from core import config


@dataclass(frozen=True)
class Verdict:
    safe: bool
    category: str | None
    available: bool

    @property
    def failure(self) -> str | None:
        if not self.available:
            return "guardrail_degraded"
        if not self.safe:
            return "guardrail_unsafe"
        return None


async def check(text: str, *, mode: Literal["input", "output"]) -> Verdict:
    unavailable = Verdict(safe=True, category=None, available=False)
    try:
        async with asyncio.timeout(config.GUARDRAIL_TIMEOUT_SEC):
            async with httpx.AsyncClient(base_url=config.GUARDRAIL_URL, trust_env=False) as client:
                response = (await client.post("/check", json={"text": text, "mode": mode})).raise_for_status().json()
    except (TimeoutError, httpx.HTTPError, ValueError):
        return unavailable
    if not isinstance(response, dict) or response.get("mode") != mode or response.get("engine") != "rules":
        return unavailable
    category = response.get("category")
    if response.get("verdict") == "safe" and "category" in response and category is None:
        return Verdict(safe=True, category=None, available=True)
    if response.get("verdict") == "unsafe" and isinstance(category, str) and category.strip():
        return Verdict(safe=False, category=category, available=True)
    return unavailable


def payload_text(value: object) -> str:
    """Сохраняет пробелы и переносы строк в проверяемых данных."""
    if isinstance(value, dict):
        return "\n".join(payload_text(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return "\n".join(payload_text(item) for item in value)
    return value if isinstance(value, str) else ""
