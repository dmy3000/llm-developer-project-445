"""Сессии чата: identity, соединения с MCP, история планировщика.

Одна сессия = один пользователь чата. При открытии сессии backend —
доверенный клиент — выпускает у издателя токены для всех MCP-серверов
(по одному на resource, RFC 8707) и держит открытые соединения.

Права определяются по проверенному JWT. Сессия PDP открывается перед записью.
"""
from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from dataclasses import dataclass, field

from app.guardrail_client import GuardState
from app.card_turns import CardDecisionTurn, CardTurn
from app.ticket_turns import TicketTurn
from app.pep import Pep, SessionPreparation
from app.permissions import Allowlist, allowlist_from_claims
from core import config, db, demo
from core.mcpclient import McpPool
from core.tokens import Tokens


@dataclass
class Session:
    login: str
    user: config.User
    tokens: Tokens
    pool: McpPool
    generation: int = 0
    thread: list = field(default_factory=list)   # история планировщика
    trace: list[str] = field(default_factory=list)
    trace_id: str = ""                           # сквозной id текущего хода
    planner: object | None = None                # собирается лениво на первом ходе
    pending_card: object | None = None           # живая карточка подтверждения
    text_pending_id: str | None = None  # явная привязка короткого ответа
    guard_state: GuardState | None = None
    session_id: str = field(default_factory=lambda: f"sess_{uuid.uuid4().hex}")
    allowlist: Allowlist | None = None
    pep: Pep = field(init=False)
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_question: str = ""
    last_facts: list[dict] = field(default_factory=list)
    ticket_turns: dict[uuid.UUID, TicketTurn] = field(default_factory=dict)
    card_turns: dict[uuid.UUID, CardTurn] = field(default_factory=dict)
    card_decisions: dict[uuid.UUID, CardDecisionTurn] = field(default_factory=dict)
    processing_messages: Counter[uuid.UUID] = field(default_factory=Counter)

    def __post_init__(self) -> None:
        self.pep = Pep(self.session_id, self.generation)

    async def refresh_permissions(self) -> Allowlist:
        permissions = allowlist_from_claims(await self.tokens.claims())
        if permissions.sub != self.user.sub:
            raise ValueError("Субъект токена не совпадает с владельцем сессии")
        self.allowlist = permissions
        return permissions

    def note(self, tool: str) -> None:
        self.trace.append(tool)


SESSIONS: dict[str, Session] = {}


async def open_session(login: str) -> Session:
    user = config.USERS.get(login)
    if user is None:
        raise KeyError(f"неизвестный пользователь: {login}")

    generation = _sync_generation()
    tokens = Tokens(login)
    pool = McpPool(tokens, resource_keys=("crm", "billing", "kb", "actions"))
    session = Session(login=login, user=user, tokens=tokens, pool=pool, generation=generation)
    try:
        await session.refresh_permissions()
        await pool.connect()
        with db.connect() as conn, conn.cursor() as cur:
            demo.write_lock(cur, generation)
            cur.execute("insert into sessions(session_id, login, sub) values (%s, %s, %s)",
                        (session.session_id, login, user.sub))
    except BaseException:
        await pool.close()
        raise
    SESSIONS[session.session_id] = session
    return session


def _sync_generation() -> int:
    generation = demo.generation()
    for sid, session in list(SESSIONS.items()):
        if session.generation != generation:
            del SESSIONS[sid]
            asyncio.create_task(session.pool.close())
    return generation


def get(session_id: str) -> Session | None:
    _sync_generation()
    return SESSIONS.get(session_id)


def pep_of(session: Session) -> SessionPreparation:
    """Программный вход для подготовки черновика вне чата."""
    return SessionPreparation(session)
