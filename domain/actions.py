"""Условия подтверждения и повтор исполнения операций."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str = ""
    grant: str | None = None
    expires_at: float | None = None
    retry_ref: str | None = None


TARIFF_REFUSALS = frozenset({
    "not_found", "stale_terms", "same_tariff", "tariff_not_available", "daily_limit", "unknown_tariff",
})


@dataclass(frozen=True)
class TariffTerms:
    current_tariff: str
    target_tariff: str
    current_price: Decimal
    target_price: Decimal

    @classmethod
    def from_payload(cls, payload: object) -> TariffTerms | None:
        if not isinstance(payload, dict):
            return None
        current, target = payload.get("current_tariff"), payload.get("target_tariff")
        if not isinstance(current, str) or not current or not isinstance(target, str) or not target:
            return None
        try:
            before = Decimal(str(payload.get("current_price")))
            after = Decimal(str(payload.get("target_price")))
        except InvalidOperation:
            return None
        if not before.is_finite() or not after.is_finite() or before < 0 or after < 0:
            return None
        return cls(current, target, before, after)

    def to_payload(self) -> dict[str, str]:
        return {"current_tariff": self.current_tariff, "target_tariff": self.target_tariff,
                "current_price": format(self.current_price.normalize(), "f"),
                "target_price": format(self.target_price.normalize(), "f")}

    def matches(self, actual: TariffTerms, *, target_available: bool) -> bool:
        return target_available and self == actual


def tariff_change_refusal(actual: TariffTerms, *, expected: TariffTerms | None,
                          require_terms: bool, target_available: bool, used: int, limit: int) -> dict | None:
    if require_terms and (expected is None or not expected.matches(actual, target_available=target_available)):
        return {"outcome": "stale_terms"}
    if actual.current_tariff == actual.target_tariff:
        return {"outcome": "same_tariff", "current": actual.current_tariff}
    if not target_available:
        return {"outcome": "tariff_not_available", "tariff": actual.target_tariff}
    if used >= limit:
        return {"outcome": "daily_limit", "limit": limit}
    return None


@dataclass(frozen=True)
class Operation:
    sub: str
    action: str
    request_hash: str

    @classmethod
    def from_payload(cls, sub: str, action: str, payload: dict) -> Operation:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return cls(sub, action, hashlib.sha256(encoded.encode()).hexdigest())

    @classmethod
    def from_card(cls, sub: str, action: str, details: dict) -> Operation:
        """Привести поля карточки к формату квитанций бизнес-системы."""
        if action == "tariff_change":
            terms = TariffTerms.from_payload(details.get("expected_terms"))
            details = {"target": details["tariff"], "require_terms": "expected_terms" in details,
                       "expected_terms": terms.to_payload() if terms else None}
        elif action == "contacts_update":
            details = {"phone": details.get("phone"), "email": details.get("email")}
        return cls.from_payload(sub, action, details)

    def accepts_receipt(self, sub: str, action: str, request_hash: str | None) -> bool:
        # У результатов, сохранённых до добавления отпечатка, сохраняем возможность повтора.
        return self.sub == sub and self.action == action and request_hash in (None, self.request_hash)


def escalation_key(turn_id: str) -> str:
    return f"ticket:{turn_id}"


@dataclass(frozen=True)
class TicketRequest:
    key: str
    message_hash: str
    subject: str
    note: str
    pending_id: str | None

    @classmethod
    def for_turn(cls, turn_id: str, message: str, subject: str, note: str,
                 pending_id: str | None) -> TicketRequest:
        return cls(escalation_key(turn_id), cls._digest(message), subject.strip(), note.strip(), pending_id)

    def matches_message(self, message: str) -> bool:
        return self.message_hash == self._digest(message)

    @staticmethod
    def _digest(message: str) -> str:
        return hashlib.sha256(message.strip().encode()).hexdigest()
