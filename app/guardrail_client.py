"""Проверка guardrail и безопасные сообщения для чата."""
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from core.guardrail_client import Verdict as Verdict
from core.guardrail_client import check as check
from core.guardrail_client import payload_text as payload_text

if TYPE_CHECKING:
    from app.sessions import Session

UNSAFE_TEXT = "Запрос или ответ не прошёл проверку безопасности. Переформулируйте запрос."
DEGRADED_TEXT = (
    "Проверка безопасности временно недоступна. Можно узнать текущий тариф и списания. "
    "Позвать оператора можно будет после восстановления проверки."
)


def failure_text(failure: str) -> str:
    return DEGRADED_TEXT if failure == "guardrail_degraded" else UNSAFE_TEXT


@dataclass
class GuardState:
    """Первый отказ закрывает запись до конца текущего хода."""
    verdict: Verdict | None = None

    @property
    def guard_ok(self) -> bool:
        return self.verdict is not None and self.verdict.failure is None

    def observe(self, verdict: Verdict) -> Verdict:
        if self.verdict is None or self.guard_ok:
            self.verdict = verdict
        return self.verdict


async def check_text(session: "Session", value: object, *, mode: Literal["input", "output"]) -> Verdict:
    state = getattr(session, "guard_state", None)
    if state is not None and state.verdict is not None and not state.guard_ok:
        return state.verdict
    verdict = await check(payload_text(value), mode=mode)
    return state.observe(verdict) if state is not None else verdict
