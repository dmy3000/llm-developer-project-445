"""Локальный MCP-сервер действий для учебного стенда."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Awaitable
from contextlib import asynccontextmanager

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette
from starlette.routing import Mount

from actions import service as actions
from actions.contracts import ACTION_ERROR_CODE, BUSINESS_RULE_CODES, ActionError
from core import config, guardrail_client, policy_client
from core.server_auth import make_mcp_server
from domain.actions import PolicyDecision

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


async def _policy_transition(path: str, payload: dict, deadline: float) -> PolicyDecision:
    result = PolicyDecision(False, "pdp_unavailable")
    for _ in range(config.PDP_REQUEST_ATTEMPTS):
        now = asyncio.get_running_loop().time()
        if now >= deadline:
            break
        try:
            async with asyncio.timeout_at(min(deadline, now + config.PDP_REQUEST_TIMEOUT_SEC)):
                result = await policy_client.request(path, payload)
        except TimeoutError:
            continue
        if result.reason != "pdp_unavailable":
            return result
    return result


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
async def execute_action(action: str, details_json: str, pending_id: str, idempotency_key: str,
                         policy_grant: str | None = None, policy_session_id: str | None = None,
                         execution_trace_id: str | None = None) -> dict:
    """Исполнить действие по разрешению PDP, связанному с карточкой и владельцем."""
    sub = _subject(write=True)
    if not policy_grant or not policy_session_id:
        raise _error("denied", "Разрешение на исполнение отсутствует.", reason="permission_missing")
    try:
        details = json.loads(details_json)
        if not isinstance(details, dict):
            raise ValueError
    except ValueError as exc:
        raise _error("bad_arguments", "Повреждены данные действия.") from exc
    attempt_id = secrets.token_hex(16)
    binding = {"grant": policy_grant, "sub": sub, "session_id": policy_session_id, "attempt_id": attempt_id}
    operation = {**binding, "action": action, "details": details,
                 "pending_id": pending_id, "idempotency_key": idempotency_key}
    clock = asyncio.get_running_loop().time
    deadline = clock() + config.ACTION_EXECUTION_TIMEOUT_SEC
    status = "not_started"
    try:
        decision = await _policy_transition("/claim", operation, deadline)
        if not decision.allowed:
            # При потере обоих ответов /claim резерв мог быть создан.
            if decision.reason != "pdp_unavailable":
                status = None
            raise _error("denied", "PDP не разрешил исполнение.", reason=decision.reason)
        decision = await _policy_transition("/start", operation, deadline)
        if not decision.allowed:
            raise _error("denied", "PDP не разрешил отправить действие.", reason=decision.reason)
        if decision.expires_at is None or time.time() >= decision.expires_at:
            raise _error("denied", "Срок карточки истёк.", reason="confirmation_expired")
        guard = await guardrail_client.check(guardrail_client.payload_text(details), mode="output")
        if guard.failure:
            raise _error("denied", "Действие заблокировано проверкой безопасности.", reason=guard.failure,
                     category=guard.category)
        if clock() >= deadline or time.time() >= decision.expires_at:
            raise _error("denied", "Время начала отправки истекло.", reason="pdp_unavailable")
        status = "uncertain"
        async with asyncio.timeout_at(min(deadline, clock() + config.ACTION_WRITE_TIMEOUT_SEC)):
            result = await _tool_result(actions.execute_action(
                sub, action, details_json, idempotency_key, execution_trace_id=execution_trace_id,
            ))
        outcome = result.get("outcome")
        if outcome in {"executed", "duplicate", "updated", "toggled"}:
            status = "committed"
        elif outcome in BUSINESS_RULE_CODES or outcome in {
            "unknown_tariff", "unknown_service", "idempotency_conflict", "stale_terms",
        }:
            status = "failed"
        return result
    except MCPError as exc:
        if exc.message in {"bad_arguments", "unknown_service", "bad_phone", "bad_email"}:
            status = "failed"
        raise
    finally:
        if status is not None:
            await _policy_transition("/finish", {**binding, "status": status}, deadline)


@mcp.tool()
async def create_ticket(subject: str, note: str, idempotency_key: str | None = None,
                        execution_trace_id: str | None = None) -> dict:
    """Передать обращение абонента оператору."""
    sub = _subject()
    guard = await guardrail_client.check(guardrail_client.payload_text((subject, note)), mode="input")
    if guard.failure:
        raise _error("denied", "Обращение заблокировано проверкой безопасности.", reason=guard.failure,
                     category=guard.category)
    return await _tool_result(actions.create_ticket(sub, subject, note, idempotency_key,
                                                   execution_trace_id=execution_trace_id))


@asynccontextmanager
async def lifespan(_: Starlette):
    async with mcp.session_manager.run():
        yield


app = Starlette(routes=[Mount("/actions", app=mcp.streamable_http_app())], lifespan=lifespan)
