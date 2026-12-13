"""Подготовка обращения и восстановление результата хода чата."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID

from app import audit, cards, guardrail_client, idempotency
from domain.actions import TicketRequest

if TYPE_CHECKING:
    from app.sessions import Session

SendTicket = Callable[[TicketRequest], Awaitable[dict]]
SubmitTicket = Callable[[dict], Awaitable[dict]]
PENDING_TEXT = "Номер обращения пока не получен. Повторите отправку, чтобы узнать результат."


@dataclass
class TicketTurn:
    request: TicketRequest
    ticket_id: str | None = None
    rejected: bool = False
    closed_card_id: str | None = None
    attempted: bool = False
    guard_failure: str | None = None

    def outcome(self) -> dict:
        if self.ticket_id:
            return {"state": "completed", "ticket_id": self.ticket_id, "closed_card_id": self.closed_card_id,
                    "text": f"Передал обращение оператору. Номер {self.ticket_id}."}
        if self.guard_failure:
            return {"state": "pending" if not self.rejected else "rejected",
                    "text": guardrail_client.failure_text(self.guard_failure)}
        if self.rejected:
            return {"state": "rejected", "text": "Передать обращение оператору не удалось."}
        return {"state": "pending", "text": PENDING_TEXT}


async def execute(session: Session, turn: TicketTurn, send: SendTicket) -> dict:
    key = turn.request.key
    recovered = bool(turn.ticket_id)
    saved = None
    if not turn.ticket_id and not turn.rejected:
        if turn.attempted:
            try:
                saved = await idempotency.read_result(key, session.user.sub, "create_ticket")
            except idempotency.ReceiptUnavailable:
                await audit.record(session, "create_ticket", "error", key=key, detail="receipt_unavailable")
                return {"error": "ticket_pending", "retryable": True}
        recovered = saved is not None
        turn.attempted = True
        try:
            result = saved.result if saved is not None else await send(turn.request)
        except (Exception, asyncio.CancelledError):
            await audit.record(session, "create_ticket", "error", key=key, detail="result_unknown")
            raise
        failure = result.get("error")
        turn.guard_failure = failure if failure in ("guardrail_unsafe", "guardrail_degraded") else None
        if turn.guard_failure:
            turn.rejected = failure == "guardrail_unsafe"
            return {"error": failure, "retryable": not turn.rejected}
        ticket_id = result.get("ticket_id")
        if isinstance(ticket_id, str) and ticket_id:
            turn.ticket_id = ticket_id
        elif result.get("outcome") == "idempotency_conflict" or result.get("error") == "bad_ticket":
            turn.rejected = True
            await audit.record(session, "create_ticket", "rejected_by_contract", key=key,
                               detail="ticket_rejected")
        else:
            await audit.record(session, "create_ticket", "error", key=key, detail="result_unknown")

    if turn.ticket_id and turn.request.pending_id is not None and turn.closed_card_id is None:
        card = cards.find(session, turn.request.pending_id)
        if card is not None and card.state == "pending":
            cards.settle(session, card, "rejected")
            turn.closed_card_id = card.pending_id

    if turn.ticket_id:
        await audit.committed(session, "create_ticket", key, receipt=saved)
        if recovered:
            await audit.record(session, "create_ticket", "duplicate_suppressed", key=key)
        return {"ticket_id": turn.ticket_id, "status": "open"}
    return {"error": "ticket_failed" if turn.rejected else "ticket_pending", "retryable": not turn.rejected}


@dataclass
class TicketSubmission:
    session: Session
    message_id: UUID | None
    message: str
    send: SendTicket
    direct: bool = False
    turn: TicketTurn | None = field(default=None, init=False)

    async def __call__(self, args: dict) -> dict:
        if self.turn is None:
            session = self.session
            subject, note = args.get("subject"), args.get("note")
            card = cards.active(session) if self.direct else None
            if self.direct:
                subject = "Запрос оператора"
                note = (f"Абонент просит оператора. Карточка действия: {card.action}." if card
                        else "Абонент просит связаться с оператором.")
            if not all(isinstance(value, str) and value.strip() for value in (subject, note)):
                await audit.record(session, "create_ticket", "rejected_by_contract", detail="bad_ticket")
                return {"error": "bad_ticket"}
            turn_id = f"{session.session_id}:{self.message_id}" if self.message_id is not None else session.trace_id
            request = TicketRequest.for_turn(turn_id, self.message, subject, note, card.pending_id if card else None)
            self.turn = TicketTurn(request)
            if self.message_id is not None:
                session.ticket_turns[self.message_id] = self.turn
        return await execute(self.session, self.turn, self.send)
