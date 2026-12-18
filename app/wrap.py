"""Обёртки MCP-инструментов для агентов: вызов с JWT + учёт трейса.

Готовая основа: MCP-инструмент превращается в FunctionTool агента;
субъект вызова в Bearer-токене соединения; кривой JSON аргументов —
машинно-читаемый ответ модели, сессия не роняется; ошибка MCP-сервера
(MCPError, код + data с подсказками) — JSON tool-результат для модели.

"""
from __future__ import annotations

import json
from collections.abc import Mapping
from time import perf_counter

from agents import FunctionTool
from agents.run_context import RunContextWrapper
from mcp.shared.exceptions import MCPError

from actions.contracts import ACTION_ERROR_CODE, BUSINESS_RULE_CODES, PREPARE_ACTIONS
from app import audit, cards, guardrail_client, permissions
from app.sessions import Session
from app.ticket_turns import SubmitTicket
from core import action_channel
from domain.actions import escalation_key


async def call_mcp(session: Session, name: str, args: dict, *, ticket_key: str | None = None) -> dict:
    started = perf_counter()
    result = {"error": "interrupted"}
    try:
        if name == "create_ticket":
            guard = await guardrail_client.check_text(session, (args.get("subject"), args.get("note")), mode="output")
            if guard.failure:
                await audit.record_guard(session, name, guard.failure, key=ticket_key,
                                         detail="ticket_content", category=guard.category)
                result = {"error": guard.failure}
                return result
        result = await _call_mcp(session, name, args, ticket_key=ticket_key)
        if name == "create_ticket" and result.get("error") == "denied":
            reason = result.get("reason")
            if reason in {"guardrail_degraded", "guardrail_unsafe"}:
                if session.guard_state is not None:
                    session.guard_state.observe(guardrail_client.Verdict(
                        safe=False, category=result.get("category"), available=reason == "guardrail_unsafe",
                    ))
                await audit.record_guard(session, name, reason, key=ticket_key,
                                         detail="ticket_dispatch", category=result.get("category"))
                result = {"error": reason}
        if name == "search_kb" and isinstance(result.get("results"), list):
            safe_hits = []
            for hit in result["results"]:
                if not isinstance(hit, dict) or not isinstance(hit.get("text"), str):
                    continue
                guard = await guardrail_client.check(guardrail_client.payload_text(hit), mode="output")
                if guard.failure:
                    await audit.record_guard(session, name, guard.failure, detail="kb_content", category=guard.category)
                    if not guard.available:
                        if session.guard_state is not None:
                            session.guard_state.observe(guard)
                        result = {"error": guard.failure}
                        return result
                else:
                    safe_hits.append(hit)
            result = {"results": safe_hits}
        return result
    finally:
        if name not in PREPARE_ACTIONS:
            await audit.record_tool(
                audit.current_trace() or getattr(session, "trace_id", None), name,
                "error" if result.get("error") else "completed",
                round((perf_counter() - started) * 1000),
            )


async def _call_mcp(session: Session, name: str, args: dict, *, ticket_key: str | None) -> dict:
    session.note(name)
    channel = action_channel.current.get()
    if name == "execute_action" and not channel:
        return {"error": "denied", "reason": "permission_missing"}
    if name == "create_ticket":
        args = {**args, "idempotency_key": ticket_key or escalation_key(session.trace_id),
                "execution_trace_id": audit.current_trace() or session.trace_id}
        channel = action_channel.Channel(session.generation)
    try:
        with action_channel.current.set(channel):
            result = await session.pool.call(session.pool.resource_of(name), name, args)
        return result if isinstance(result, dict) else {"error": "bad_result"}
    except MCPError as exc:
        if name in PREPARE_ACTIONS or name in {"create_ticket", "execute_action"}:
            if exc.code != ACTION_ERROR_CODE:
                return {"error": "tool_failed"}
        data = exc.data if isinstance(exc.data, dict) else {}
        return {**data, "error": getattr(exc, "message", "tool_failed")[:60]}
    except Exception as exc:  # noqa: BLE001 — сбой MCP возвращается вызывающему как данные
        if name in PREPARE_ACTIONS or name in {"create_ticket", "execute_action"}:
            return {"error": "tool_failed"}
        return {"error": "tool_failed", "detail": str(exc)[:160]}


def visible_tool_names(session: Session) -> list[str]:
    if session.allowlist is None:
        return []
    return permissions.visible_tools(session.allowlist, session.pool.tool_names())


