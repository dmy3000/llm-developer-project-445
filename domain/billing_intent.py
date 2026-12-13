"""Состав ответа по текущему вопросу о списаниях."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class BillingIntent:
    include_tariff: bool
    explain: bool | None


def billing_intent(message: str) -> BillingIntent:
    """История разрешает ссылки, а дополнительные данные запрашивает текущий вопрос."""
    text = message.casefold().replace("ё", "е")
    include_tariff = bool(re.search(
        r"\b(?:(?:како(?:й|го|му|м)|каков|назови(?:те)?|покажи(?:те)?|узнать)\b[^.!?]{0,40}\bтариф\b|"
        r"(?:мой|текущий)\s+тариф\b|\bтариф\s+у\s+меня\b)", text,
    ))
    refuses_explanation = re.search(
        r"\b(?:без\s+объяснени\w*|не\s+(?:объясняй\w*|объяснять|нужно\s+объяснять)|"
        r"причин\w*\s+не\s+(?:нужн\w*|указывай\w*))\b", text,
    )
    asks_reason = re.search(
        r"\b(?:почему|за\s+что|отчего|из[\s-]+за\s+чего|с\s+чем\s+связан\w*|"
        r"(?:объясни\w*|поясни\w*|укажи\w*|назови\w*)\s+(?:мне\s+)?причин\w*|"
        r"в\s+чем\s+причина|что\s+это\s+за\s+списание|"
        r"по\s+каким\s+правилам|правил[ао]\s+списания|как\s+(?:списыва\w*|начисля\w*))\b", text,
    )
    month_words = r"(?:\s+(?!и\b|а\b)[\w-]+)*"
    month_request = re.fullmatch(
        r"(?:в\s+каких|какие|назови(?:те)?|перечисли(?:те)?|покажи(?:те)?)\s+месяц\w*"
        rf"{month_words}(?:,\s*(?:в\s+которых|за\s+которые|когда)\b{month_words})?[?!.]*",
        text.strip(),
    )
    only_months = month_request or re.search(r"\bтолько\s+месяц\w*\b", text)
    explain = None
    if refuses_explanation:
        explain = False
    elif asks_reason:
        explain = True
    elif only_months:
        explain = False
    return BillingIntent(include_tariff=include_tariff, explain=explain)
