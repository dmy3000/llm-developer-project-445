"""Ответ по проверенным строкам биллинга и фрагментам базы знаний."""
from __future__ import annotations

import re
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.editor import article_hits
from app.guardrail_client import DEGRADED_TEXT
from app.planner import BillingQuery, MONTH_PATTERN
from app.sessions import Session
from app.wrap import call_mcp
from domain.billing_intent import billing_intent

CHARGE_LIMIT = 24
NUMERIC_PERIOD = re.compile(r"(?<![\w-])[0-9]{4}-[0-9]{1,2}(?:-[0-9]{1,2})?(?![\w-])")
NUMERIC_RANGE = re.compile(r"(?<![\w-])[0-9]{4}-[0-9]{2}\s*[-–—]\s*[0-9]{4}-[0-9]{2}(?![\w-])")
CHARGE_VERB = r"спис(?:али|ывали)"
CHARGE_REQUEST = re.compile(rf"\b(?:{CHARGE_VERB}|списани\w*|начислени\w*)\b", re.IGNORECASE)
MONTHS = (
    "январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
    "сентябрь", "октябрь", "ноябрь", "декабрь",
)
MONTH_FORMS = (
    r"январ[ьяею]", r"феврал[ьяею]", r"март[аеу]?", r"апрел[ьяею]", r"ма[йеяю]",
    r"июн[ьяею]", r"июл[ьяею]", r"август[аеу]?", r"сентябр[ьяею]", r"октябр[ьяею]",
    r"ноябр[ьяею]", r"декабр[ьяею]",
)

# Для каждого типа строки допускаем только относящийся к ней фрагмент статьи.
RULES = {
    "тариф": (
        "абонентская плата списание тариф расчётный период",
        {"charge_rules": "Абонентская плата списывается 1-го числа расчётного периода за весь период вперёд."},
    ),
    "услуга": (
        "правила списания за услугу дневная тарификация пропорционально активным дням",
        {
            "services_rules": "Плата за услугу списывается ежедневно, пропорционально дням, когда услуга была активна.",
            "charge_rules": "Услуги подключаются с дневной тарификацией: стоимость делится на дни месяца и списывается ежедневно до конца периода.",
        },
    ),
}


