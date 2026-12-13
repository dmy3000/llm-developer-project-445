"""Журнал действий и технические метрики. Записи аудита только добавляются."""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import uuid4

from psycopg import Error
from psycopg.types.json import Jsonb

from app import idempotency
from core import config, db

OUTCOMES = frozenset({
    "executed", "duplicate_suppressed", "rejected_by_user", "rejected_by_contract",
    "expired", "escalated", "denied", "guardrail_unsafe", "guardrail_degraded",
    "token_refreshed", "server_limit", "budget_exhausted", "error",
})
logger = logging.getLogger(__name__)
_trace: ContextVar[str | None] = ContextVar("audit_trace", default=None)


class AuditWrite(StrEnum):
    ADDED = "added"
    EXISTS = "exists"
    UNAVAILABLE = "unavailable"


@contextmanager
def request_trace(trace_id: str | None = None) -> Iterator[str]:
    trace_id = trace_id or f"tr_{uuid4().hex}"
    token = _trace.set(trace_id)
    try:
        yield trace_id
    finally:
        _trace.reset(token)


def current_trace() -> str | None:
    return _trace.get()


def append(who, what, outcome, *, trace_id=None, session_id=None, args=None,
           before=None, after=None, idempotency_key=None, detail=None, executed_at: datetime | None = None) -> AuditWrite:
    if outcome not in OUTCOMES:
        raise ValueError(f"Неизвестный исход аудита: {outcome}")
    inserted = db.fetchone(
        "insert into audit_log(who, what, outcome, trace_id, session_id, args, before, after,"
        " idempotency_key, detail, executed_at) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " on conflict (who, what, outcome, idempotency_key)"
        " where idempotency_key is not null and outcome in ('executed', 'escalated') do nothing returning id",
        (who, what, outcome, trace_id, session_id, Jsonb(args) if args is not None else None,
         Jsonb(before) if before is not None else None, Jsonb(after) if after is not None else None,
         idempotency_key, detail, executed_at),
    )
    return AuditWrite.EXISTS if inserted is None else AuditWrite.ADDED


def tail(n: int = 20, who: str | None = None) -> list[dict]:
    if n < 0:
        raise ValueError("Размер выборки аудита не может быть отрицательным")
    if who is None:
        return db.fetchall("select * from audit_log order by id desc limit %s", (n,))
    return db.fetchall("select * from audit_log where who = %s order by id desc limit %s", (who, n))


def trace(trace_id: str) -> list[dict]:
    return db.fetchall("select * from audit_log where trace_id = %s order by id", (trace_id,))


async def record_guard(session, what: str, outcome: str, *, detail: str,
                       category: object = None, key: str | None = None) -> AuditWrite:
    # Не записываем текст или произвольную строку из ответа внешнего сервиса.
    categories = {"jailbreak", "role_hijack", "prompt_injection", "tool_hijack", "injected_instruction"}
    args = None
    if outcome == "guardrail_unsafe":
        args = {"category": category if isinstance(category, str) and category in categories else "unknown"}
    return await record(session, what, outcome, key=key, args=args, detail=detail)


async def record(session, what: str, outcome: str, *, key: str | None = None,
                 args: dict | None = None, before=None, after=None, detail: str | None = None,
                 receipt: idempotency.Receipt | None = None) -> AuditWrite:
    """Сбой журнала не меняет подтверждённый результат операции."""
    request_trace_id = current_trace() or getattr(session, "trace_id", None)
    trace_id = request_trace_id if receipt is None else receipt.execution_trace_id
    executed_at = receipt.executed_at if receipt is not None else None
    if receipt is not None and receipt.legacy_time:
        detail = "legacy_business_record_time"
    try:
        return await asyncio.to_thread(
            append, session.user.sub, what, outcome, trace_id=trace_id, session_id=session.session_id,
            args=args, before=before, after=after, idempotency_key=key, detail=detail, executed_at=executed_at,
        )
    except Error as exc:
        logger.warning("Сбой записи аудита операции %s, trace_id=%s (%s)", what, request_trace_id, type(exc).__name__)
        return AuditWrite.UNAVAILABLE


async def committed(session, what: str, key: str, *, receipt: idempotency.Receipt | None = None,
                    details: dict | None = None) -> AuditWrite:
    """Проекция подтверждённого результата без контактов и текста обращения."""
    if receipt is None:
        try:
            receipt = await idempotency.read_result(key, session.user.sub, what)
        except idempotency.ReceiptUnavailable:
            return AuditWrite.UNAVAILABLE
    if receipt is None:
        return AuditWrite.UNAVAILABLE
    result = receipt.result
    if what == "create_ticket":
        ticket_id = result.get("ticket_id")
        if isinstance(ticket_id, str) and re.fullmatch(r"t_[A-Za-z0-9_]{1,48}", ticket_id):
            return await record(session, what, "escalated", key=key, after={"ticket_id": ticket_id}, receipt=receipt)
    elif receipt.succeeded:
        if what == "tariff_change":
            before, after = result.get("before"), result.get("after")
            if isinstance(before, str) and isinstance(after, str):
                return await record(session, what, "executed", key=key, before=before, after=after, receipt=receipt)
        elif what == "contacts_update":
            fields = sorted((details or {}).keys() & {"phone", "email"})
            return await record(session, what, "executed", key=key,
                                args={"fields": fields} if fields else None, receipt=receipt)
        elif what == "service_toggle" and type(result.get("enabled")) is bool:
            return await record(session, what, "executed", key=key, after={"enabled": result["enabled"]}, receipt=receipt)
    return AuditWrite.UNAVAILABLE


async def _write_metric(query: str, params: tuple) -> None:
    try:
        await asyncio.to_thread(db.execute, query, params)
    except Error as exc:
        logger.warning("Сбой записи технических метрик, trace_id=%s (%s)", params[0], type(exc).__name__)


async def record_plan(session_id: str, agents: list[str]) -> None:
    await _write_metric(
        "insert into chat_plans(trace_id, session_id, agents) values (%s, %s, %s)",
        (current_trace(), session_id, agents),
    )


async def record_tool(trace_id: str | None, tool: str, outcome: str, latency_ms: int,
                      *, pending_id: str | None = None) -> None:
    args = Jsonb({"pending_id": pending_id}) if pending_id is not None else None
    await _write_metric(
        "insert into tool_calls(trace_id, tool, args, outcome, latency_ms) values (%s, %s, %s, %s, %s)",
        (trace_id, tool, args, outcome, latency_ms),
    )


async def record_llm(trace_id: str | None, agent: str, model: str, input_tokens: int | None,
                     output_tokens: int | None, latency_ms: int, *, provider: str = "primary",
                     price: float = config.LLM_PRICE_RUB_PER_1M, outcome: str = "ok") -> None:
    cost = None
    if input_tokens is not None and output_tokens is not None:
        cost = Decimal(str(price)) * (input_tokens + output_tokens) / 1_000_000
    await _write_metric(
        "insert into llm_calls(trace_id, agent, model, input_tokens, output_tokens, latency_ms,"
        " provider, cost_rub, outcome) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (trace_id, agent, model, input_tokens, output_tokens, latency_ms, provider, cost, outcome),
    )
