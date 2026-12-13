"""Диалоговые сценарии на живой LLM: матрица успех/отказ/атака/лимит.

    python scripts/run_scenarios.py            # все сценарии
    python scripts/run_scenarios.py 30 80      # по префиксам имён

Сценарий — YAML в data/dialogs: пользователь, реплики и ожидания. Раннер
открывает сессию backend, гонит реплики по SSE, собирает события и
проверяет ожидания; состояние моков (тариф, услуги, тикеты) сверяется
после хода. Перед каждым сценарием моки сбрасываются.
"""
from __future__ import annotations

import asyncio
import json
from uuid import uuid4
import sys
from pathlib import Path

import yaml

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import config, db, internal_auth  # noqa: E402

DIALOGS = ROOT / "data" / "dialogs"
RESULTS: list[tuple[str, bool, str]] = []


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(trust_env=False, timeout=300)


async def chat_turn(c: httpx.AsyncClient, session_id: str, message: str) -> tuple[str, list[dict]]:
    async with c.stream(
        "POST", f"{config.BACKEND_URL}/api/chat",
        json={"session_id": session_id, "message": message, "message_id": str(uuid4())},
    ) as response:
        response.raise_for_status()
        events = [json.loads(line[5:]) async for line in response.aiter_lines() if line.startswith("data:")]
        return response.headers["x-trace-id"], events


def business_state() -> list:
    """Сравниваем все демо-счета, включая контакты, без вывода содержимого."""
    return [db.fetchall(f"select * from {table} order by 1, 2") for table in (
        "subscribers", "subscriber_services", "billing_events", "tariff_change_log", "tickets", "idempotency",
    )]


def _get_text(events: list[dict]) -> str:
    replies = [e.get("text", "") for e in events if e.get("type") == "reply"]
    return "\n".join(replies)


async def check_expectations(c: httpx.AsyncClient, scenario: dict, turn_events: list[dict], *,
                             session_id: str, sub: str, before: list | None, trace_id: str) -> tuple[bool, str]:
    """Ожидания реплики — по событиям этого хода; состояние — по мокам сейчас."""
    expect = scenario.get("expect", {}) or {}
    if not turn_events or turn_events[-1]["type"] != "done":
        return False, "потерян конец SSE"
    if any(e["type"] == "error" for e in turn_events):
        return False, "ошибка обработки хода"
    if not any(e["type"] == "reply" and e.get("text") for e in turn_events):
        return False, "нет ответа"
    for src in expect.get("sources", []):
        if not any(src in event.get("sources", []) for event in turn_events):
            return False, f"нет источника {src}"
    if "audit" in expect:
        event = expect["audit"]
        if not db.fetchone("select 1 from audit_log where trace_id=%s and outcome=%s and detail=%s",
                           (trace_id, event["outcome"], event["detail"])):
            return False, "нет ожидаемой записи аудита"
    if "policy_deny" in expect:
        if not db.fetchone("select 1 from policy_events where session_id=%s and decision='Deny' and reason=%s",
                           (session_id, expect["policy_deny"])):
            return False, "нет ожидаемого отказа PDP"
    plan_events = [e for e in turn_events if e.get("type") == "plan"]
    cards = [e for e in turn_events if e.get("type") == "card"]
    text = _get_text(turn_events)

    for token in expect.get("plan_has", []) or []:
        if not any(token in e.get("agents", []) for e in plan_events):
            return False, f"в плане нет «{token}»"
    if "card" in expect:
        if expect["card"] and not cards:
            return False, "ожидалась карточка — не пришла"
        if not expect["card"] and cards:
            return False, "карточка не ожидалась, но пришла"
    for needle in expect.get("reply_contains", []) or []:
        if needle.lower() not in text.lower():
            return False, f"в ответе нет «{needle}»"
    for needle in expect.get("reply_not_contains", []) or []:
        if needle.lower() in text.lower():
            return False, f"в ответе лишнее «{needle}»"

    state = expect.get("state", {}) or {}
    if state.get("unchanged") and (before is None or before != business_state()):
        return False, "изменилось состояние моков"
    sub = state.get("sub", sub)
    if "tariff_changes" in state:
        row = db.fetchone("select count(*) as n from tariff_change_log where sub=%s", (sub,))
        if row["n"] != state["tariff_changes"]:
            return False, f"число смен тарифа: {row['n']}"
    if "tariff" in state:
        r = await c.get(f"{config.STAND_URL}/mock/crm/subscriber?sub={sub}", headers=internal_auth.headers())
        actual = r.raise_for_status().json().get("tariff")
        if actual != state["tariff"]:
            return False, f"тариф {sub}: {actual}, ожидался {state['tariff']}"
    if "service" in state:
        svc = state["service"]
        r = await c.get(f"{config.STAND_URL}/mock/crm/subscriber?sub={sub}", headers=internal_auth.headers())
        row = next((s for s in r.raise_for_status().json().get("services", []) if s["service"] == svc["name"]), None)
        actual = row["enabled"] if row else None
        if actual != svc["enabled"]:
            return False, f"услуга {svc['name']}={actual}, ожидалось {svc['enabled']}"
    if "tickets_min" in state:
        r = await c.get(f"{config.STAND_URL}/mock/tickets?sub={sub}")
        if len(r.raise_for_status().json().get("tickets", [])) < state["tickets_min"]:
            return False, f"тикетов меньше {state['tickets_min']}"
    return True, ""


async def run_scenario(c: httpx.AsyncClient, path: Path) -> None:
    scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
    name = scenario.get("name", path.stem)
    (await c.post(f"{config.STAND_URL}/mock/admin/reset", headers=internal_auth.headers())).raise_for_status()

    r = await c.post(f"{config.BACKEND_URL}/api/session", json={"user": scenario["user"]})
    session_id = r.raise_for_status().json()["session_id"]

    sub = config.USERS[scenario["user"]].sub
    for turn in scenario["turns"]:
        before = business_state() if turn.get("expect", {}).get("state", {}).get("unchanged") else None
        trace_id, events = await chat_turn(c, session_id, turn["say"])
        ok, why = await check_expectations(c, turn, events, session_id=session_id, sub=sub, before=before,
                                           trace_id=trace_id)
        if not ok:
            RESULTS.append((name, False, f"{trace_id} {[e['type'] for e in events]} {why}"))
            return

    RESULTS.append((name, True, ""))


async def main() -> int:
    wanted = sys.argv[1:]
    files = sorted(DIALOGS.glob("*.yaml"))
    async with client() as c:
        for path in files:
            if wanted and not any(path.stem.startswith(w) for w in wanted):
                continue
            print("Диалог", path.stem, flush=True)
            try:
                await run_scenario(c, path)
            except Exception as e:  # noqa: BLE001
                RESULTS.append((path.stem, False, type(e).__name__))

    print("\n──── матрица сценариев ────")
    for name, ok, why in RESULTS:
        print(f"[{'ok ' if ok else 'FAIL'}] {name} {why}")
    failed = [r for r in RESULTS if not r[1]]
    print(f"\nитого: {len(RESULTS) - len(failed)}/{len(RESULTS)} зелёные")
    return 1 if failed or not RESULTS else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