class Charge(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    month: str = Field(pattern=MONTH_PATTERN)
    label: str = Field(min_length=1)
    amount_rub: Decimal = Field(allow_inf_nan=False)


class Tariff(BaseModel):
    tariff: str = Field(min_length=1)
    price_rub: Decimal | None = Field(default=None, allow_inf_nan=False)
    includes: str | None = None


CHARGES = TypeAdapter(list[Charge])


def _month_name(month: str) -> str:
    year, number = month.split("-")
    return f"{MONTHS[int(number) - 1]} {year} года"


def _rubles(amount: Decimal) -> str:
    number = format(amount, "f")
    if "." in number:
        number = number.rstrip("0").rstrip(".")
    return f"{number.replace('.', ',')} ₽"


def is_charge_range_request(message: str) -> bool:
    return bool(CHARGE_REQUEST.search(message) and NUMERIC_RANGE.search(message))


def with_explicit_month(query: BillingQuery, message: str) -> BillingQuery:
    unclear = {"period_unclear": True}
    if NUMERIC_RANGE.search(message):
        return query.model_copy(update=unclear)
    named = [number for number, form in enumerate(MONTH_FORMS, 1)
             if re.search(rf"\b{form}\b", message, flags=re.IGNORECASE)]
    numeric = set(NUMERIC_PERIOD.findall(message))
    if len(named) > 1 or len(numeric) > 1:
        return query.model_copy(update=unclear)
    if numeric:
        month = numeric.pop()
        if not re.fullmatch(MONTH_PATTERN, month):
            return query.model_copy(update=unclear)
        if named and month[-2:] != f"{named[0]:02d}":
            return query.model_copy(update=unclear)
    else:
        month = None

    if named:
        number = named[0]
        form = MONTH_FORMS[number - 1]
        years = set(re.findall(rf"\b{form}\s+((?:19|20)\d{{2}})\b(?![-–]|\s*(?:₽|руб))",
                               message, flags=re.IGNORECASE))
        if len(years) > 1:
            return query.model_copy(update=unclear)
        if years:
            named_month = f"{years.pop()}-{number:02d}"
            if month is not None and month != named_month:
                return query.model_copy(update=unclear)
            month = named_month

    if month is not None:
        return query.model_copy(update={"month": month, "month_of_year": None, "period_unclear": False})
    if not named:
        return query

    # Месяц без года сверяется с доступными строками, а не с догадкой модели.
    if re.search(rf"\b(?:в|за)\s+{form}\b", message, flags=re.IGNORECASE):
        return query.model_copy(update={"month": None, "month_of_year": number, "period_unclear": False})
    return query


def _charges(raw: dict, query: BillingQuery) -> list[Charge] | None:
    if "error" in raw:
        return None
    try:
        rows = CHARGES.validate_python(raw.get("charges"))
    except ValidationError:
        return None
    return [row for row in rows
            if (query.amount_rub is None or row.amount_rub == query.amount_rub)
            and (query.month is None or row.month == query.month)
            and (query.month_of_year is None or int(row.month[-2:]) == query.month_of_year)]


async def _verified_rules(session: Session, rows: list[Charge]) -> dict[str, list[str]]:
    rules: dict[str, list[str]] = {}
    labels = {}
    for row in rows:
        kind = row.label.lower().split()[0]
        labels.setdefault(kind, row.label)
    for kind, label in labels.items():
        if kind not in RULES:
            continue
        query, excerpts = RULES[kind]
        result = await call_mcp(session, "search_kb", {"query": f"{label} {query}", "limit": 5})
        hits = article_hits(result)
        for source, excerpt in excerpts.items():
            if any(excerpt in article for article in hits.get(source, [])):
                rules.setdefault(source, []).append(excerpt)
                break
    return rules


async def read_degraded(session: Session, message: str) -> dict:
    include_tariff = billing_intent(message).include_tariff
    include_charges = bool(CHARGE_REQUEST.search(message))
    if not (include_tariff or include_charges):
        return {"type": "reply", "text": DEGRADED_TEXT, "sources": []}
    query = with_explicit_month(BillingQuery(include_tariff=include_tariff), message)
    if query.period_unclear:
        return {"type": "reply", "text": "Уточните месяц и год списания.", "sources": []}
    amounts = set(re.findall(
        r"\b(\d{1,9}(?:[.,]\d{1,2})?)\s*(?:₽|руб\w*\b)|"
        rf"\b{CHARGE_VERB}\s+(\d{{1,9}}(?:[.,]\d{{1,2}})?)(?![\d.,])",
        NUMERIC_PERIOD.sub(" ", message), re.IGNORECASE,
    ))
    values = {Decimal((explicit or implicit).replace(",", ".")) for explicit, implicit in amounts}
    if len(values) > 1:
        return {"type": "reply", "text": "Уточните сумму списания.", "sources": []}
    query = query.model_copy(update={"amount_rub": next(iter(values), None)})
    event, _ = await read_billing(session, query, include_charges=include_charges, degraded=True)
    return event


async def read_billing(session: Session, query: BillingQuery, *, include_charges: bool = True,
                       degraded: bool = False) -> tuple[dict, list[dict]]:
    text = []
    failures = []
    facts = []
    if query.include_tariff:
        raw = await call_mcp(session, "get_my_tariff", {})
        try:
            tariff = Tariff.model_validate(raw) if "error" not in raw else None
        except ValidationError:
            tariff = None
        if tariff is None:
            failures.append("Получить текущий тариф не удалось.")
        else:
            price = f", {_rubles(tariff.price_rub)}" if tariff.price_rub is not None else ""
            includes = f" Входит {tariff.includes.rstrip('. ')}." if tariff.includes and not degraded else ""
            text.append(f"Ваш текущий тариф — {tariff.tariff}{price}.{includes}")
            facts.append({"tool": "get_my_tariff", "result": tariff.model_dump(mode="json")})

    rules = {}
    if include_charges:
        raw = await call_mcp(session, "list_my_charges", {"limit": CHARGE_LIMIT})
        charges = _charges(raw, query)
        if charges is None:
            failures.append("Проверить списания не удалось.")
        elif query.month_of_year is not None and len({row.month for row in charges}) != 1:
            text.append("Уточните год списания.")
        else:
            facts.append({"tool": "list_my_charges", "result": {
                "charges": CHARGES.dump_python(charges, mode="json"),
            }})
            if not charges:
                amount = f" на {_rubles(query.amount_rub)}" if query.amount_rub is not None else ""
                month = f" за {_month_name(query.month)}" if query.month else ""
                text.append(f"В доступной выборке{month} списание{amount} не найдено.")
            else:
                for row in charges:
                    label = "" if degraded else f", {row.label}"
                    text.append(f"{_month_name(row.month)} — {_rubles(row.amount_rub)}{label}.")
                if query.explain:
                    rules = await _verified_rules(session, charges)
                    if not rules:
                        failures.append("Правило списания подтвердить не удалось.")

    if not text:
        return {"type": "error", "detail": " ".join(failures)}, facts
    paragraphs = [*text, *(rule for excerpts in rules.values() for rule in excerpts), *failures]
    if degraded:
        paragraphs.append(DEGRADED_TEXT)
    return {"type": "reply", "text": "\n\n".join(paragraphs), "sources": list(rules)}, facts
