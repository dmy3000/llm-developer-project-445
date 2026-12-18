"""Состояние моков бизнес-систем: SQL-слой поверх Postgres.

В проде это CRM, биллинг и тикет-система с собственными хранилищами.
Один и тот же слой обслуживает read-MCP-инструменты и REST-интерфейс
моков; эффект действий сразу виден в read-запросах.
"""
from __future__ import annotations

from decimal import Decimal

import yaml

from core import db, demo
from core.config import ROOT
from domain.actions import TARIFF_REFUSALS, Operation, TariffTerms, tariff_change_refusal
from services.write_receipts import execute_once

DEMO_FILE = ROOT / "data" / "demo.yaml"

DAILY_TARIFF_CHANGE_LIMIT = 3


def _demo() -> dict:
    return yaml.safe_load(DEMO_FILE.read_text(encoding="utf-8"))


# ── CRM ──────────────────────────────────────────────────────────────────

def subscriber(sub: str) -> dict | None:
    return db.fetchone("SELECT * FROM subscribers WHERE sub = %s", (sub,))


def subscriber_services(sub: str) -> list[dict]:
    return db.fetchall(
        "SELECT service, enabled, price_rub FROM subscriber_services WHERE sub = %s ORDER BY service",
        (sub,),
    )


def tariffs() -> list[dict]:
    return db.fetchall("SELECT * FROM tariffs ORDER BY price_rub")


def tariff(name: str) -> dict | None:
    return db.fetchone("SELECT * FROM tariffs WHERE name = %s", (name,))


def set_contacts(sub: str, *, phone: str | None, email: str | None, idempotency_key: str | None = None,
                 generation: int, attempt: str | None) -> dict:
    operation = Operation.from_payload(sub, "contacts_update", {"phone": phone, "email": email})
    with db.connect() as conn, conn.cursor() as cur:
        def change() -> dict:
            row = cur.execute(
                "update subscribers set phone = coalesce(%s, phone), email = coalesce(%s, email)"
                " where sub = %s returning phone, email", (phone, email, sub),
            ).fetchone()
            if row is None:
                return {"outcome": "not_found", "phone": None, "email": None}
            return {"outcome": "updated", "phone": row[0], "email": row[1]}

        return execute_once(cur, idempotency_key, operation, change, success={"updated"},
                            generation=generation, attempt=attempt)


def toggle_service(sub: str, service: str, enabled: bool, *, idempotency_key: str | None = None,
                   generation: int, attempt: str | None) -> dict:
    operation = Operation.from_payload(sub, "service_toggle", {"service": service, "enabled": enabled})
    with db.connect() as conn, conn.cursor() as cur:
        def change() -> dict:
            row = cur.execute(
                "update subscriber_services set enabled = %s"
                " where sub = %s and service = %s returning service, enabled",
                (enabled, sub, service),
            ).fetchone()
            if row is None:
                return {"outcome": "unknown_service"}
            return {"outcome": "toggled", "service": row[0], "enabled": row[1]}

        return execute_once(cur, idempotency_key, operation, change, success={"toggled"},
                            generation=generation, attempt=attempt)


# ── Billing ──────────────────────────────────────────────────────────────

def charges(sub: str, limit: int = 6) -> list[dict]:
    return db.fetchall(
        "SELECT month, label, amount_rub FROM billing_events"
        " WHERE sub = %s ORDER BY month DESC, id DESC LIMIT %s",
        (sub, limit),
    )


def tariff_changes_today(sub: str) -> int:
    row = db.fetchone(
        "SELECT count(*) AS n FROM tariff_change_log"
        " WHERE sub = %s AND created_at::date = current_date",
        (sub,),
    )
    return int(row["n"])


