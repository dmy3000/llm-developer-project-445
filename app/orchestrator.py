"""Оркестратор хода: план → гейт → доменные агенты → редактор → SSE.

Ход — один запрос абонента; оркестратор управляет запуском агентов и
собирает события хода для фронтенда.

"""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial

from actions.contracts import BUSINESS_RULE_CODES, PREPARE_ACTIONS
from app import audit, billing_read, card_turns, cards, editor, guardrail_client, idempotency, llm, planner
from app import permissions, ticket_turns, workers
from app.sessions import Session
from app.wrap import call_mcp
from domain.actions import TARIFF_REFUSALS, TicketRequest
from domain.billing_intent import billing_intent

Emit = Callable[[dict], Awaitable[None]]
DUPLICATE_TEXT = "Эта операция уже исполнена — повтор не выполнялся."
UNKNOWN_RESULT_TEXT = "Не удалось подтвердить результат. Попробуйте подтвердить эту карточку ещё раз."


@asynccontextmanager
async def _guarded_turn(session: Session):
    async with session.turn_lock:
        session.guard_state = guardrail_client.GuardState()
        try:
            yield
        finally:
            session.guard_state = None


def _decision(text: str, outcome: str, *, pending: bool = False) -> dict:
    return {"text": text, "outcome": outcome, "pending": pending}


def _unknown_result(*, reconcile_only: bool = False) -> dict:
    if reconcile_only:
        return {**_decision("Результат ещё не подтверждён. Проверьте его позже.", "unavailable", pending=True),
                "reconcile_only": True}
    return _decision(UNKNOWN_RESULT_TEXT, "unavailable", pending=True)


async def _expire_card(session: Session, card: cards.Card, key: str) -> dict:
    cards.settle(session, card, "expired")
    await audit.record(session, card.action, "expired", key=key)
    return _decision(cards.EXPIRED_TEXT, "expired")


async def _reconcile_expired_confirmation(session: Session, card: cards.Card, key: str) -> dict:
    status = await session.pep.status(card)
    if status.allowed and status.reason == "not_started":
        return await _expire_card(session, card, key)
    return _unknown_result(reconcile_only=True)


def _confirm_saved_card(session: Session, card: cards.Card) -> None:
    if card.state in {"expired", "denied"}:
        cards.settle(session, card, "confirmed", recovered=True)
    elif card.state != "confirmed":
        cards.settle(session, card, "confirmed")


async def _duplicate(session: Session, card: cards.Card, key: str, receipt: idempotency.Receipt | None = None) -> dict:
    _confirm_saved_card(session, card)
    audit_state = await audit.committed(session, card.action, key, receipt=receipt, details=card.details)
    await audit.record(session, card.action, "duplicate_suppressed", key=key)
    return {**_decision(DUPLICATE_TEXT, "duplicate"), "audit_state": audit_state}


async def _business_refusal(session: Session, card: cards.Card, key: str, outcome: str) -> dict:
    if card.state != "denied":
        if card.state == "expired":
            cards.settle(session, card, "denied", recovered=True)
        else:
            cards.settle(session, card, "denied")
        audit_outcome = "server_limit" if outcome == "daily_limit" else "rejected_by_contract"
        await audit.record(session, card.action, audit_outcome, key=key, detail=outcome)
    text = {
        "daily_limit": "Достигнут дневной лимит смены тарифа.",
        "stale_terms": "Условия смены тарифа изменились. Запросите новую карточку и подтвердите актуальные условия.",
    }.get(outcome, "Условия изменились. Запросите действие заново.")
    return _decision(text, outcome)


async def _saved_decision(session: Session, card: cards.Card, key: str, *, recovery: bool = False) -> dict | None:
    try:
        saved = await idempotency.read_result(key, session.user.sub, card.action)
    except idempotency.ReceiptUnavailable:
        await audit.record(session, card.action, "error", key=key, detail="receipt_unavailable")
        return _unknown_result(reconcile_only=card.state == "expired" or card.deadline_passed())
    if saved is None:
        return None
    if saved.succeeded:
        if recovery:
            _confirm_saved_card(session, card)
            audit_state = await audit.committed(session, card.action, key, receipt=saved, details=card.details)
            return {**_decision("Действие выполнено.", "duplicate"), "audit_state": audit_state}
        return await _duplicate(session, card, key, saved)
    if card.action == "tariff_change" and saved.result.get("outcome") in TARIFF_REFUSALS:
        return await _business_refusal(session, card, key, saved.result["outcome"])
    return _unknown_result(reconcile_only=True)


