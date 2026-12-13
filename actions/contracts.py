"""Нормализация аргументов и машиночитаемые отказы действий."""
from __future__ import annotations

import re
from collections.abc import Iterable

ACTION_ERROR_CODE = -32002
PREPARE_ACTIONS = {
    "prepare_tariff_change": "tariff_change",
    "prepare_toggle_service": "service_toggle",
    "prepare_contacts_update": "contacts_update",
}
BUSINESS_RULE_CODES = frozenset({
    "same_tariff", "tariff_not_available", "service_already_on", "service_already_off",
    "same_contacts", "nothing_to_update", "daily_limit", "not_found",
})


class ActionError(Exception):
    def __init__(self, code: str, message: str, **hints: object):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hints = hints

    def to_tool_result(self) -> dict:
        return {**self.hints, "error": self.code, "detail": self.message}


def _catalog_match(raw: str, names: Iterable[str], prefix: str) -> str | None:
    cleaned = raw.strip().casefold().removeprefix(prefix + " ").strip(' «»"“”\'')
    return next((name for name in names if name.casefold() == cleaned), None)


def normalize_tariff(raw: str, catalog: list[dict]) -> str:
    name = _catalog_match(raw, (row["name"] for row in catalog), "тариф")
    if name is None:
        raise ActionError("unknown_tariff", "Не нашёл такой тариф.",
                          available=[row["name"] for row in catalog if row["available"]])
    return name


def normalize_service(raw: str, catalog: list[str]) -> str:
    name = _catalog_match(raw, catalog, "услуга")
    if name is None:
        raise ActionError("unknown_service", "Не нашёл такую услугу.", available=catalog)
    return name


def normalize_phone(raw: str) -> str:
    number = re.sub(r"[\s()-]", "", raw)
    if not re.fullmatch(r"(?:\+?7|8)[0-9]{10}", number):
        raise ActionError("bad_phone", "Укажите телефон из 11 цифр.", example="+7 900 000-00-00")
    return "+7" + number[-10:]


def normalize_email(raw: str) -> str:
    email = raw.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+", email):
        raise ActionError("bad_email", "Укажите корректный адрес почты.", example="name@example.ru")
    local, domain = email.rsplit("@", 1)
    return f"{local}@{domain.lower()}"
