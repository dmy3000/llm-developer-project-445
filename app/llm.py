"""Сборка агентов и учёт фактических вызовов модели."""
from __future__ import annotations

import json
import re
from time import perf_counter
from typing import Any, TypedDict

from agents import Agent, AgentOutputSchema, Runner, Tool, ToolCallItem, ToolCallOutputItem

from app import audit, llm_pool
from core import config


class ToolResult(TypedDict):
    name: str
    arguments: Any
    output: Any


class AgentRun(TypedDict):
    report: str
    tools: list[ToolResult]
    seconds: float


def build_agent(
    name: str, instructions: str, tools: list[Tool] | None = None, output_type: type | None = None,
) -> Agent:
    return Agent(
        name=name,
        instructions=instructions,
        tools=tools or [],
        model=config.MODEL_NAME or config.setup_model(),
        output_type=AgentOutputSchema(output_type, strict_json_schema=False) if output_type else None,
    )


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


async def run_metered(agent: Agent, task, *, max_turns: int, trace_id: str | None = None):
    started = perf_counter()
    result = None
    with llm_pool.meter() as attempts:
        try:
            result = await Runner.run(agent, task, max_turns=max_turns)
            return result
        finally:
            trace = trace_id or audit.current_trace()
            name = getattr(agent, "name", "") or ""
            for call in attempts:
                await audit.record_llm(trace, name, call.model, call.input_tokens, call.output_tokens,
                                       call.latency_ms, provider=call.provider, price=call.price, outcome=call.outcome)
            if not attempts and not config.LLM_SECONDARY_BASE_URL:
                usage = getattr(getattr(result, "context_wrapper", None), "usage", None)
                model = getattr(agent, "model", None)
                await audit.record_llm(
                    trace, name, model if isinstance(model, str) else config.MODEL_NAME,
                    getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None),
                    round((perf_counter() - started) * 1000), outcome="ok" if result is not None else "error",
                )


async def run_agent(agent: Agent, task: str, *, trace_id: str = "") -> AgentRun:
    started = perf_counter()
    result = await run_metered(agent, task, max_turns=6, trace_id=trace_id)
    calls = {
        item.call_id: item for item in result.new_items
        if isinstance(item, ToolCallItem) and item.call_id and item.tool_name
    }
    tools: list[ToolResult] = []
    for item in result.new_items:
        if isinstance(item, ToolCallOutputItem) and item.call_id in calls:
            call = calls[item.call_id]
            raw = call.raw_item
            arguments = raw.get("arguments") if isinstance(raw, dict) else getattr(raw, "arguments", None)
            tools.append({"name": call.tool_name, "arguments": _decode(arguments), "output": _decode(item.output)})
    report = result.final_output_as(str, raise_if_incorrect_type=True)
    # LM Studio может вернуть служебный блок Gemma внутри обычного текста.
    report = re.sub(r"<\|channel>thought.*?(?:<channel\|>|\Z)", "", report, flags=re.DOTALL).strip()
    # После фильтрации статей модель иногда оставляет только служебный блок.
    # Редактор всё ещё может опираться на проверенные результаты поиска.
    if not report and any(t["name"] == "search_kb" and isinstance(t["output"], dict)
                          and isinstance(t["output"].get("results"), list) for t in tools):
        report = "Используй только доступные статьи. Если правила нет, сообщи, что оно не подтверждено."
    if not report:
        raise ValueError("Агент не вернул итоговый текст")
    return {"report": report, "tools": tools, "seconds": perf_counter() - started}