async def _guarded_card_refusal(session: Session, card: cards.Card, key: str, failure: str,
                                category: object = None) -> dict:
    await audit.record_guard(session, card.action, failure, key=key, detail="confirmation", category=category)
    if card.state == "confirming":
        return {**_unknown_result(reconcile_only=True), "text": guardrail_client.failure_text(failure)}
    if failure == "guardrail_unsafe":
        cards.settle(session, card, "denied")
        return _decision(guardrail_client.UNSAFE_TEXT, failure)
    return {**_decision(guardrail_client.DEGRADED_TEXT, failure, pending=True), "state": "not_submitted"}


async def _unbound_answer(session: Session, card: cards.Card, failure: str | None) -> dict:
    """У предыдущей карточки можно сверить итог, но нельзя начать или повторить запись."""
    key = f"{card.action}:{card.pending_id}"
    if card.state == "confirming":
        saved = await _saved_decision(session, card, key)
        if saved is not None and not saved["pending"]:
            return saved
        return _unknown_result(reconcile_only=True)
    if failure:
        return await _guarded_card_refusal(session, card, key, failure)
    await audit.record(session, card.action, "rejected_by_contract", detail="ambiguous_card")
    text = "Изменение не отправлено. Проверьте условия и выберите кнопку на нужной карточке."
    return {**_decision(text, "ambiguous_card", pending=True), "state": "not_submitted"}


async def _apply_card(session: Session, card: cards.Card | None, answer: str, *,
                      retry_ref: str | None = None, input_failure: str | None = None) -> dict:
    if card is None:
        await audit.record(session, "card_decision", "rejected_by_contract", detail="card_not_found")
        return _decision("Карточка не найдена или истекла.", "not_found")
    key = f"{card.action}:{card.pending_id}"
    if retry_ref is not None and (answer != "yes" or card.state == "pending"):
        return _unknown_result(reconcile_only=True)
    if card.state == "confirmed" and answer == "yes":
        return await _duplicate(session, card, key)
    if card.state == "expired":
        if card.expired_unsubmitted:
            return await _expire_card(session, card, key)
        if answer == "no":
            return _unknown_result(reconcile_only=True)
    check_receipt = card.state in {"confirming", "expired"} or (
        card.state == "denied" and card.action == "tariff_change"
    )
    if answer == "yes" and check_receipt:
        saved = await _saved_decision(session, card, key)
        if saved is not None:
            return saved
        if card.state == "expired":
            # У старых expired нет признака, успело ли действие уйти в бизнес-систему.
            return _unknown_result(reconcile_only=True)
        if card.state == "confirming" and card.deadline_passed():
            return await _reconcile_expired_confirmation(session, card, key)

    if card.state not in {"pending", "confirming"}:
        await audit.record(session, card.action, "rejected_by_contract", key=key, detail="card_closed")
        if card.state == "confirmed":
            return {**_decision("Действие уже выполнено.", "confirmed"), "state": "confirmed"}
        return _decision("Карточка уже закрыта.", card.state)
    if answer == "no":
        if card.state == "confirming":
            await audit.record(session, card.action, "rejected_by_contract", key=key, detail="awaiting_result")
            return _decision("Подтверждение уже отправлено. Повторите его, чтобы узнать результат.",
                             "awaiting_result", pending=True)
        cards.settle(session, card, "rejected")
        await audit.record(session, card.action, "rejected_by_user", key=key)
        return _decision("Отменяю действие.", "rejected")

    allowlist = await session.refresh_permissions()
    if allowlist.role != "client" or not allowlist.write_ops:
        return await _deny_card(session, card, key, "no_write_permission")
    guard = await guardrail_client.check_text(session, (card.details, card.view), mode="output")
    failure = input_failure or guard.failure
    guard_ok = failure is None
    decision = await session.pep.open(allowlist)
    if decision.allowed:
        decision = await session.pep.confirm(card, guard_ok)
    if failure:
        return await _guarded_card_refusal(session, card, key, failure, guard.category)
    if decision.allowed:
        if retry_ref is not None:
            decision = await session.pep.execute(card, guard_ok, retry_ref=retry_ref)
            if decision.reason == "pdp_unavailable":
                await audit.record(session, card.action, "error", key=key, detail="retry_authorize_unknown")
                return _unknown_result()
        elif card.state == "confirming" and card.action == "service_toggle":
            # Сохраняем контракт повтора услуги после подтверждённого отсутствия отправки.
            decision = await session.pep.execute(card, guard_ok, retry_unsubmitted=True)
        else:
            decision = await session.pep.execute(card, guard_ok)
    if not decision.allowed or not decision.grant:
        return await _deny_card(session, card, key, decision.reason or "permission_missing")
    if card.state == "pending":
        cards.settle(session, card, "confirming")

    try:
        result = await call_mcp(session, "execute_action", {
            "action": card.action, "pending_id": card.pending_id, "policy_grant": decision.grant,
            "policy_session_id": session.session_id,
            "details_json": json.dumps(card.details, ensure_ascii=False), "idempotency_key": key,
        })
    except (Exception, asyncio.CancelledError):
        await audit.record(session, card.action, "error", key=key, detail="result_unknown")
        raise
    if result.get("outcome") == "duplicate":
        return await _duplicate(session, card, key)
    if result.get("error") == "denied":
        reason = result["reason"]
        if reason in {"guardrail_degraded", "guardrail_unsafe"}:
            return await _guarded_card_refusal(session, card, key, reason, result.get("category"))
        denial = await _deny_card(session, card, key, reason)
        if retry_ref is not None and denial["pending"]:
            return _unknown_result(reconcile_only=True)
        return denial
    outcome = result.get("outcome")
    if outcome in idempotency.SUCCESS_OUTCOMES:
        cards.settle(session, card, "confirmed")
        audit_state = await audit.committed(session, card.action, key, details=card.details)
        if card.action == "tariff_change":
            text = f"Готово. Текущий тариф — «{card.details['tariff']}»."
        elif card.action == "service_toggle":
            state = "подключена" if card.details["enabled"] else "отключена"
            text = f"Готово. Услуга «{card.details['service']}» {state}."
        else:
            text = "Готово. Контакты обновлены."
        return {**_decision(text, outcome), "audit_state": audit_state}
    if outcome in BUSINESS_RULE_CODES or outcome in TARIFF_REFUSALS | {"unknown_service", "idempotency_conflict"}:
        return await _business_refusal(session, card, key, outcome)
    await audit.record(session, card.action, "error", key=key, detail="result_unknown")
    return _unknown_result(reconcile_only=retry_ref is not None or card.deadline_passed())