def wrap_mcp_tool(session: Session, name: str, *, fixed_args: dict | None = None,
                  submit_ticket: SubmitTicket | None = None, save_card: cards.SaveCard | None = None) -> FunctionTool:
    """Обёртка одного MCP-инструмента для агента этой сессии."""
    action_tool = name in PREPARE_ACTIONS or name == "create_ticket"
    schema = ({"type": "object", "properties": {}, "additionalProperties": False}
              if fixed_args is not None else session.pool.tool_schema(name))
    if name == "create_ticket":
        hidden = {"idempotency_key", "execution_trace_id"}
        schema = {**schema, "properties": {key: value for key, value in schema.get("properties", {}).items()
                                            if key not in hidden},
                  "required": [key for key in schema.get("required", []) if key not in hidden]}

    async def invoke(ctx: RunContextWrapper, input_json: str) -> str:
        started = perf_counter()
        try:
            args = json.loads((input_json or "").strip() or "{}")
            if not isinstance(args, dict):
                raise ValueError("Аргументы инструмента должны быть объектом")
        except (TypeError, ValueError):
            await audit.record_tool(audit.current_trace() or getattr(session, "trace_id", None), name, "bad_arguments",
                                    round((perf_counter() - started) * 1000))
            return json.dumps(
                {"error": "bad_arguments", "detail": "аргументы — не JSON; повтори вызов по схеме"},
                ensure_ascii=False,
            )
        allowlist = await session.refresh_permissions()
        admission = permissions.admit(allowlist, name, args)
        if not admission.allowed:
            await audit.record(session, PREPARE_ACTIONS.get(name, name), "denied", detail=admission.reason)
            await audit.record_tool(audit.current_trace() or getattr(session, "trace_id", None), name, "denied",
                                    round((perf_counter() - started) * 1000))
            return json.dumps({"error": "denied", "reason": admission.reason}, ensure_ascii=False)
        if fixed_args is not None:
            args = fixed_args.copy()
        if name in PREPARE_ACTIONS:
            session.text_pending_id = None
        if name == "create_ticket" and submit_ticket is not None:
            result = await submit_ticket(args)
        else:
            result = await call_mcp(session, name, args)
        pending_id = None
        if name in PREPARE_ACTIONS:
            action = PREPARE_ACTIONS[name]
            try:
                if result.get("ok") is True:
                    if (result.get("action") != action or not isinstance(result.get("details"), dict)
                            or not isinstance(result.get("view"), dict)):
                        raise ValueError("Action-MCP вернул некорректную карточку")
                    content = (result["details"], result["view"])
                    guard = await guardrail_client.check_text(session, content, mode="output")
                    draft = cards.draft(session, action, result["details"], result["view"])
                    decision = await session.pep.open(allowlist)
                    if decision.allowed:
                        decision = await session.pep.prepare(draft, guard.failure is None)
                    if guard.failure:
                        await audit.record_guard(session, action, guard.failure, detail="card_content",
                                                 category=guard.category)
                        return json.dumps({"error": guard.failure}, ensure_ascii=False)
                    if not decision.allowed:
                        await audit.record(session, action, "denied", key=f"{action}:{draft.pending_id}",
                                           detail=decision.reason)
                        return json.dumps({"error": "denied", "reason": decision.reason}, ensure_ascii=False)
                    guard = await guardrail_client.check_text(session, content, mode="output")
                    if guard.failure:
                        await audit.record_guard(session, action, guard.failure, detail="card_save",
                                                 category=guard.category)
                        return json.dumps({"error": guard.failure}, ensure_ascii=False)
                    try:
                        card = cards.create(session, draft) if save_card is None else save_card(draft)
                    except cards.ConfirmationExpired:
                        await audit.record(session, action, "expired", key=f"{action}:{draft.pending_id}",
                                           detail="card_save")
                        return json.dumps({"error": "confirmation_expired", "detail": cards.EXPIRED_TEXT},
                                          ensure_ascii=False)
                    pending_id = card.pending_id
                    result = {"card_created": True, "card": card.public_view(),
                              "next": "Карточка готова. Спроси подтверждение: да или нет."}
                elif result.get("error") not in {"tool_failed", "bad_result"}:
                    await audit.record(session, action, "rejected_by_contract", detail="prepare_rejected")
                else:
                    await audit.record(session, action, "error", detail="prepare_failed")
            except Exception:
                await audit.record(session, action, "error", detail="prepare_failed")
                raise
            finally:
                await audit.record_tool(
                    audit.current_trace() or getattr(session, "trace_id", None), name,
                    "prepared" if pending_id else "error",
                    round((perf_counter() - started) * 1000), pending_id=pending_id,
                )
        if action_tool and result.get("error") in {"tool_failed", "bad_result"}:
            raise RuntimeError("Action-MCP недоступен")
        if result.get("error") in BUSINESS_RULE_CODES:
            result["retryable"] = False
        return json.dumps(result, ensure_ascii=False)

    return FunctionTool(
        name=name,
        description=session.pool.tool_description(name),
        params_json_schema=schema,
        on_invoke_tool=invoke,
    )


def wrap_tools(
    session: Session, names: list[str], *, fixed_args: Mapping[str, dict] | None = None,
    submit_ticket: SubmitTicket | None = None,
    save_card: cards.SaveCard | None = None,
) -> list[FunctionTool]:
    """Собрать обёртки для перечня имён (какие имена давать — решает код)."""
    known = set(visible_tool_names(session))
    args_by_tool = fixed_args or {}
    return [wrap_mcp_tool(session, name, fixed_args=args_by_tool.get(name), submit_ticket=submit_ticket, save_card=save_card)
            for name in names if name in known]
