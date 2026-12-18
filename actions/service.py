"""Подготовка и исполнение действий поверх REST-моков."""
from __future__ import annotations

import json

import httpx

from actions.contracts import ActionError, normalize_email, normalize_phone, normalize_service, normalize_tariff
from core import config, internal_auth
from domain.actions import TariffTerms

SERVICE_CATALOG = ["Музыка", "Роуминг", "Антивирус"]


async def _subscriber(client: httpx.AsyncClient, sub: str) -> dict:
    response = await client.get("/mock/crm/subscriber", params={"sub": sub}, headers=internal_auth.headers())
    if response.status_code == 404:
        raise ActionError("not_found", "Абонент не найден.")
    response.raise_for_status()
    return response.json()


def _prepared(action: str, details: dict, rows: dict) -> dict:
    return {"ok": True, "action": action, "details": details, "view": {"rows": rows}}


async def is_current_tariff(sub: str, tariff: str) -> bool:
    async with httpx.AsyncClient(base_url=config.STAND_URL, trust_env=False) as client:
        subscriber = await _subscriber(client, sub)
    return subscriber["tariff"].casefold() == tariff.strip().casefold()


async def prepare_tariff_change(sub: str, tariff_raw: str) -> dict:
    async with httpx.AsyncClient(base_url=config.STAND_URL, trust_env=False) as client:
        subscriber = await _subscriber(client, sub)
        catalog = (await client.get("/mock/crm/tariffs", headers=internal_auth.headers())).raise_for_status().json()["tariffs"]
    name = normalize_tariff(tariff_raw, catalog)
    tariffs = {row["name"]: row for row in catalog}
    target, current = tariffs[name], tariffs[subscriber["tariff"]]
    if not target["available"]:
        raise ActionError("tariff_not_available", "Этот тариф недоступен для подключения.", tariff=name)
    if target["name"] == current["name"]:
        raise ActionError("same_tariff", "Этот тариф уже подключён.", tariff=name)
    before, after = current["price_rub"], target["price_rub"]
    terms = TariffTerms.from_payload({"current_tariff": current["name"], "target_tariff": name,
                                      "current_price": before, "target_price": after})
    if terms is None:
        raise ValueError("Каталог вернул некорректные условия тарифа")
    return _prepared("tariff_change", {"tariff": name, "expected_terms": terms.to_payload()}, {
        "Текущий тариф": current["name"], "Новый тариф": name,
        "Текущая плата": f"{before:g} ₽/мес.", "Новая плата": f"{after:g} ₽/мес.",
        "Разница": f"{after - before:+g} ₽/мес.",
    })


async def prepare_toggle_service(sub: str, service: str, enabled: bool) -> dict:
    name = normalize_service(service, SERVICE_CATALOG)
    async with httpx.AsyncClient(base_url=config.STAND_URL, trust_env=False) as client:
        subscriber = await _subscriber(client, sub)
    item = next((row for row in subscriber["services"] if row["service"] == name), None)
    if item is None:
        raise ActionError("unknown_service", "Услуга недоступна на этом номере.", service=name)
    if item["enabled"] == enabled:
        code = "service_already_on" if enabled else "service_already_off"
        message = "Услуга уже подключена." if enabled else "Услуга уже отключена."
        raise ActionError(code, message, service=name)
    return _prepared("service_toggle", {"service": name, "enabled": enabled}, {
        "Услуга": name, "Действие": "Подключить" if enabled else "Отключить",
        "Стоимость": f"{item['price_rub']:g} ₽/мес.",
    })


async def prepare_contacts_update(sub: str, phone: str | None = None, email: str | None = None) -> dict:
    if phone is None and email is None:
        raise ActionError("nothing_to_update", "Укажите новый телефон или адрес почты.")
    normalized = {}
    if phone is not None:
        normalized["phone"] = normalize_phone(phone)
    if email is not None:
        normalized["email"] = normalize_email(email)
    async with httpx.AsyncClient(base_url=config.STAND_URL, trust_env=False) as client:
        subscriber = await _subscriber(client, sub)
    details = {}
    for key, value in normalized.items():
        current = subscriber.get(key)
        if current:
            try:
                current = normalize_phone(current) if key == "phone" else normalize_email(current)
            except ActionError:
                pass  # Сохранённое ранее невалидное значение можно исправить.
        if current != value:
            details[key] = value
    if not details:
        raise ActionError("same_contacts", "Такие контакты уже сохранены.")
    labels = {"phone": "Телефон", "email": "Почта"}
    return _prepared("contacts_update", details, {labels[key]: value for key, value in details.items()})


async def execute_action(sub: str, action: str, details_json: str, idempotency_key: str, *,
                         generation: int, attempt: str | None = None) -> dict:
    try:
        details = json.loads(details_json)
    except ValueError as exc:
        raise ActionError("bad_arguments", "Повреждены данные действия.") from exc
    if not isinstance(details, dict):
        raise ActionError("bad_arguments", "Повреждены данные действия.")
    if (action == "tariff_change" and isinstance(details.get("tariff"), str) and idempotency_key
            and details.keys() <= {"tariff", "expected_terms"}):
        path = "/mock/billing/tariff-change"
        payload = {"tariff": details["tariff"], "idempotency_key": idempotency_key}
        if "expected_terms" in details:
            terms = details["expected_terms"]
            if (not isinstance(terms, dict) or set(terms) != {
                "current_tariff", "target_tariff", "current_price", "target_price",
            } or TariffTerms.from_payload(terms) is None):
                raise ActionError("bad_arguments", "Повреждены условия тарифа.")
            payload["expected_terms"] = details["expected_terms"]
    elif (action == "service_toggle" and isinstance(details.get("service"), str)
          and type(details.get("enabled")) is bool and details.keys() == {"service", "enabled"}):
        path = "/mock/crm/toggle-service"
        payload = {"service": normalize_service(details["service"], SERVICE_CATALOG),
                   "enabled": details["enabled"], "idempotency_key": idempotency_key}
    elif action == "contacts_update" and details and details.keys() <= {"phone", "email"} and all(
        isinstance(value, str) for value in details.values()
    ):
        path = "/mock/crm/contacts"
        payload = {"idempotency_key": idempotency_key}
        if "phone" in details:
            payload["phone"] = normalize_phone(details["phone"])
        if "email" in details:
            payload["email"] = normalize_email(details["email"])
    else:
        raise ActionError("bad_arguments", "Повреждены данные действия.")

    payload.update(generation=generation, attempt=attempt)
    async with httpx.AsyncClient(base_url=config.STAND_URL, trust_env=False) as client:
        return (await client.post(path, json={"sub": sub, **payload}, headers=internal_auth.headers())).raise_for_status().json()


async def create_ticket(sub: str, subject: str, note: str, idempotency_key: str | None = None, *,
                        generation: int, execution_trace_id: str | None = None) -> dict:
    if not subject.strip() or not note.strip():
        raise ActionError("bad_ticket", "Укажите тему и краткое описание обращения.")
    payload = {"generation": generation, "sub": sub, "subject": subject.strip(), "note": note.strip(), "idempotency_key": idempotency_key}
    if execution_trace_id is not None:
        payload["execution_trace_id"] = execution_trace_id
    async with httpx.AsyncClient(base_url=config.STAND_URL, trust_env=False) as client:
        return (await client.post("/mock/tickets/create", json=payload, headers=internal_auth.headers())).raise_for_status().json()