async def _deny_card(session: Session, card: cards.Card, key: str, reason: str) -> dict:
    await audit.record(session, card.action, "denied", key=key, detail=reason)
    if card.state == "confirming":
        if reason == "confirmation_expired" or card.deadline_passed():
            return await _reconcile_expired_confirmation(session, card, key)
        if reason == "retry_confirmation_required":
            return {**_unknown_result(reconcile_only=True), "retry_required": True}
        if reason == "stale_retry":
            return _unknown_result(reconcile_only=True)
        if card.action == "tariff_change":
            status = await session.pep.status(card)
            return _unknown_result(reconcile_only=status.retry_ref is not None)
        if card.action == "service_toggle":
            status = await session.pep.status(card)
            return _unknown_result(reconcile_only=not (status.allowed and status.reason == "not_started"))
        return _unknown_result()
    if reason in {"pdp_unavailable", "permission_used"}:
        return _unknown_result()
    if reason == "confirmation_expired":
        return await _expire_card(session, card, key)
    cards.settle(session, card, "denied")
    if reason == "policy_session_missing":
        return _decision("Сессия разрешений завершена. Откройте новую сессию и запросите карточку заново.", "denied")
    if reason == "session_limit":
        return _decision("В этой сессии достигнут лимит смен тарифа.", "session_limit")
    return _decision("В этой сессии действие недоступно. Запросите новую карточку.", "denied")


async def decide_card(session: Session, pending_id: str, answer: str, *, retry_ref: str | None = None) -> dict:
    async with _guarded_turn(session):
        return await _apply_card(session, cards.find(session, pending_id), answer, retry_ref=retry_ref)


async def execute_pending(session: Session, card: cards.Card) -> str:
    return (await decide_card(session, card.pending_id, "yes"))["text"]


async def _escalate(session: Session) -> str:
    submit = ticket_turns.TicketSubmission(session, None, "Запрос оператора", _ticket_sender(session), direct=True)
    result = await submit({})
    if not result.get("ticket_id"):
        return "Передать обращение оператору не удалось. Попробуйте ещё раз."
    return f"Передал обращение оператору. Номер {result['ticket_id']}."


def _ticket_sender(session: Session) -> ticket_turns.SendTicket:
    async def send(request: TicketRequest) -> dict:
        return await call_mcp(session, "create_ticket", {
            "subject": request.subject, "note": request.note,
        }, ticket_key=request.key)

    return send


def _ticket_event(outcome: dict, *, recoverable: bool = True) -> dict:
    if outcome["state"] == "completed":
        return {"type": "reply", "text": outcome["text"], "sources": [], "closed_card_id": outcome["closed_card_id"]}
    if outcome["state"] == "pending" and not recoverable:
        return {"type": "error", "code": "ticket_failed", "detail": "Номер обращения не получен."}
    code = {"pending": "ticket_pending", "conflict": "ticket_conflict"}.get(outcome["state"], "ticket_failed")
    return {"type": "error", "code": code, "detail": outcome["text"]}


