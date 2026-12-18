"""Локальный MCP-сервер действий для учебного стенда."""
from __future__ import annotations

import json
import re
from collections.abc import Awaitable
from contextlib import asynccontextmanager

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette
from starlette.routing import Mount

from actions import service as actions
from actions.contracts import ACTION_ERROR_CODE, ActionError
from core import action_channel, attempts, config, demo, guardrail_client, internal_auth
from core.server_auth import make_mcp_server
from domain.actions import Operation

mcp = make_mcp_server("actions", resource=config.RESOURCES["actions"])


def _error(code: str, message: str, **hints) -> MCPError:
    exc = ActionError(code, message, **hints)
    return MCPError(code=ACTION_ERROR_CODE, message=code, data=exc.to_tool_result())


def _subject(*, write: bool = False) -> str:
    token = get_access_token()
    if token is None or token.subject is None:
        raise _error("denied", "Требуется действительный токен.", reason="invalid_token")
    if token.claims["role"] != "client" or (write and "tariffs:write" not in token.scopes):
        raise _error("denied", "В этой сессии изменения недоступны.", reason="no_write_permission")
    return token.subject


async def _tool_result(result: Awaitable[dict]) -> dict:
    try:
        return await result
    except ActionError as exc:
        raise MCPError(code=ACTION_ERROR_CODE, message=exc.code, data=exc.to_tool_result()) from exc


@mcp.tool()
async def prepare_tariff_change(tariff: str) -> dict:
    """Подготовить карточку смены тарифа."""
    sub = _subject()
    token = get_access_token()
    if "tariffs:write" not in token.scopes:
        # Разрешён ответ о собственном тарифе, но подготовка изменения закрыта.
        if "tariffs:read" in token.scopes and await actions.is_current_tariff(sub, tariff):
            raise _error("same_tariff", "Этот тариф уже подключён.")
        raise _error("denied", "В этой сессии изменения недоступны.", reason="no_write_permission")
    return await _tool_result(actions.prepare_tariff_change(sub, tariff))


@mcp.tool()
async def prepare_toggle_service(service: str, enabled: bool) -> dict:
    """Подготовить карточку включения или отключения услуги."""
    return await _tool_result(actions.prepare_toggle_service(_subject(write=True), service, enabled))


@mcp.tool()
async def prepare_contacts_update(phone: str | None = None, email: str | None = None) -> dict:
    """Подготовить карточку обновления телефона или почты."""
    return await _tool_result(actions.prepare_contacts_update(_subject(write=True), phone, email))


@mcp.tool()
async def execute_action(action: str, details_json: str, pending_id: str, idempotency_key: str) -> dict:
    """Учебная операция от имени владельца проверенного JWT."""
    sub = _subject(write=True)
    channel = action_channel.current.get()
    generation = channel.generation if channel else demo.generation()
    try:
        details = json.loads(details_json)
        if not isinstance(details, dict) or not pending_id.strip() or not idempotency_key.strip():
            raise ValueError
    except ValueError as exc:
        raise _error("bad_arguments", "Повреждены данные действия.") from exc
    if channel:
        if not attempts.matches(channel.attempt, generation, pending_id, idempotency_key,
                                Operation.from_payload(sub, action, details)):
            raise _error("denied", "Попытка не подтверждена.", reason="permission_missing")
    else:
        idempotency_key = "direct:" + idempotency_key
    guard = await guardrail_client.check(guardrail_client.payload_text(details), mode="output")
    if guard.failure:
        raise _error("denied", "Действие заблокировано проверкой безопасности.", reason=guard.failure,
                     category=guard.category)
    return await _tool_result(actions.execute_action(
        sub, action, details_json, idempotency_key, generation=generation,
        attempt=channel.attempt if channel else None,
    ))


@mcp.tool()
async def create_ticket(subject: str, note: str, idempotency_key: str | None = None,
                        execution_trace_id: str | None = None) -> dict:
    """Передать обращение абонента оператору."""
    sub = _subject()
    channel = action_channel.current.get()
    generation = channel.generation if channel else demo.generation()
    if not channel and idempotency_key:
        idempotency_key = "direct:" + idempotency_key
    guard = await guardrail_client.check(guardrail_client.payload_text((subject, note)), mode="input")
    if guard.failure:
        raise _error("denied", "Обращение заблокировано проверкой безопасности.", reason=guard.failure,
                     category=guard.category)
    return await _tool_result(actions.create_ticket(sub, subject, note, idempotency_key,
                                                   generation=generation, execution_trace_id=execution_trace_id))


@asynccontextmanager
async def lifespan(_: Starlette):
    async with mcp.session_manager.run():
        yield


async def _channel(ctx, call_next):
    if ctx.method != "tools/call":
        return await call_next(ctx)
    request = ctx.request
    if request is None:
        raise _error("denied", "Нет контекста запроса.", reason="invalid_channel")
    channel = None
    if request.url.path == "/internal-actions/mcp":
        attempt = request.headers.get(action_channel.ATTEMPT, "")
        generation = request.headers.get(action_channel.GENERATION, "")
        if (not internal_auth.authorized(request) or not re.fullmatch(r"[0-9]{1,18}", generation)
                or ((ctx.params or {}).get("name") != "create_ticket" and not re.fullmatch(r"[a-f0-9]{32}", attempt))):
            raise _error("denied", "Нет привязки запроса.", reason="invalid_channel")
        channel = action_channel.Channel(int(generation), attempt)
    elif request.url.path != "/actions/mcp" or any(
        name in request.headers for name in (internal_auth.HEADER, action_channel.ATTEMPT, action_channel.GENERATION)
    ):
        raise _error("denied", "Недопустимый канал.", reason="invalid_channel")
    with action_channel.current.set(channel):
        return await call_next(ctx)


mcp.middleware.append(_channel)
transport = mcp.streamable_http_app()
app = Starlette(routes=[Mount("/actions", app=transport), Mount("/internal-actions", app=transport)], lifespan=lifespan)