def apply_tariff_change(*, sub: str, new_tariff: str, idempotency_key: str,
                        expected_terms: TariffTerms | None = None, require_terms: bool = False,
                        generation: int, attempt: str | None) -> dict:
    """Проверить предложение и сохранить смену тарифа в одной транзакции."""
    operation = Operation.from_payload(sub, "tariff_change", {
        "target": new_tariff, "require_terms": require_terms,
        "expected_terms": expected_terms.to_payload() if expected_terms else None,
    })
    with db.connect() as conn, conn.cursor() as cur:
        def change() -> dict:
            record = cur.execute("select tariff from subscribers where sub = %s for update", (sub,)).fetchone()
            if record is None:
                return {"outcome": "not_found"}
            current = record[0]
            rows = cur.execute(
                "select name, price_rub, available from tariffs where name in (%s, %s) order by name for share",
                (current, new_tariff),
            ).fetchall()
            prices = {row[0]: (row[1], row[2]) for row in rows}
            if new_tariff not in prices:
                return {"outcome": "stale_terms" if require_terms else "unknown_tariff"}
            before, after = prices[current][0], prices[new_tariff][0]
            used = cur.execute(
                "select count(*) from tariff_change_log where sub = %s and created_at::date = current_date", (sub,),
            ).fetchone()[0]
            refusal = tariff_change_refusal(TariffTerms(current, new_tariff, Decimal(before), Decimal(after)),
                                            expected=expected_terms, require_terms=require_terms,
                                            target_available=prices[new_tariff][1], used=used,
                                            limit=DAILY_TARIFF_CHANGE_LIMIT)
            if refusal is not None:
                return refusal

            cur.execute("update subscribers set tariff = %s where sub = %s", (new_tariff, sub))
            cur.execute("insert into tariff_change_log(sub, before, after, idempotency_key) values (%s, %s, %s, %s)",
                        (sub, current, new_tariff, idempotency_key))
            return {"outcome": "executed", "before": current, "after": new_tariff,
                    "price_before": before, "price_after": after}

        return execute_once(cur, idempotency_key, operation, change, success={"executed"}, refusals=TARIFF_REFUSALS,
                            generation=generation, attempt=attempt)


def set_daily_quota(sub: str, remaining: int) -> dict:
    """Стендовая команда: выставить остаток дневного лимита смен."""
    generation = demo.generation()
    used = max(0, DAILY_TARIFF_CHANGE_LIMIT - remaining)
    with db.connect() as conn, conn.cursor() as cur:
        demo.write_lock(cur, generation)
        cur.execute(
            "DELETE FROM tariff_change_log"
            " WHERE sub = %s AND created_at::date = current_date",
            (sub,),
        )
        for _ in range(used):
            cur.execute(
                "INSERT INTO tariff_change_log(sub, before, after) VALUES (%s, '—', '—')",
                (sub,),
            )
        conn.commit()
    return {"sub": sub, "changes_today": tariff_changes_today(sub)}


# ── Tickets ──────────────────────────────────────────────────────────────

def create_ticket(sub: str, subject: str, note: str, idempotency_key: str | None = None, *,
                  generation: int, execution_trace_id: str | None = None) -> dict:
    operation = Operation.from_payload(sub, "create_ticket", {"subject": subject, "note": note})
    with db.connect() as conn, conn.cursor() as cur:
        def change() -> dict:
            row = cur.execute(
                "insert into tickets(id, sub, subject, note)"
                " values ('t_' || lpad((floor(random() * 1679616))::text, 4, '0'), %s, %s, %s) returning id",
                (sub, subject, note),
            ).fetchone()
            return {"ticket_id": row[0], "status": "open"}

        return execute_once(cur, idempotency_key, operation, change, success={"open"}, mark_duplicate=False,
                            generation=generation, execution_trace_id=execution_trace_id)


def tickets(sub: str | None = None) -> list[dict]:
    if sub:
        rows = db.fetchall(
            "SELECT id, sub, subject, note, status,"
            " to_char(created_at, 'YYYY-MM-DD HH24:MI') AS created_at"
            " FROM tickets WHERE sub = %s ORDER BY created_at DESC",
            (sub,),
        )
    else:
        rows = db.fetchall(
            "SELECT id, sub, subject, note, status,"
            " to_char(created_at, 'YYYY-MM-DD HH24:MI') AS created_at"
            " FROM tickets ORDER BY created_at DESC"
        )
    return rows


def counts() -> dict:
    out = {}
    for table in ("subscribers", "tariffs", "billing_events", "kb_chunks", "tickets", "audit_log"):
        row = db.fetchone(f"SELECT count(*) AS n FROM {table}")
        out[table] = int(row["n"])
    return out