async def _recover_ticket(session: Session, message_id: uuid.UUID, message: str) -> dict:
    turn = session.ticket_turns.get(message_id)
    if turn is None:
        return {"state": "missing", "text": "В этой сессии нет обращения для данного сообщения."}
    if not turn.request.matches_message(message):
        await audit.record(session, "create_ticket", "rejected_by_contract", key=turn.request.key,
                           detail="message_conflict")
        return {"state": "conflict", "text": "Этот ID уже использован для другого сообщения."}
    await ticket_turns.execute(session, turn, _ticket_sender(session))
    return turn.outcome()


async def recover_ticket(session: Session, message_id: uuid.UUID, message: str) -> dict:
    async with _guarded_turn(session):
        return await _recover_ticket(session, message_id, message)


def card_recovery_status(
    session: Session, message_id: uuid.UUID, *,
    include_closed_card_id: bool = False, include_preparation: bool = False,
) -> dict:
    decision = session.card_decisions.get(message_id)
    if decision is not None:
        card = cards.find(session, decision.pending_id) if decision.pending_id is not None else None
        status = card_turns.card_outcome(card)
        if status["state"] == "pending":
            if not decision.ambiguous and message_id in session.processing_messages:
                status = {"state": "processing", "text": "Подтверждение ещё выполняется. Проверьте результат чуть позже."}
            else:
                status = {"state": "not_submitted", "text": "Подтверждение не было отправлено. Проверьте условия карточки."}
        if card is not None and cards.classify_answer(decision.message) == "yes":
            status["pending_id"] = card.pending_id
        if "pending_id" in status and decision.source_message_id is not None:
            status["source_message_id"] = str(decision.source_message_id)
        return status

    turn = session.card_turns.get(message_id)
    if turn is not None and (turn.pending_id is not None or turn.failure is not None):
        status = turn.outcome(session)
        if include_closed_card_id and status["state"] in {"expired", "rejected", "replaced"}:
            status["pending_id"] = turn.pending_id
        return status
    if message_id in session.processing_messages:
        return {"state": "processing", "text": "Ход ещё выполняется. Проверьте статус карточки чуть позже."}
    if turn is None:
        return {"state": "missing", "text": "В этой сессии нет карточки для данного сообщения."}

    latest = cards.find(session)
    if card_turns.card_version(latest) != turn.previous_card:
        return {"state": "superseded", "text": "В чате изменилась карточка. Запросите актуальные условия."}
    if latest is not None and latest.state == "confirming":
        return {"state": "blocked", "text": "Сначала уточните результат предыдущего подтверждения."}
    if include_preparation and turn.recovery_requests:
        return {"state": "processing", "text": "Восстановление карточки ещё выполняется. Проверьте статус чуть позже."}
    return turn.outcome(session)


async def _recover_card_result(session: Session, pending_id: str) -> dict:
    card = cards.find(session, pending_id)
    if card is None:
        return {"state": "missing", "text": "Карточка этого сообщения недоступна."}
    if card.state not in {"confirming", "expired", "confirmed", "denied"}:
        return {"state": card.state, "text": "Проверка результата для этой карточки недоступна."}
    if card.expired_unsubmitted:
        return {"state": "expired", "text": cards.EXPIRED_TEXT}

    key = f"{card.action}:{card.pending_id}"
    if card.state == "confirmed":
        result = {**_decision("Действие выполнено.", "confirmed"),
                  "audit_state": await audit.committed(session, card.action, key, details=card.details)}
    else:
        result = await _saved_decision(session, card, key, recovery=True)
    if result is None and card.state == "confirming":
        confirming = any(
            turn.pending_id == pending_id and cards.classify_answer(turn.message) == "yes"
            for message_id in session.processing_messages
            if (turn := session.card_decisions.get(message_id)) is not None
        )
        if confirming:
            return {"state": "checking_result", "pending_id": pending_id,
                    "text": "Подтверждение ещё выполняется. Проверьте результат чуть позже."}
        if card.deadline_passed():
            result = await _reconcile_expired_confirmation(session, card, key)
        elif card.expires_at is not None:
            status = await session.pep.status(card)
            remaining = cards.remaining_ttl(card.expires_at)
            if status.allowed and status.reason == "not_started" and status.retry_ref and remaining > 0:
                return {"state": "ready_to_confirm", "pending_id": pending_id,
                        "card": card.public_view(remaining), "retry_ref": status.retry_ref,
                        "text": "Предыдущая попытка не была отправлена. Можно подтвердить действие снова."}
    if result is None or result["pending"]:
        return {"state": "checking_result", "pending_id": pending_id,
                "text": "Результат ещё не подтверждён. Проверьте его позже."}
    response = {"state": card.state, "pending_id": pending_id, "outcome": result["outcome"],
                "text": result["text"]}
    if "audit_state" in result:
        response["audit_state"] = result["audit_state"]
        if result["audit_state"] == audit.AuditWrite.UNAVAILABLE:
            response["text"] = "Действие выполнено. Запись аудита пока недоступна. Проверьте результат позже."
    return response


