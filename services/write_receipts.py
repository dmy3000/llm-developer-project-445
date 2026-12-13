"""PostgreSQL-адаптер результата операции внутри транзакции владельца данных."""
from __future__ import annotations

import json
from collections.abc import Callable, Collection

from core import db
from domain.actions import Operation


def execute_once(cursor, key: str | None, operation: Operation, change: Callable[[], dict], *,
                 success: Collection[str], refusals: Collection[str] = (), mark_duplicate: bool = True,
                 execution_trace_id: str | None = None) -> dict:
    if not key:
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
