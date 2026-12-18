"""Метаданные доверенного соединения. У каждого вызова свой контекст."""
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class Channel:
    generation: int
    attempt: str = ""


current: ContextVar[Channel | None] = ContextVar("action_channel", default=None)
GENERATION = "X-Demo-Generation"
ATTEMPT = "X-Action-Attempt"
