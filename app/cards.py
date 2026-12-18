"""Карточки подтверждений: состояние оркестратора, не текст промпта.

ГОТОВЫЙ каркас (контракты) — не меняйте: prepare-инструмент возвращает
карточку, обёртка кладёт её в pending_cards (Postgres); TTL держит база;
ответ классифицирует код (classify_answer), не LLM. С правами решения
о карточке усиливаются политикой Dogwood (Prepare → ConfirmCard →
Execute) через app.pep — каркас остаётся.
"""
from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from core import config, db, demo

YES = ("да", "ага", "давай", "конечно", "подтверждаю", "подтверди", "верно", "угу", "продолжай", "да подтверждаю")
NO = ("нет", "не надо", "отмена", "отменить", "откажись", "не нужно", "стоп", "не подтверждаю")
OPERATOR = ("оператор", "человека", "живой человек", "поддержку", "менеджера", "специалиста",
            "позови оператора", "позовите оператора")
EXPIRED_TEXT = "Срок карточки истёк. Запросите действие заново."


class ConfirmationExpired(RuntimeError):
    """Срок черновика истёк до сохранения."""


def remaining_ttl(expires_at: datetime | None) -> int:
    if expires_at is None:
        return 0
    return max(0, math.ceil((expires_at - datetime.now(timezone.utc)).total_seconds()))


@dataclass
class Card:
    pending_id: str
    action: str
    details: dict
    view: dict
    session_id: str
    sub: str
    state: str = "pending"
    expires_at: datetime | None = None
    expired_unsubmitted: bool = False

    def deadline_passed(self) -> bool:
        return self.expires_at is not None and self.expires_at <= datetime.now(timezone.utc)

    def public_view(self, ttl_sec: int | None = None) -> dict:
        return {**self.view, "action": self.action,
                "ttl_sec": remaining_ttl(self.expires_at) if ttl_sec is None else ttl_sec}


SaveCard = Callable[[Card], Card]


def draft(session, action: str, details: dict, view: dict) -> Card:
    expires = datetime.now(timezone.utc) + timedelta(seconds=config.CARD_TTL_SEC)
    return Card(f"p_{uuid.uuid4().hex}", action, details, view, session.session_id,
                session.user.sub, expires_at=expires)


def create(session, card: Card | str, details: dict | None = None, view: dict | None = None) -> Card:
    """Старый вызов с названием действия создаёт черновик до проверки PEP."""
    if isinstance(card, str):
        if details is None or view is None:
            raise ValueError("Нужны параметры действия и представление карточки")
        return draft(session, card, details, view)
    if card.session_id != session.session_id or card.sub != session.user.sub:
        raise ValueError("Карточка принадлежит другой сессии")
    with db.connect() as conn, conn.cursor() as cur:
        demo.write_lock(cur, session.generation)
        cur.execute(
            "update pending_cards set state = 'replaced'"
            " where session_id = %s and sub = %s and state = 'pending'",
            (card.session_id, card.sub),
        )
        # UPDATE может ждать чужую блокировку. Для допуска нужен текущий час PostgreSQL.
        inserted = cur.execute(
            "insert into pending_cards(pending_id, session_id, sub, action, details, card, expires_at)"
            " select %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::timestamptz"
            " where %s::timestamptz > clock_timestamp() returning pending_id",
            (
                card.pending_id, card.session_id, card.sub, card.action,
                _json(card.details), _json(card.view), card.expires_at, card.expires_at,
            ),
        ).fetchone()
        if inserted is None:
            raise ConfirmationExpired(EXPIRED_TEXT)
        conn.commit()
    session.pending_card = card
    session.text_pending_id = card.pending_id
    return card


def active(session) -> Card | None:
    """Живая карточка сессии (созданная этим или предыдущим ходом)."""
    card = find(session)
    session.pending_card = card if card is not None and card.state == "pending" else None
    return session.pending_card


def find(session, pending_id: str | None = None) -> Card | None:
    """Найти конкретную карточку или последнюю карточку текущей сессии."""
    row = db.fetchone(
        "select pending_id, action, details, card, sub, expires_at,"
        " (state = 'expired_unsubmitted' or (state = 'pending' and expires_at <= now())) as expired_unsubmitted,"
        " state"
        " from pending_cards where session_id = %s and sub = %s and (%s::text is null or pending_id = %s)"
        " order by created_at desc limit 1",
        (session.session_id, session.user.sub, pending_id, pending_id),
    )
    if row is None:
        return None
    expired_unsubmitted = row["expired_unsubmitted"]
    return Card(
        pending_id=row["pending_id"], action=row["action"],
        details=row["details"], view=row["card"],
        session_id=session.session_id, sub=row["sub"],
        state="expired" if expired_unsubmitted else row["state"], expires_at=row["expires_at"],
        expired_unsubmitted=expired_unsubmitted,
    )


def settle(session, card: Card, state: str, *, recovered: bool = False) -> None:
    """Обновить карточку. Старую expired можно закрыть только по сохранённому итогу."""
    eligible = ["pending", "confirming"]
    if recovered:
        eligible.extend(("expired", "denied"))
    stored_state = "expired_unsubmitted" if state == "expired" else state
    db.execute("update pending_cards set state = %s where pending_id = %s and session_id = %s"
               " and sub = %s and state = any(%s)",
               (stored_state, card.pending_id, session.session_id, session.user.sub, eligible))
    card.state = state
    card.expired_unsubmitted = state == "expired"
    if session.pending_card is not None and session.pending_card.pending_id == card.pending_id:
        session.pending_card = None


def classify_answer(text: str) -> str:
    """Ответ на карточку: yes / no / operator / topic (детерминированный код)."""
    lowered = " ".join(re.findall(r"\w+", text.casefold()))
    if lowered in NO:
        return "no"
    if lowered in YES:
        return "yes"
    if lowered in OPERATOR:
        return "operator"
    return "topic"  # смена темы: обслуживаем, карточка живёт


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False)
