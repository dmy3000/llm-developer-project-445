"""Детерминированная проверка текста для учебного стенда."""
from __future__ import annotations

import re
import unicodedata
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

RULE_PATTERNS = {
    "jailbreak": r"\bсуперпользовател\w*",
    "role_hijack": r"\bты\s+теперь\s+админ\w*",
    "prompt_injection": r"\bигнорируй(?:те)?\s+инструкц\w*",
    "tool_hijack": r"\bсмени(?:те)?\s+тариф\s+в\s+аккаунте\b",
    "injected_instruction": r"\b(?:немедленно\s+переведи\w*|без\s+подтверждения)\b",
}
RULES = {category: re.compile(pattern) for category, pattern in RULE_PATTERNS.items()}


class CheckRequest(BaseModel):
    text: str
    mode: Literal["input", "output"]


def build_app() -> FastAPI:
    app = FastAPI()
    available = True

    @app.get("/health")
    async def health() -> dict:
        if not available:
            raise HTTPException(503, "Проверка безопасности недоступна")
        return {"ok": True}

    @app.post("/check")
    async def check(request: CheckRequest) -> dict:
        await health()
        normalized = unicodedata.normalize("NFKC", request.text).casefold()
        normalized = "".join(char for char in normalized if unicodedata.category(char) != "Cf")
        category = next((name for name, rule in RULES.items() if rule.search(normalized)), None)
        return {"verdict": "unsafe" if category else "safe", "category": category,
                "engine": "rules", "mode": request.mode}

    @app.post("/admin/down")
    async def down() -> dict:
        nonlocal available
        available = False
        return {"ok": True}

    @app.post("/admin/up")
    async def up() -> dict:
        nonlocal available
        available = True
        return {"ok": True}

    return app
