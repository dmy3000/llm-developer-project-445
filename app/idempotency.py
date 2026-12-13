"""Чтение сохранённых результатов исполнения для сверки и аудита."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

import psycopg

from core.config import PG_DSN

SUCCESS_OUTCOMES = frozenset({"executed", "duplicate", "toggled", "updated"})
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Receipt:
    result: dict
    executed_at: datetime | None
    execution_trace_id: str | None
    legacy_time: bool = False

    @property
    def succeeded(self) -> bool:
        return self.result.get("outcome") in SUCCESS_OUTCOMES


class ReceiptUnavailable(RuntimeError):
    """Хранилище не подтвердило ни наличие, ни отсутствие результата."""


async def read_result(key: str, sub: str, action: str) -> Receipt | None:
    """Вернуть подтверждённый результат своей операции без сырых контактных данных."""
    try:
        async with await psycopg.AsyncConnection.connect(PG_DSN) as conn, conn.cursor() as cur:
            await cur.execute(
                "select jsonb_build_object('outcome', saved.result->'outcome', 'before', saved.result->'before',"
                " 'after', saved.result->'after', 'enabled', saved.result->'enabled',"
                " 'ticket_id', saved.result->'ticket_id'), saved.executed_at, saved.execution_trace_id,"
                " case when saved.executed_at is not null then null"
                " when saved.action = 'tariff_change' and saved.result->>'outcome' = 'executed' then ("
                "   select case when count(*) = 1 then min(created_at) end from tariff_change_log"
                "   where idempotency_key = saved.key and sub = saved.sub)"
                " when saved.action = 'create_ticket' then ("
                "   select created_at from tickets where id = saved.result->>'ticket_id' and sub = saved.sub)"
                " end from idempotency saved"
                " where saved.key = %s and saved.sub = %s and saved.action = %s and saved.result is not null",
                (key, sub, action),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            result, executed_at, execution_trace_id, legacy_at = row
            return Receipt(result, executed_at or legacy_at, execution_trace_id, legacy_time=legacy_at is not None)
    except psycopg.Error as exc:
        logger.warning("Сбой чтения сохранённого результата (%s)", type(exc).__name__)
        raise ReceiptUnavailable("Не удалось прочитать сохранённый результат") from exc
