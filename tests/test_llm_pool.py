"""Политика смены провайдера без сети и без запуска инструментов."""
from __future__ import annotations

import asyncio
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError

from app import audit, llm, llm_pool


def status(code):
    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    return APIStatusError("ошибка", response=httpx.Response(code, request=request), body=None)


def pool():
    def provider(name, price):
        create = AsyncMock(return_value=SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5)))
        client = SimpleNamespace(base_url="http://localhost", chat=SimpleNamespace(
            completions=SimpleNamespace(create=create)))
        return llm_pool.Provider(name, name + "-model", client, price)

    return llm_pool.Pool(provider("primary", 60), provider("secondary", 90), 10)


class PoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_permanent_error_never_switches(self):
        for code in (400, 401, 403, 404, 422):
            router = pool()
            fn = AsyncMock(side_effect=status(code))
            with self.assertRaises(APIStatusError):
                await router.call(fn)
            fn.assert_awaited_once_with(router.providers[0])
            self.assertEqual(router.providers[0].blocked_until, 0)

    async def test_cooldown_and_return(self):
        request = httpx.Request("POST", "http://localhost")
        for failure in (status(429), status(500), status(503), status(599),
                        APITimeoutError(request), APIConnectionError(request=request), TimeoutError()):
            router = pool()
            fn = AsyncMock(side_effect=[failure, "b", "b", "a"])
            with patch.object(llm_pool, "time") as clock:
                clock.monotonic.return_value = 1
                self.assertEqual(await router.call(fn), "b")
                clock.monotonic.return_value = 10
                self.assertEqual(await router.call(fn), "b")
                clock.monotonic.return_value = 11
                self.assertEqual(await router.call(fn), "a")
            self.assertEqual([a.args[0].name for a in fn.await_args_list],
                             ["primary", "secondary", "secondary", "primary"])

    async def test_no_loop_or_early_retry(self):
        router = pool()
        fn = AsyncMock(side_effect=[status(503), status(429)])
        with self.assertRaises(APIStatusError):
            await router.call(fn)
        with self.assertRaises(RuntimeError):
            await router.call(fn)
        self.assertEqual(fn.await_count, 2)

    async def test_cancel_does_not_transfer(self):
        fn = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await pool().call(fn)
        self.assertEqual(fn.await_count, 1)

    async def test_single_agent_run_two_providers_and_actual_cost(self):
        router = pool()
        first, second = [p.client.chat.completions.create for p in router.providers]
        first.side_effect = status(429)

        async def run(*args, **kwargs):
            return await router.chat.completions.create(model="primary-model", messages=[])

        with (patch.object(llm.Runner, "run", side_effect=run) as runner,
              patch.object(audit, "_write_metric", new_callable=AsyncMock) as metric):
            await llm.run_metered(SimpleNamespace(name="Чтение"), "вопрос", max_turns=3, trace_id="tr_test")
        self.assertEqual(runner.await_count, 1)
        second.assert_awaited_once_with(model="secondary-model", messages=[])
        failed, done = [c.args[1] for c in metric.await_args_list]
        self.assertEqual(failed[6:], ("primary", None, "http_429"))
        self.assertEqual(done[:5], ("tr_test", "Чтение", "secondary-model", 20, 5))
        self.assertEqual(done[6:], ("secondary", Decimal("0.00225"), "ok"))

    async def test_concurrent_traces_do_not_mix(self):
        router = pool()

        async def one():
            with llm_pool.meter() as attempts:
                await router.create()
                await asyncio.sleep(0)
                return len(attempts)

        self.assertEqual(await asyncio.gather(one(), one()), [1, 1])