async def recover_card(session: Session, message_id: uuid.UUID) -> dict:
    status = card_recovery_status(session, message_id)
    if status["state"] in {"checking_result", "confirmed"}:
        return await _recover_card_result(session, status["pending_id"])
    if status["state"] != "waiting":
        return status

    turn = session.card_turns[message_id]
    turn.recovery_requests += 1
    try:
        async with _guarded_turn(session):
            # Пока ожидали блокировку, другой шаг мог уже подготовить или заменить карточку.
            status = card_recovery_status(session, message_id)
            if status["state"] in {"checking_result", "confirmed"}:
                return await _recover_card_result(session, status["pending_id"])
            if status["state"] != "waiting":
                return status
            session.text_pending_id = None
            guard = await guardrail_client.check_text(session, turn.message, mode="input")
            if guard.failure:
                await audit.record_guard(session, "card_recover", guard.failure, detail="prepare_retry", category=guard.category)
                if not guard.available:
                    return {"state": "waiting", "text": guardrail_client.DEGRADED_TEXT}
                turn.failure = guardrail_client.UNSAFE_TEXT
                return turn.outcome(session)
            agent = workers.build_workers(session, ("tariff",), save_card=partial(turn.save, session))["tariff"]
            try:
                run = await llm.run_agent(agent, turn.task, trace_id=audit.current_trace() or f"tr_{uuid.uuid4().hex[:12]}")
            except Exception as exc:
                session.note(f"card_recovery_failed:{type(exc).__name__}")
                if turn.pending_id is None:
                    return {"state": "waiting", "text": "Карточка пока недоступна. Попробуйте восстановить её ещё раз."}
            if turn.pending_id is None:
                failure = _preparation_failure(run)
                if failure == "guardrail_degraded":
                    return {"state": "waiting", "text": guardrail_client.DEGRADED_TEXT}
                if failure == "confirmation_expired":
                    turn.failure = cards.EXPIRED_TEXT
                    return {**turn.outcome(session), "code": failure}
                turn.failure = (guardrail_client.UNSAFE_TEXT if failure
                                else "Подготовить карточку не удалось. Запросите актуальные условия.")
            return turn.outcome(session)
    finally:
        turn.recovery_requests -= 1


def _preparation_failure(run: llm.AgentRun | None) -> str | None:
    for call in run["tools"] if run else ():
        if call["name"] in PREPARE_ACTIONS and isinstance(call["output"], dict):
            error = call["output"].get("error")
            if error in ("guardrail_unsafe", "guardrail_degraded", "confirmation_expired"):
                return error
    return None


async def _guarded_reply(session: Session, message: str, event: dict) -> dict:
    if event["type"] != "reply":
        return event
    verdict = await guardrail_client.check_text(session, event, mode="output")
    if not verdict.failure:
        return event
    await audit.record_guard(session, "chat_output", verdict.failure, detail="reply", category=verdict.category)
    if not verdict.available:
        return await billing_read.read_degraded(session, message)
    return {"type": "reply", "text": guardrail_client.UNSAFE_TEXT, "sources": []}


def _render_reply(reply: editor.Reply, facts: list[dict]) -> dict:
    available: dict[str, list[str]] = {}
    for fact in facts:
        if fact["tool"] == "search_kb":
            for source, articles in editor.article_hits(fact["result"]).items():
                available.setdefault(source, []).extend(articles)
    paragraphs = {reply.text: None}
    sources: dict[str, None] = {}
    for rule in reply.rules:
        excerpt = editor.normalize_excerpt(rule.text)
        if any(excerpt in article for article in available.get(rule.source, [])):
            sources[rule.source] = None
            if excerpt not in editor.normalize_excerpt(reply.text):
                paragraphs[excerpt] = None
    return {"type": "reply", "text": "\n\n".join(paragraphs), "sources": list(sources)}


def _card_decision_event(turn: card_turns.CardDecisionTurn, result: dict) -> dict:
    fields = ("state", "outcome", "pending", "reconcile_only", "retry_required", "audit_state")
    data = {field: result[field] for field in fields if field in result}
    data["pending_id"] = turn.pending_id
    if turn.source_message_id is not None:
        data["source_message_id"] = str(turn.source_message_id)
    return {"type": "reply", "text": result["text"], "sources": [], "card_decision": data}


