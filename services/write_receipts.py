"""PostgreSQL-адаптер результата операции внутри транзакции владельца данных."""
from __future__ import annotations

import json
from collections.abc import Callable, Collection

from core import db, demo
from domain.actions import Operation


def execute_once(cursor, key: str | None, operation: Operation, change: Callable[[], dict], *,
                 success: Collection[str], refusals: Collection[str] = (), mark_duplicate: bool = True,
                 generation: int, attempt: str | None = None, execution_trace_id: str | None = None) -> dict:
    try:
        demo.write_lock(cursor, generation)
    except demo.UnsafeDatabase:
        return {"error": "denied", "reason": "policy_session_missing"}
    if operation.action != "create_ticket" and not attempt and not (key and key.startswith("direct:")):
        return {"error": "denied", "reason": "permission_missing"}
    if not key:
        if operation.action != "create_ticket":
            return {"error": "bad_arguments"}
        return change()

    # Пространство блокировок сервиса отдельно от блокировок оркестратора.
    cursor.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"write-receipt:{key}",))
    cursor.execute("select sub, action, request_hash, result from idempotency where key = %s", (key,))
    existing = cursor.fetchone()
    if existing is not None:
        sub, action, request_hash, result = existing
        if not operation.accepts_receipt(sub, action, request_hash):
            return {"outcome": "idempotency_conflict"}
        if result is not None:
            if mark_duplicate and result.get("outcome") in success:
                return {**result, "outcome": "duplicate"}
            return result

    if attempt:
        origin = cursor.execute("""
            select a.trace_id, a.request_hash, c.details from action_attempts a join pending_cards c
              using(pending_id,session_id,sub,action)
            where a.attempt_id=%s and a.generation=%s and a.idempotency_key=%s
              and a.sub=%s and a.action=%s and c.state='confirming'
              and a.expires_at>clock_timestamp() for share of c
        """, (attempt, generation, key, operation.sub, operation.action)).fetchone()
        if not origin:
            return {"error": "denied", "reason": "confirmation_expired"}
        execution_trace_id, digest, details = origin
        if (Operation.from_payload(operation.sub, operation.action, details).request_hash != digest
                or Operation.from_card(operation.sub, operation.action, details) != operation):
            return {"error": "denied", "reason": "permission_mismatch"}
    result = change()
    outcome = result.get("outcome", result.get("status"))
    executed = outcome in success
    if executed or outcome in refusals:
        cursor.execute(
            "insert into idempotency(key, sub, action, request_hash, result, executed_at, execution_trace_id)"
            " values (%s, %s, %s, %s, %s, case when %s then clock_timestamp() end, %s)"
            " on conflict (key) do update set request_hash = excluded.request_hash, result = excluded.result,"
            " executed_at = excluded.executed_at, execution_trace_id = excluded.execution_trace_id"
            " where idempotency.result is null",
            (key, operation.sub, operation.action, operation.request_hash, json.dumps(result, ensure_ascii=False),
             executed, execution_trace_id if executed else None),
        )
    return result


def tariff_outcomes(sub: str, keys: list[str]) -> dict[str, str]:
    rows = db.fetchall(
        "select key, result->>'outcome' as outcome from idempotency"
        " where sub = %s and action = 'tariff_change' and key = any(%s) and result is not null",
        (sub, keys),
    )
    return {row["key"]: row["outcome"] for row in rows}
