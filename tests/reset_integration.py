"""Проверка изоляции на одноразовой БД. Запускать после setup на пяти процессах."""
import asyncio
import json
import os
import secrets
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from mcp.shared.exceptions import MCPError

from app import audit, cards, orchestrator, sessions
from core import action_channel, config, db, demo, internal_auth, policy_client, seed
from services import store
from tests.audit_integration import anna_session, prepare, tariff_writes

RESET = "/mock/admin/reset"


def snapshot():
    return (demo.generation(), db.fetchall("select sub,tariff,phone,email from subscribers order by sub"),
            db.fetchall("select sub,service,enabled from subscriber_services order by sub,service"),
            db.fetchall("select key,result from idempotency order by key"),
            db.fetchall("select pending_id,state from pending_cards order by pending_id"),
            db.fetchall("select id from tariff_change_log order by id"))


async def check_reset(client):
    auth = internal_auth.headers()
    protected = bool(os.environ.get("INTERNAL_SERVICE_TOKEN"))
    headers = auth if protected else {}
    assert (await client.post(RESET, headers=headers)).status_code == 200
    initial = snapshot()
    async with anna_session() as session:
        card = await prepare(session, "prepare_tariff_change", {"tariff": "Семейный"})
        key = f"{card.action}:{card.pending_id}"
        schema = session.pool.tool_schema("execute_action")
        names = {"action", "pending_id", "idempotency_key", "details_json"}
        assert set(schema["properties"]) == set(schema["required"]) == names
        args = dict(action=card.action, pending_id=card.pending_id, idempotency_key=key,
                    details_json=json.dumps({"tariff": "Игровой"}))

        async def execute(**changes):
            return await session.pool.call("actions", "execute_action", {**args, **changes})

        for channel in (action_channel.Channel(session.generation),
                        action_channel.Channel(session.generation, secrets.token_hex(16))):
            with action_channel.current.set(channel):
                try:
                    await execute()
                except MCPError as exc:
                    assert exc.data["reason"] in {"invalid_channel", "permission_missing"}
                else:
                    raise AssertionError("Нет ссылки на попытку")
        try:
            await execute(details_json=json.dumps({"tariff": "Игровой", "sub": "other"}))
        except MCPError as exc:
            assert exc.data["error"] == "bad_arguments"
        else:
            raise AssertionError("Принята подмена субъекта")
        assert not tariff_writes(session)
        assert (await execute())["outcome"] == "executed"
        assert (await execute())["outcome"] == "duplicate"
        assert (await execute(details_json=json.dumps(card.details)))["outcome"] == "idempotency_conflict"
        assert len(tariff_writes(session)) == 1
        assert db.fetchall("select key from idempotency") == [{"key": "direct:" + key}]
        assert cards.find(session, card.pending_id).state == "pending"
        assert (await session.pep.confirm(card, True)).allowed
        grant = (await session.pep.execute(card, True)).grant
        assert grant
        before = snapshot()
        for bad in ({"Origin": "http://localhost"}, {"Sec-Fetch-Site": "same-origin"},
                    {"Host": "localhost:1"}, {"Authorization": "invalid"}, {"Via": "proxy"},
                    {"X-Forwarded-For": "127.0.0.1"}, {internal_auth.HEADER: "invalid"}):
            assert (await client.post(RESET, headers=bad)).status_code == 401
        if protected:
            assert (await client.post(RESET)).status_code == 401
        assert (await client.post(RESET, headers=headers, content=b"{}")).status_code == 400
        assert (await client.post(RESET + "?target=x", headers=headers)).status_code == 400
        for exclusive in (False, True):
            with db.connect() as conn, conn.cursor() as cur:
                if exclusive:
                    demo.reset_lock(cur)
                else:
                    demo.write_lock(cur, session.generation)
                assert (await client.post(RESET, headers=headers)).status_code == 409
        with patch.object(seed, "_users", side_effect=RuntimeError("Сбой внутри seed")):
            try:
                seed.seed()
            except RuntimeError as exc:
                assert str(exc) == "Сбой внутри seed"
            else:
                raise AssertionError("Ожидался откат")
        assert snapshot() == before
        # Испорченная метка блокирует даже авторизованный сброс.
        original = db.fetchone("select stand_id from demo_owner")["stand_id"]
        db.execute("update demo_owner set stand_id=%s", (uuid4(),))
        try:
            assert (await client.post(RESET, headers=auth)).status_code == 403
        finally:
            db.execute("update demo_owner set stand_id=%s", (original,))
        assert snapshot() == before
        assert (await client.post(RESET, headers=headers)).status_code == 200
        assert snapshot() == (initial[0]+1, *initial[1:])
        assert not (await session.pep.execute(card, True)).allowed
        assert not (await policy_client.request("/claim", {
            "session_id": session.session_id, "grant": grant, "attempt_id": secrets.token_hex(16),
        })).allowed
        assert (await orchestrator.decide_card(session, card.pending_id, "yes"))["outcome"] == "not_found"
        assert sessions.get(session.session_id) is None
        await asyncio.sleep(0)
    # Первая миграция не должна присваивать существующие таблицы другой базы.
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("alter table public.demo_owner rename to unmarked_test")
        try:
            demo.provision(cur)
        except demo.UnsafeDatabase:
            pass
        else:
            raise AssertionError("Присвоена заполненная схема")
        finally:
            conn.rollback()
    assert snapshot() == (initial[0]+1, *initial[1:])
    print("Контракт, один эффект, изоляция ключа, запреты reset, откат, смена поколения — OK")


