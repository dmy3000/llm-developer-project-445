"""Сценарий запрашивает решение PDP перед сменой состояния карточки."""
from __future__ import annotations

from typing import TYPE_CHECKING

from app import cards, guardrail_client
from app.cards import Card
from app.permissions import Allowlist
from core import policy_client
from domain.actions import PolicyDecision


if TYPE_CHECKING:
    from app.sessions import Session


class Pep:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.subject: dict | None = None

    async def open(self, allowlist: Allowlist) -> PolicyDecision:
        subject = {"sub": allowlist.sub, "role": allowlist.role, "scopes": sorted(set(allowlist.scopes))}
        if self.subject is not None:
            return PolicyDecision(self.subject == subject, "" if self.subject == subject else "subject_changed")
        decision = await policy_client.request("/session", {"session_id": self.session_id, "subject": subject})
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
        return await policy_client.request(path, {"session_id": self.session_id, "action": stage, "input": payload})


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
