"""Сценарий запрашивает решение PDP перед сменой состояния карточки."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from psycopg import Error as DatabaseError

from actions.contracts import BUSINESS_RULE_CODES

from app import cards, guardrail_client
from app.cards import Card
from app.permissions import Allowlist
from core import action_channel, attempts, config, demo, policy_client
from domain.actions import PolicyDecision, TARIFF_REFUSALS


if TYPE_CHECKING:
    from app.sessions import Session


async def _policy_transition(path: str, payload: dict, deadline: float) -> PolicyDecision:
    result = PolicyDecision(False, "pdp_unavailable")
    for _ in range(config.PDP_REQUEST_ATTEMPTS):
        now = asyncio.get_running_loop().time()
        if now >= deadline:
            break
        try:
            async with asyncio.timeout_at(min(deadline, now + config.PDP_REQUEST_TIMEOUT_SEC)):
                result = await policy_client.request(path, payload)
        except TimeoutError:
            continue
        if result.reason != "pdp_unavailable":
            return result
    return result


class Pep:
    def __init__(self, session_id: str, generation: int = 0) -> None:
        self.generation = generation
        self.session_id = session_id
        self.subject: dict | None = None

    async def open(self, allowlist: Allowlist) -> PolicyDecision:
        subject = {"sub": allowlist.sub, "role": allowlist.role, "scopes": sorted(set(allowlist.scopes))}
        if self.subject is not None:
            return PolicyDecision(self.subject == subject, "" if self.subject == subject else "subject_changed")
        decision = await policy_client.request("/session", {"session_id": self.session_id, "subject": subject,
                                                           "generation": self.generation})
        if decision.allowed:
            self.subject = subject
        return decision

    async def prepare(self, card: Card, guard_ok: bool) -> PolicyDecision:
        return await self._request("/authorize", "Prepare", card, guard_ok)

    async def confirm(self, card: Card, guard_ok: bool) -> PolicyDecision:
        return await self._request("/confirm", "ConfirmCard", card, guard_ok)

    async def execute(self, card: Card, guard_ok: bool, *, retry_unsubmitted: bool = False,
                      retry_ref: str | None = None) -> PolicyDecision:
        return await self._request("/authorize", "Execute", card, guard_ok,
                                   retry_unsubmitted=retry_unsubmitted, retry_ref=retry_ref)

    async def dispatch(self, card: Card, grant: str, key: str, trace: str,
                       send: Callable[[dict], Awaitable[dict]]) -> dict:
        """Получить допуск к одной отправке. После неё обрыв оставляет неопределённый итог."""
        attempt = secrets.token_hex(16)
        binding = {"grant": grant, "sub": card.sub, "session_id": self.session_id,
                   "generation": self.generation, "attempt_id": attempt}
        operation = {**binding, "action": card.action, "details": card.details,
                     "pending_id": card.pending_id, "idempotency_key": key}
        clock = asyncio.get_running_loop().time
        deadline = clock() + config.ACTION_EXECUTION_TIMEOUT_SEC
        status = "not_started"
        try:
            claim = await _policy_transition("/claim", operation, deadline)
            if not claim.allowed:
                if claim.reason != "pdp_unavailable":
                    status = None
                return {"error": "denied", "reason": claim.reason}
            start = await _policy_transition("/start", operation, deadline)
            if not start.allowed:
                return {"error": "denied", "reason": start.reason}
            if start.expires_at is None or time.time() >= start.expires_at:
                return {"error": "denied", "reason": "confirmation_expired"}
            try:
                attempts.register(attempt, self.generation, self.session_id, card.sub, card.pending_id,
                                  card.action, card.details, key, trace, start.expires_at)
            except (DatabaseError, demo.UnsafeDatabase):
                return {"error": "denied", "reason": "pdp_unavailable"}
            if clock() >= deadline or time.time() >= start.expires_at:
                return {"error": "denied", "reason": "confirmation_expired"}
            args = {"action": card.action, "pending_id": card.pending_id,
                    "details_json": json.dumps(card.details, ensure_ascii=False), "idempotency_key": key}
            with action_channel.current.set(action_channel.Channel(self.generation, attempt)):
                status = "uncertain"
                async with asyncio.timeout_at(min(deadline, clock() + config.ACTION_WRITE_TIMEOUT_SEC)):
                    result = await send(args)
            outcome = result.get("outcome")
            if outcome in {"executed", "duplicate", "updated", "toggled"}:
                status = "committed"
            elif result.get("reason") in {"guardrail_degraded", "guardrail_unsafe", "confirmation_expired"}:
                status = "not_started"
            elif (outcome in BUSINESS_RULE_CODES or outcome in TARIFF_REFUSALS
                  or outcome in {"unknown_service", "idempotency_conflict"}
                  or result.get("error") in {"bad_arguments", "unknown_service", "bad_phone", "bad_email"}):
                status = "failed"
            return result
        except TimeoutError:
            return {"error": "tool_failed"}
        finally:
            if status is not None:
                await _policy_transition("/finish", {**binding, "status": status}, deadline)

    async def status(self, card: Card) -> PolicyDecision:
        return await self._request("/status", "Status", card, True)

    async def _request(self, path: str, stage: str, card: Card, guard_ok: bool, *,
                       retry_unsubmitted: bool = False, retry_ref: str | None = None) -> PolicyDecision:
        payload = {"sub": card.sub, "action": card.action, "pending_id": card.pending_id,
                   "details": card.details if guard_ok else {}, "guard_ok": guard_ok}
        if retry_unsubmitted:
            payload["retry_unsubmitted"] = True
        if retry_ref is not None:
            payload["retry_ref"] = retry_ref
        if stage == "Prepare":
            if card.expires_at is None:
                return PolicyDecision(False, "confirmation_expired")
            payload["expires_at"] = card.expires_at.timestamp()
        return await policy_client.request(path, {"session_id": self.session_id, "action": stage,
                                                 "generation": self.generation, "input": payload})


class SessionPreparation:
    """Подготовка по контракту учебного клиента, включая контроль до сохранения."""

    def __init__(self, session: Session):
        self.session = session

    async def prepare(self, card: Card) -> PolicyDecision:
        session = self.session
        if card.session_id != session.session_id or card.sub != session.user.sub:
            return PolicyDecision(False, "subject_mismatch")
        guard = await guardrail_client.check_text(session, (card.details, card.view), mode="output")
        decision = await session.pep.open(await session.refresh_permissions())
        if decision.allowed:
            decision = await session.pep.prepare(card, guard.failure is None)
        if decision.allowed and not guard.failure:
            guard = await guardrail_client.check_text(session, (card.details, card.view), mode="output")
            if not guard.failure:
                try:
                    cards.create(session, card)
                except cards.ConfirmationExpired:
                    return PolicyDecision(False, "confirmation_expired")
        return PolicyDecision(False, guard.failure) if guard.failure else decision