async def check_races(client):
    for point in ("/claim", "/start", "send"):
        async with anna_session() as session:
            card = await prepare(session, "prepare_tariff_change", {"tariff": "Игровой"})
            request, call = policy_client.request, orchestrator.call_mcp
            resets = []

            async def reset():
                (await client.post(RESET, headers=internal_auth.headers())).raise_for_status()
                resets.append(point)

            async def policy(path, payload):
                if path == point == "/claim":
                    await reset()
                result = await request(path, payload)
                if path == point == "/start":
                    assert result.allowed
                    await reset()
                return result

            async def send(*args):
                assert point == "send"
                await reset()
                return await call(*args)

            with (patch.object(policy_client, "request", side_effect=policy),
                  patch.object(orchestrator, "call_mcp", side_effect=send) as dispatch, audit.request_trace()):
                result = await orchestrator.decide_card(session, card.pending_id, "yes")
                assert result["outcome"] not in {"executed", "duplicate"}
                assert resets == [point] and dispatch.await_count == int(point == "send")
            assert not tariff_writes(session) and not db.fetchall("select key from idempotency")
            stale = store.create_ticket(session.user.sub, "test", "test", generation=session.generation)
            assert stale["error"] == "denied" and not db.fetchall("select id from tickets")
    print("Reset перед claim, после start и перед MCP, старый запрос обращения — OK")


async def uncertain():
    async with anna_session() as session:
        card = await prepare(session, "prepare_tariff_change", {"tariff": "Игровой"})
        with patch.object(orchestrator, "call_mcp", new_callable=AsyncMock,
                          return_value={"error": "tool_failed"}) as send:
            for _ in range(2):
                result = await orchestrator.decide_card(session, card.pending_id, "yes")
                assert result["pending"]
            send.assert_awaited_once()
        assert (await session.pep.status(card)).reason == "result_pending"
        assert not tariff_writes(session)
    print("Неизвестный результат после start — повторной отправки нет")


async def main():
    if not __debug__:
        raise RuntimeError("Нужны включённые проверки")
    demo.generation()
    async with httpx.AsyncClient(base_url=config.STAND_URL, trust_env=False) as client:
        await check_reset(client)
        await check_races(client)
        await uncertain()
        (await client.post(RESET, headers=internal_auth.headers())).raise_for_status()


if __name__ == "__main__":
    asyncio.run(main())
