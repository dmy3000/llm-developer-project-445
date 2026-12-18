"""Привязка одной разрешённой попытки к карточке и исходному trace."""
from psycopg.types.json import Jsonb

from core import db, demo
from domain.actions import Operation


def register(attempt: str, generation: int, session_id: str, sub: str, pending_id: str,
             action: str, details: dict, key: str, trace: str, expires_at: float) -> None:
    digest = Operation.from_payload(sub, action, details).request_hash
    with db.connect() as conn, conn.cursor() as cur:
        demo.write_lock(cur, generation)
        row = cur.execute("""
            insert into action_attempts(attempt_id,generation,session_id,sub,pending_id,action,
                                        request_hash,idempotency_key,trace_id,expires_at)
            select %s,%s,session_id,sub,pending_id,action,%s,%s,%s,least(expires_at,to_timestamp(%s))
            from pending_cards where session_id=%s and sub=%s and pending_id=%s and action=%s
              and details=%s and state='confirming'
              and least(expires_at,to_timestamp(%s))>clock_timestamp() returning attempt_id
        """, (attempt, generation, digest, key, trace, expires_at, session_id, sub, pending_id,
              action, Jsonb(details), expires_at)).fetchone()
        if not row:
            raise demo.UnsafeDatabase("Попытка не соответствует активному подтверждению")


def matches(attempt: str, generation: int, pending_id: str, key: str, op: Operation) -> bool:
    return bool(db.fetchone("""
        select 1 from action_attempts where attempt_id=%s and generation=%s and pending_id=%s
          and idempotency_key=%s and sub=%s and action=%s and request_hash=%s
          and expires_at>clock_timestamp()
    """, (attempt, generation, pending_id, key, op.sub, op.action, op.request_hash)))
