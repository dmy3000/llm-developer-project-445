"""Backend + оркестратор: HTTP-граница чата.

    uvicorn app.main:app --host 127.0.0.1 --port 8000

  POST /api/session                      {"user": "anna"} → открыть сессию
  POST /api/chat                         {"session_id", "message"} → SSE-поток хода
  POST /api/cards/{pending_id}/decision  подтверждение карточки (с контрактов)

События SSE хода: plan / card / reply / error / done.

"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Literal
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app import audit, cards, orchestrator, sessions, ticket_turns
from app.wrap import visible_tool_names
from core import config

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    config.setup_model()
    try:
        yield
    finally:
        for session in sessions.SESSIONS.values():
            await session.pool.close()
        sessions.SESSIONS.clear()
        await config.close_model()


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[config.STAND_URL, f"http://localhost:{config.STAND_PORT}"],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


class OpenSession(BaseModel):
    user: str


class ChatMessage(BaseModel):
    session_id: str
    message: str
    message_id: UUID | None = None


class TicketRetry(ChatMessage):
    message_id: UUID


class CardRecovery(BaseModel):
    session_id: str
    message_id: UUID


class CardDecision(BaseModel):
    session_id: str
    answer: Literal["yes", "no"]
    retry_ref: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/session", response_model=None)
async def open_session(body: OpenSession) -> dict | JSONResponse:
    if body.user not in config.USERS:
        return JSONResponse({"error": "Неизвестный пользователь."}, status_code=400)
    try:
        session = await sessions.open_session(body.user)
    except Exception as exc:
        logger.warning("Не удалось открыть сессию (%s)", type(exc).__name__)
        return JSONResponse({"error": "Стенд чтения недоступен."}, status_code=503)
    return {"session_id": session.session_id, "name": session.user.name,
            "role": session.allowlist.role, "visible_tools": visible_tool_names(session),
            "card_confirmation_phrases": cards.YES}


@app.post("/api/cards/{pending_id}/decision", response_model=None)
async def decide_card(pending_id: str, body: CardDecision) -> dict | JSONResponse:
    session = sessions.get(body.session_id)
    if session is None:
        return JSONResponse({"text": "Сессия не найдена. Откройте её заново."}, status_code=404)
    with audit.request_trace():
        return await orchestrator.decide_card(session, pending_id, body.answer, retry_ref=body.retry_ref)


@app.get("/api/chat/ticket/status")
async def ticket_status(session_id: str, message_id: UUID) -> JSONResponse:
    session = sessions.get(session_id)
    turn = session.ticket_turns.get(message_id) if session is not None else None
    if turn is not None:
        state = turn.outcome()["state"]
    elif session is not None and message_id in session.processing_messages:
        state = "processing"
    else:
        state = "missing"
    return JSONResponse({"state": state}, status_code=404 if state == "missing" else 200,
                        headers={"Cache-Control": "no-store"})


@app.post("/api/chat/ticket/retry")
async def retry_ticket(body: TicketRetry) -> JSONResponse:
    session = sessions.get(body.session_id)
    if session is None:
        return JSONResponse({"state": "missing", "text": "Сессия не найдена."}, status_code=404)
    with audit.request_trace():
        result = await orchestrator.recover_ticket(session, body.message_id, body.message)
    status_code = {"missing": 404, "conflict": 409, "pending": 202}.get(result["state"], 200)
    return JSONResponse(result, status_code=status_code)


@app.get("/api/chat/card/status")
async def card_status(session_id: str, message_id: UUID) -> JSONResponse:
    session = sessions.get(session_id)
    result = (orchestrator.card_recovery_status(session, message_id, include_closed_card_id=True, include_preparation=True)
              if session is not None else {"state": "missing"})
    return JSONResponse(result, status_code=404 if result["state"] == "missing" else 200,
                        headers={"Cache-Control": "no-store"})


@app.post("/api/chat/card/recover")
async def recover_card(body: CardRecovery) -> JSONResponse:
    session = sessions.get(body.session_id)
    if session is None:
        return JSONResponse({"state": "missing", "text": "Сессия не найдена."}, status_code=404)
    with audit.request_trace():
        result = await orchestrator.recover_card(session, body.message_id)
    status_code = {"missing": 404, "waiting": 202, "processing": 202, "checking_result": 202}.get(result["state"], 200)
    return JSONResponse(result, status_code=status_code)


def _frame(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


async def _chat_events(body: ChatMessage, trace_id: str | None = None) -> AsyncIterator[str]:
    session = sessions.get(body.session_id)
    message = body.message.strip()
    if session is None or not message:
        detail = "Сессия не найдена. Откройте её заново." if session is None else "Введите сообщение."
        yield _frame({"type": "error", "detail": detail})
        yield _frame({"type": "done"})
        return

    queue: asyncio.Queue[dict] = asyncio.Queue()
    ticket_reported = False

    async def publish(event: dict) -> None:
        nonlocal ticket_reported
        if event["type"] == "plan":
            await audit.record_plan(body.session_id, event["agents"])
        if (event["type"] == "reply" and "closed_card_id" in event) or event.get("code") == "ticket_pending":
            ticket_reported = True
        queue.put_nowait(event)

    async def produce() -> None:
        try:
            with audit.request_trace(trace_id):
                await orchestrator.run_turn(session, message, publish, message_id=body.message_id)
        except Exception as exc:
            logger.warning("Сбой хода %s (%s)", session.trace_id, type(exc).__name__)
            turn = session.ticket_turns.get(body.message_id) if body.message_id is not None else None
            if not ticket_reported and turn is not None and not turn.rejected:
                queue.put_nowait({"type": "error", "code": "ticket_pending", "detail": ticket_turns.PENDING_TEXT})
            else:
                queue.put_nowait({"type": "error", "detail": "Не удалось завершить ход. Попробуйте ещё раз."})
        finally:
            queue.put_nowait({"type": "done"})

    message_id = body.message_id
    if message_id is not None:
        session.processing_messages[message_id] += 1
    producer = asyncio.create_task(produce())
    try:
        while True:
            event = await queue.get()
            if "card_expires_at" in event:
                event = event.copy()
                remaining = cards.remaining_ttl(event.pop("card_expires_at"))
                if event["type"] == "card":
                    if remaining:
                        event["card"] = {**event["card"], "ttl_sec": remaining}
                    else:
                        event = {"type": "reply", "code": "confirmation_expired",
                                 "text": cards.EXPIRED_TEXT, "sources": []}
                elif not remaining:
                    # Приглашение подтвердить относится только к действующей карточке.
                    continue
            yield _frame(event)
            if event["type"] == "done":
                break
    finally:
        producer.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await producer
        finally:
            if message_id is not None:
                session.processing_messages[message_id] -= 1
                if session.processing_messages[message_id] == 0:
                    del session.processing_messages[message_id]


@app.post("/api/chat")
async def chat(body: ChatMessage) -> StreamingResponse:
    trace_id = f"tr_{uuid4().hex}"
    return StreamingResponse(_chat_events(body, trace_id), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Trace-Id": trace_id})
