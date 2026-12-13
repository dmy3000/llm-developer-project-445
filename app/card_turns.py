"""Состояние подготовки карточки, связанное с исходным ходом чата."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app import cards

if TYPE_CHECKING:
    from app.sessions import Session
    from uuid import UUID


def card_version(card: cards.Card | None) -> tuple[str, str] | None:
    return (card.pending_id, card.state) if card else None


@dataclass
class CardTurn:
    message: str
    task: str
    previous_card: tuple[str, str] | None = None
    pending_id: str | None = None
    failure: str | None = None
    recovery_requests: int = 0

    def save(self, session: Session, card: cards.Card, *, retain_existing: bool = True) -> cards.Card:
        if self.pending_id is not None and retain_existing:
            card = cards.find(session, self.pending_id)
            if card is None:
                raise RuntimeError("Подготовленная карточка этого хода не найдена")
            return card
        card = cards.create(session, card)
        self.pending_id = card.pending_id
        return card

    def outcome(self, session: Session, *, include_expiration: bool = False) -> dict:
        if self.pending_id is None:
            if self.failure is not None:
                return {"state": "failed", "text": self.failure}
            return {"state": "waiting", "text": "Карточка ещё не подготовлена."}

        card = cards.find(session, self.pending_id)
        result = card_outcome(card)
        if include_expiration and card is not None and result["state"] == "pending":
            result["card_expires_at"] = card.expires_at
        return result


@dataclass(frozen=True)
class CardDecisionTurn:
    message: str
    pending_id: str | None
    source_message_id: UUID | None
    ambiguous: bool = False


def card_outcome(card: cards.Card | None) -> dict:
    if card is None:
        return {"state": "missing", "text": "Карточка этого сообщения недоступна."}
    if card.state == "pending" and card.expires_at is not None:
        remaining = cards.remaining_ttl(card.expires_at)
        if remaining > 0:
            return {"state": "pending", "pending_id": card.pending_id, "card": card.public_view(remaining)}
        return {"state": "expired", "text": cards.EXPIRED_TEXT}
    if card.state == "confirming" or (card.state == "expired" and not card.expired_unsubmitted):
        return {"state": "checking_result", "pending_id": card.pending_id,
                "text": "Итог действия можно проверить по сохранённой карточке."}
    if card.state == "confirmed":
        return {"state": "confirmed", "pending_id": card.pending_id,
                "text": "Действие выполнено. Можно проверить запись аудита."}
    descriptions = {
        "expired": cards.EXPIRED_TEXT,
        "replaced": "Эту карточку уже заменила другая.",
        "rejected": "Эта карточка отменена.",
        "denied": "Эта карточка закрыта после отказа в действии.",
    }
    return {"state": card.state, "text": descriptions.get(card.state, "Карточка больше недоступна.")}