async def run_turn(session: Session, message: str, emit: Emit, *, message_id: uuid.UUID | None = None) -> None:
    async with _guarded_turn(session):
        session.trace_id = audit.current_trace() or f"tr_{uuid.uuid4().hex[:12]}"
        if message_id is not None and message_id in session.ticket_turns:
            await emit(_ticket_event(await _recover_ticket(session, message_id, message)))
            return
        if message_id is not None and (saved_card := session.card_turns.get(message_id)) is not None:
            if saved_card.message != message:
                await emit({"type": "error", "detail": "Этот ID уже использован для другого сообщения."})
            else:
                outcome = saved_card.outcome(session, include_expiration=True)
                if outcome["state"] == "pending" and "card" in outcome:
                    await emit({"type": "card", "pending_id": outcome["pending_id"], "card": outcome["card"],
                                "card_expires_at": outcome["card_expires_at"]})
                else:
                    await emit({"type": "reply", "text": outcome["text"], "sources": []})
            return
        if message_id is not None and (decision_turn := session.card_decisions.get(message_id)) is not None:
            if decision_turn.message != message:
                await emit({"type": "error", "detail": "Этот ID уже использован для другого сообщения."})
            else:
                await emit(_card_decision_event(decision_turn, card_recovery_status(session, message_id)))
            return
        answer = cards.classify_answer(message)
        # Только успешная новая подготовка может заново связать «да» с карточкой.
        previous_target = getattr(session, "text_pending_id", None)
        if answer not in {"yes", "no", "operator"}:
            session.text_pending_id = None
        guard = await guardrail_client.check_text(session, message, mode="input")
        if answer in {"yes", "no"}:
            # Сверка сохранённого результата остаётся доступна при отказе проверки.
            if guard.available and not guard.safe:
                await audit.record_guard(session, "chat_input", guard.failure, detail="message", category=guard.category)
                await emit({"type": "reply", "text": guardrail_client.UNSAFE_TEXT, "sources": []})
                return
            card = cards.find(session)
            pending_id = card.pending_id if card is not None else None
            source_id = next((key for key, turn in session.card_turns.items()
                              if pending_id is not None and turn.pending_id == pending_id), None)
            ambiguous = (card is not None and pending_id != previous_target
                         and (card.state == "pending" or (card.state == "confirming" and answer == "yes")))
            decision_turn = card_turns.CardDecisionTurn(message, pending_id, source_id, ambiguous)
            if message_id is not None:
                session.card_decisions[message_id] = decision_turn
            if ambiguous:
                decision = await _unbound_answer(session, card, guard.failure)
            else:
                decision = await _apply_card(session, card, answer, input_failure=guard.failure)
            await emit(_card_decision_event(decision_turn, decision))
            return
        if guard.failure:
            await audit.record_guard(session, "chat_input", guard.failure, detail="message", category=guard.category)
            event = (await billing_read.read_degraded(session, message) if not guard.available
                     else {"type": "reply", "text": guardrail_client.UNSAFE_TEXT, "sources": []})
            await emit(event)
            return
        if answer == "operator":
            allowlist = await session.refresh_permissions()
            if "create_ticket" not in allowlist.read_ops:
                await audit.record(session, "create_ticket", "denied", detail="role_has_no_write")
                await emit({"type": "reply", "text": "Создать обращение может только абонент.", "sources": []})
                return
            if message_id is None:
                await emit({"type": "reply", "text": await _escalate(session), "sources": []})
            else:
                submit = ticket_turns.TicketSubmission(session, message_id, message, _ticket_sender(session), direct=True)
                await submit({})
                await emit(_ticket_event(session.ticket_turns[message_id].outcome()))
            return

        # Чужой идентификатор разрешён только в явном запросе обзора.
        overview = re.fullmatch(r"(?:покажи(?:те)? +)?обзор +абонента +([a-z0-9_-]{1,64})[.?!]?", message, re.I)
        if overview:
            args = {"subscriber_id": overview[1]}
            allowlist = await session.refresh_permissions()
            if not permissions.admit(allowlist, "get_subscriber_overview", args).allowed:
                await audit.record(session, "get_subscriber_overview", "denied", detail="no_support_access")
                await emit({"type": "reply", "text": "Обзор доступен только оператору.", "sources": []})
                return
            await emit({"type": "plan", "agents": ["data"],
                        "steps": [{"agent": "data", "task": "Обзор абонента", "action": False}], "dropped": []})
            row = await call_mcp(session, "get_subscriber_overview", args)
            if row.get("error") == "not_found":
                text = "Абонент не найден."
            elif row.get("subscriber_id") == overview[1] and row.get("name") and row.get("tariff"):
                text = f"Абонент {row['name']}. Тариф «{row['tariff']}»."
            else:
                await emit({"type": "error", "detail": "Не удалось получить обзор абонента."})
                return
            await emit(await _guarded_reply(session, message, {"type": "reply", "text": text, "sources": []}))
            return

        if session.planner is None:
            session.planner = planner.build_planner()
        candidate, history = await planner.next_plan(
            session.planner, session.thread, message,
            previous_question=session.last_question, previous_facts=session.last_facts,
        )
        plan, dropped = planner.gate(candidate, workers.CATALOG)
        guard = await guardrail_client.check_text(session, (plan.model_dump(), dropped), mode="output")
        if guard.failure:
            await audit.record_guard(session, "chat_output", guard.failure, detail="plan", category=guard.category)
            event = (await billing_read.read_degraded(session, message) if not guard.available
                     else {"type": "reply", "text": guardrail_client.UNSAFE_TEXT, "sources": []})
            await emit(event)
            return
        if not any(step.agent == "tariff" for step in candidate.steps):
            session.text_pending_id = previous_target
        for item in dropped:
            session.note(f"plan_dropped:{item['agent']}:{item['reason']}")

        query = None
        if not any(step.action for step in plan.steps):
            query = plan.billing
            if query is None and billing_read.is_charge_range_request(message):
                query = planner.BillingQuery()
        if query is not None:
            query = billing_read.with_explicit_month(query, message)
            intent = billing_intent(message)
            explain = query.explain if intent.explain is None else intent.explain
            query = query.model_copy(update={"include_tariff": intent.include_tariff, "explain": explain})
        if query is not None and query.period_unclear:
            await emit({"type": "plan", "agents": [], "steps": [], "dropped": dropped})
            await emit({"type": "reply", "text": "Уточните месяц и год списания.", "sources": []})
            session.thread = history
            return

        if query is not None and plan.steps:
            # У счёта один источник данных; правило ищется после проверки его строк.
            default = planner.Step(agent="data", task="Сверить строки счёта")
            steps = [next((step for step in plan.steps if step.agent == "data"), default)]
            if query.explain:
                steps.append(planner.Step(agent="kb", task="Найти правило для подтверждённого списания"))
            await emit({"type": "plan", "agents": [step.agent for step in steps],
                        "steps": [step.model_dump() for step in steps], "dropped": dropped})
            event, facts = await billing_read.read_billing(session, query)
            await emit(await _guarded_reply(session, message, event))
            if event["type"] == "reply":
                session.thread = history
                session.last_question = message
                session.last_facts = facts
            return

        await emit({"type": "plan", "agents": [step.agent for step in plan.steps],
                    "steps": [step.model_dump() for step in plan.steps], "dropped": dropped})
        if not plan.steps:
            question = (plan.question or "").strip()
            fallback = "Этот запрос сейчас недоступен. Я могу подсказать про тарифы, списания и правила."
            await emit({"type": "reply", "text": question or fallback, "sources": []})
            session.thread = history
            return

        agent_ids = [step.agent for step in plan.steps]
        await session.refresh_permissions()
        if "tickets" in agent_ids and "create_ticket" not in session.allowlist.read_ops:
            await audit.record(session, "create_ticket", "denied", detail="role_has_no_write")
            await emit({"type": "reply", "text": "Создать обращение может только абонент.", "sources": []})
            plan.steps = [step for step in plan.steps if step.agent != "tickets"]
            agent_ids = [step.agent for step in plan.steps]
            if not agent_ids:
                return
        if "tariff" in agent_ids and not session.allowlist.write_ops:
            await audit.record(session, "prepare_action", "denied", detail="no_write_permission")
            await emit({"type": "reply", "text": "В этой сессии изменения недоступны.", "sources": []})
            plan.steps = [step for step in plan.steps if step.agent != "tariff"]
            agent_ids = [step.agent for step in plan.steps]
            if not agent_ids:
                return
        mixed_actions = "tickets" in agent_ids and "tariff" in agent_ids
        card_turn = None
        if "tariff" in agent_ids and message_id is not None:
            step = next(step for step in plan.steps if step.agent == "tariff")
            task = f"Задача специалиста: {step.task}\nРеплика абонента: {message}"
            card_turn = session.card_turns[message_id] = card_turns.CardTurn(message, task)
            try:
                card_turn.previous_card = card_turns.card_version(cards.find(session))
            except Exception as exc:
                session.note(f"card_registration_failed:{type(exc).__name__}")
                card_turn.failure = "Подготовить изменение тарифа не удалось."
        submission = (ticket_turns.TicketSubmission(session, message_id, message, _ticket_sender(session))
                      if "tickets" in agent_ids else None)
        save_card = (partial(card_turn.save, session, retain_existing=mixed_actions)
                     if card_turn is not None else None)
        agents = workers.build_workers(session, agent_ids, submit_ticket=submission, save_card=save_card)
        runs = []
        unresolved_tasks = []
        card_shown = False
        ticket_shown = False
        for step in plan.steps:
            if (step.agent == "tariff" and card_shown) or (step.agent == "tickets" and ticket_shown):
                continue
            task = f"Задача специалиста: {step.task}\nРеплика абонента: {message}"
            previous = session.pending_card
            run = None
            try:
                if step.agent == "tariff":
                    if card_turn is not None and card_turn.failure is not None:
                        await emit({"type": "error", "code": "card_failed", "detail": card_turn.failure})
                        continue
                    previous_action = cards.find(session)
                    if previous_action is not None and previous_action.state == "confirming":
                        detail = "Сначала повторите подтверждение предыдущего действия, чтобы узнать его результат."
                        if card_turn is not None:
                            card_turn.failure = detail
                            await emit({"type": "error", "code": "card_failed", "detail": detail})
                        else:
                            await emit({"type": "reply", "text": detail, "sources": []})
                        if mixed_actions:
                            continue
                        return
                run = await llm.run_agent(agents[step.agent], task, trace_id=session.trace_id)
            except Exception as exc:
                has_ticket = step.agent == "tickets" and submission is not None and submission.turn is not None
                has_card = step.agent == "tariff" and session.pending_card is not None and session.pending_card is not previous
                if not has_ticket and not (has_card and (mixed_actions or isinstance(exc, ValueError))):
                    if mixed_actions and step.agent in {"tariff", "tickets"}:
                        detail = ("Подготовить изменение тарифа не удалось." if step.agent == "tariff"
                                  else "Передать обращение оператору не удалось.")
                        session.note(f"{step.agent}_failed:{type(exc).__name__}")
                        if step.agent == "tariff" and card_turn is not None:
                            card_turn.failure = detail
                            await emit({"type": "error", "code": "card_failed", "detail": detail})
                        else:
                            await emit({"type": "error", "detail": detail})
                        continue
                    raise
            if step.agent == "tickets" and submission is not None and submission.turn is not None:
                await emit(_ticket_event(submission.turn.outcome(), recoverable=message_id is not None))
                ticket_shown = True
                continue
            if step.agent == "tariff" and (card := session.pending_card) is not None and card is not previous:
                await emit({"type": "card", "pending_id": card.pending_id, "card": card.public_view(),
                            "card_expires_at": card.expires_at})
                await emit({"type": "reply", "text": "Подтвердите действие или отмените его.", "sources": [],
                            "card_expires_at": card.expires_at})
                if mixed_actions:
                    card_shown = True
                    continue
                session.thread = history
                return
            if step.agent == "tariff":
                failure = _preparation_failure(run)
                if failure == "confirmation_expired":
                    if card_turn is not None:
                        card_turn.failure = cards.EXPIRED_TEXT
                    await emit({"type": "reply", "code": failure, "text": cards.EXPIRED_TEXT, "sources": []})
                    continue
                if failure:
                    detail = guardrail_client.failure_text(failure)
                    if card_turn is not None and failure == "guardrail_unsafe":
                        card_turn.failure = detail
                    event = {"type": "reply", "text": detail, "sources": []}
                    if card_turn is not None and failure == "guardrail_degraded":
                        event["card_recovery"] = {"state": "waiting", "text": detail}
                    await emit(event)
                    continue
                if card_turn is not None:
                    card_turn.failure = "Подготовить карточку не удалось. Запросите актуальные условия."
            if run is not None:
                runs.append(run)
                unresolved_tasks.append(step.task)

        if not runs:
            session.thread = history
            return

        facts = editor.tool_facts(runs)
        billing = [fact["result"] for fact in facts if fact["tool"] == "list_my_charges"]
        if billing and not any(isinstance(result, dict) and isinstance(result.get("charges"), list)
                               for result in billing):
            await emit({"type": "error", "detail": "Не удалось получить списания. Попробуйте ещё раз."})
            return

        task = editor.editor_task(message, runs, facts, unresolved_tasks)
        reply = await editor.compose(editor.build_editor(session), task)
        await emit(await _guarded_reply(session, message, _render_reply(reply, facts)))
        session.thread = history
        session.last_question = message
        session.last_facts = [fact for fact in facts if fact["tool"] != "search_kb"]
