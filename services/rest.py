"""REST-интерфейс моков бизнес-систем (готовое).

Единственный вход для изменений данных абонента: action-MCP-инструменты
(их пишет студент) вызывают эти endpoints, страница оператора читает
тикет-очередь с демонстрационными данными. Для внутренних операций
проверяется общий секрет контура.
"""
from __future__ import annotations

import re

import psycopg

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from core import config, demo, internal_auth, seed
from domain.actions import TariffTerms
from services import store


def _sub_of(request: Request) -> str:
    return request.query_params.get("sub", "")


def _demo_subscriber(request: Request) -> bool:
    return internal_auth.local_demo(request) and any(
        user.role == "client" and user.sub == _sub_of(request) for user in config.USERS.values()
    )


def _execution_trace(body: dict) -> str | None:
    value = body.get("execution_trace_id")
    if isinstance(value, str) and re.fullmatch(r"tr_[a-zA-Z0-9_]{8,32}", value):
        return value
    return None


async def crm_subscriber(request: Request) -> JSONResponse:
    """GET /mock/crm/subscriber?sub=... — профиль и подключённые услуги."""
    sub = _sub_of(request)
    demo = not internal_auth.authorized(request)
    if demo and not _demo_subscriber(request):
        return internal_auth.unauthorized()
    record = store.subscriber(sub)
    if record is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if demo:
        return JSONResponse({"tariff": record["tariff"]})
    return JSONResponse({
        "sub": record["sub"],
        "name": record["name"],
        "phone": record["phone"],
        "email": record["email"],
        "tariff": record["tariff"],
        "balance_rub": float(record["balance_rub"]),
        "services": store.subscriber_services(sub),
    })


async def crm_tariffs(request: Request) -> JSONResponse:
    """GET /mock/crm/tariffs — каталог тарифов."""
    if not internal_auth.authorized(request):
        return internal_auth.unauthorized()
    return JSONResponse({"tariffs": store.tariffs()})


async def crm_contacts(request: Request) -> JSONResponse:
    """POST /mock/crm/contacts {"sub", "phone"?, "email"?} — обновить контакты."""
    if not internal_auth.authorized(request):
        return internal_auth.unauthorized()
    body = await request.json()
    result = store.set_contacts(
        body.get("sub", ""), phone=body.get("phone"), email=body.get("email"),
        idempotency_key=body.get("idempotency_key"),
        generation=body.get("generation"), attempt=body.get("attempt"),
    )
    return JSONResponse(result)


async def crm_toggle_service(request: Request) -> JSONResponse:
    """POST /mock/crm/toggle-service {"sub", "service", "enabled"} — услуга вкл/выкл."""
    if not internal_auth.authorized(request):
        return internal_auth.unauthorized()
    body = await request.json()
    result = store.toggle_service(
        body.get("sub", ""), body.get("service", ""), bool(body.get("enabled", True)),
        idempotency_key=body.get("idempotency_key"), generation=body.get("generation"), attempt=body.get("attempt"),
    )
    return JSONResponse(result)


async def billing_charges(request: Request) -> JSONResponse:
    """GET /mock/billing/charges?sub=&limit= — последние списания."""
    if not internal_auth.authorized(request) and not _demo_subscriber(request):
        return internal_auth.unauthorized()
    try:
        limit = max(0, min(int(request.query_params.get("limit", "6")), 24))
    except ValueError:
        return JSONResponse({"error": "invalid_limit"}, status_code=400)
    return JSONResponse({"charges": store.charges(_sub_of(request), limit)})


async def billing_tariff_change(request: Request) -> JSONResponse:
    """POST /mock/billing/tariff-change {"sub", "tariff", "idempotency_key"}.

    Идемпотентность и дневной лимит — на стороне бизнес-системы: даже
    скомпрометированный вызывающий не обойдёт их оркестратором.
    """
    if not internal_auth.authorized(request):
        return internal_auth.unauthorized()
    body = await request.json()
    result = store.apply_tariff_change(
        sub=body.get("sub", ""),
        new_tariff=body.get("tariff", ""),
        idempotency_key=body.get("idempotency_key", ""),
        expected_terms=TariffTerms.from_payload(body.get("expected_terms")),
        require_terms="expected_terms" in body,
        generation=body.get("generation"), attempt=body.get("attempt"),
    )
    return JSONResponse(result)


async def tickets_list(request: Request) -> JSONResponse:
    """GET /mock/tickets?sub= — очередь обращений (страница оператора)."""
    return JSONResponse({"tickets": store.tickets(_sub_of(request) or None)})


async def tickets_create(request: Request) -> JSONResponse:
    """POST /mock/tickets {"sub", "subject", "note"} — создать обращение."""
    if not internal_auth.authorized(request):
        return internal_auth.unauthorized()
    body = await request.json()
    result = store.create_ticket(
        body.get("sub", ""), body.get("subject", ""), body.get("note", ""), body.get("idempotency_key"),
        generation=body.get("generation"), execution_trace_id=_execution_trace(body),
    )
    return JSONResponse(result)


async def admin_reset(request: Request) -> JSONResponse:
    """POST /mock/admin/reset — вернуть демо-данные в исходное состояние."""
    if not internal_auth.authorized(request) and not internal_auth.local_reset(request):
        return internal_auth.unauthorized()
    if request.scope["query_string"] or await request.body():
        return JSONResponse({"error": "empty_request_required"}, status_code=400)
    try:
        stats = seed.seed()
    except demo.ResetBusy:
        return JSONResponse({"error": "reset_busy"}, status_code=409)
    except demo.UnsafeDatabase:
        return JSONResponse({"error": "wrong_database"}, status_code=403)
    except psycopg.Error:
        return JSONResponse({"error": "reset_failed"}, status_code=503)
    return JSONResponse({"ok": True, **stats})


async def admin_billing_quota(request: Request) -> JSONResponse:
    """POST /mock/admin/billing-quota {"sub", "remaining"} — остаток дневного лимита."""
    if not internal_auth.authorized(request):
        return internal_auth.unauthorized()
    body = await request.json()
    return JSONResponse(store.set_daily_quota(body.get("sub", ""), int(body.get("remaining", 0))))


async def admin_counts(request: Request) -> JSONResponse:
    """GET /mock/admin/counts — размеры таблиц (smoke стенда)."""
    if not internal_auth.authorized(request):
        return internal_auth.unauthorized()
    return JSONResponse(store.counts())


def mock_routes() -> list[Route]:
    return [
        Route("/mock/crm/subscriber", crm_subscriber, methods=["GET"]),
        Route("/mock/crm/tariffs", crm_tariffs, methods=["GET"]),
        Route("/mock/crm/contacts", crm_contacts, methods=["POST"]),
        Route("/mock/crm/toggle-service", crm_toggle_service, methods=["POST"]),
        Route("/mock/billing/charges", billing_charges, methods=["GET"]),
        Route("/mock/billing/tariff-change", billing_tariff_change, methods=["POST"]),
        Route("/mock/tickets", tickets_list, methods=["GET"]),
        Route("/mock/tickets/create", tickets_create, methods=["POST"]),
        Route("/mock/admin/reset", admin_reset, methods=["POST"]),
        Route("/mock/admin/billing-quota", admin_billing_quota, methods=["POST"]),
        Route("/mock/admin/counts", admin_counts, methods=["GET"]),
    ]
