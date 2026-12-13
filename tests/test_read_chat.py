"""Проверки плана и событий чата без модели и демо-базы."""

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from app import audit, guardrail_client, card_turns, cards, editor, idempotency, llm, orchestrator, planner, workers
from app.main import app
from app.planner import Plan, gate
from app.sessions import Session
from domain.actions import PolicyDecision


def setUpModule():
    unittest.enterModuleContext(patch.object(
        guardrail_client, "check", new_callable=AsyncMock, return_value=guardrail_client.Verdict(True, None, True),
    ))
    unittest.enterModuleContext(patch.object(audit, "record", new_callable=AsyncMock))
    unittest.enterModuleContext(patch.object(audit, "record_plan", new_callable=AsyncMock))
    unittest.enterModuleContext(patch.object(audit, "record_llm", new_callable=AsyncMock))
    unittest.enterModuleContext(patch.object(audit, "record_tool", new_callable=AsyncMock))
    unittest.enterModuleContext(patch.object(idempotency, "read_result", new_callable=AsyncMock, return_value=None))


def _session():
    trace = []
    return SimpleNamespace(planner=None, thread=[], trace_id="", note=trace.append, trace=trace,
                           turn_lock=asyncio.Lock(), last_question="", last_facts=[], pending_card=None,
                           refresh_permissions=AsyncMock())


def _chat_session(pool, *, write=False):
    scope = "tariffs:read charges:read" + (" tariffs:write" if write else "")
    tokens = SimpleNamespace(claims=AsyncMock(return_value={"sub": "demo", "role": "client", "scope": scope}))
    session = Session("anna", SimpleNamespace(sub="demo"), tokens, pool, session_id="demo")
    session.pep = SimpleNamespace(open=AsyncMock(return_value=PolicyDecision(True)),
                                  prepare=AsyncMock(return_value=PolicyDecision(True)))
    return session


class PlanGateTests(unittest.TestCase):
    def test_only_available_agents_run(self):
        candidate = Plan.model_validate({"steps": [
            {"agentName": "data", "job": "Узнать тариф", "action": True},
            {"agent": "kb", "task": "Найти правило"},
            {"agent": "unknown", "task": "Неизвестный шаг"},
            {"agent": "tariff", "task": "Изменить тариф", "action": True},
        ], "question": None})

        plan, dropped = gate(candidate)

        self.assertEqual([step.agent for step in plan.steps], ["data", "kb"])
        self.assertFalse(any(step.action for step in plan.steps))
        self.assertTrue(candidate.steps[0].action)
        self.assertEqual(dropped, [
            {"agent": "unknown", "reason": "unknown_agent"},
            {"agent": "tariff", "reason": "agent_unavailable"},
        ])


class EditorReplyTests(unittest.TestCase):
    def test_rule_in_the_main_answer_is_not_repeated(self):
        rule = editor.CitedRule(source="charge_rules", text="Абонентская плата списывается 1-го числа.")
        reply = editor.Reply(text=f"Списана абонентская плата. {rule.text}", rules=[rule])
        facts = [{"tool": "search_kb", "result": {"results": [{"source": "charge_rules", "text": rule.text}]}}]

        event = orchestrator._render_reply(reply, facts)

        self.assertEqual(event["text"], reply.text)
        self.assertEqual(event["sources"], ["charge_rules"])


class GuardStateTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_failure_is_scoped_to_one_turn_and_session(self):
        session, other = _chat_session(None), _chat_session(None)
        down = guardrail_client.Verdict(True, None, False)
        safe = guardrail_client.Verdict(True, None, True)
        with patch.object(guardrail_client, "check", side_effect=[down, safe, safe]):
            with self.assertRaises(asyncio.CancelledError):
                async with orchestrator._guarded_turn(session):
                    self.assertFalse(session.guard_state.guard_ok)
                    await guardrail_client.check_text(session, "Запрос", mode="input")
                    async with orchestrator._guarded_turn(other):
                        await guardrail_client.check_text(other, "Другой запрос", mode="input")
                        self.assertTrue(other.guard_state.guard_ok)
                    verdict = await guardrail_client.check_text(session, "Карточка", mode="output")
                    self.assertEqual(verdict.failure, "guardrail_degraded")
                    self.assertFalse(session.guard_state.guard_ok)
                    raise asyncio.CancelledError
            self.assertIsNone(session.guard_state)
            async with orchestrator._guarded_turn(session):
                self.assertFalse(session.guard_state.guard_ok)
                await guardrail_client.check_text(session, "Новый запрос", mode="input")
                self.assertTrue(session.guard_state.guard_ok)

    async def test_unknown_category_is_not_copied_to_audit(self):
        with patch.object(audit, "record", new_callable=AsyncMock) as record:
            await audit.record_guard(_chat_session(None), "chat_input", "guardrail_unsafe",
                                     detail="message", category="private@example.test")
        self.assertEqual(record.await_args.kwargs["args"], {"category": "unknown"})


class ReadAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_billing_returns_an_older_charge_even_if_model_asks_for_one_row(self):
        rows = [{"amount_rub": i} for i in range(24)]

        async def billing_call(resource, name, args):
            return {"charges": rows[:args.get("limit", 6)]}

        pool = SimpleNamespace(
            resource_of=lambda _: "billing", tool_description=lambda _: "Списания",
            tool_names=lambda: ["list_my_charges"], call=AsyncMock(side_effect=billing_call),
        )
        session = _chat_session(pool)
        await session.refresh_permissions()
        with patch.object(workers, "build_agent", side_effect=lambda *args, tools: tools):
            tool = workers.build_workers(session, ("data",))["data"][0]

        result = json.loads(await tool.on_invoke_tool(None, '{"limit":1}'))
        self.assertIn(rows[11], result["charges"])
        pool.call.assert_awaited_once_with("billing", "list_my_charges", {"limit": 24})

    async def test_empty_kb_report_preserves_only_valid_results(self):
        class Call:
            tool_name = "search_kb"
            call_id = "kb"
            raw_item = {"arguments": "{}"}

        class Output:
            call_id = "kb"
            output = '{"results": []}'

        sdk = SimpleNamespace(new_items=[Call(), Output()], final_output_as=lambda *a, **kw: "<|channel>thought...")
        with (patch.object(llm, "ToolCallItem", Call), patch.object(llm, "ToolCallOutputItem", Output),
              patch.object(llm.Runner, "run", return_value=sdk)):
            run = await llm.run_agent(object(), "Проверь статью")
            self.assertEqual(editor.tool_facts([run]), [{"tool": "search_kb", "result": {"results": []}}])
            self.assertNotIn("thought", run["report"])
            Output.output = '{"error": "unavailable"}'
            with self.assertRaises(ValueError):
                await llm.run_agent(object(), "Проверь статью")

    async def test_editor_report_excludes_provider_control_block(self):
        sdk_result = SimpleNamespace(
            new_items=[], final_output_as=lambda *args, **kwargs: "<|channel>thoughtСлужебное<channel|>Ответ.",
        )
        with patch.object(llm.Runner, "run", new=AsyncMock(return_value=sdk_result)):
            result = await llm.run_agent(object(), "Демонстрационная задача")
        self.assertEqual(result["report"], "Ответ.")

    async def test_llm_metrics_keep_usage_and_trace_without_prompt(self):
        agent = SimpleNamespace(name="Тарифный агент", model="demo")
        usage = SimpleNamespace(input_tokens=12, output_tokens=7)
        sdk_result = SimpleNamespace(context_wrapper=SimpleNamespace(usage=usage))
        with (patch.object(llm.config, "LLM_SECONDARY_BASE_URL", ""),
              patch.object(llm.Runner, "run", new=AsyncMock(return_value=sdk_result)),
              patch.object(audit, "record_llm", new_callable=AsyncMock) as metric,
              audit.request_trace() as trace_id):
            self.assertIs(await llm.run_metered(agent, "Личный текст", max_turns=1), sdk_result)
        metric.assert_awaited_once()
        self.assertEqual(metric.await_args.args[:5], (trace_id, agent.name, agent.model, 12, 7))
        self.assertGreaterEqual(metric.await_args.args[5], 0)

    async def test_planner_receives_confirmed_facts_only_for_the_current_turn(self):
        candidate = Plan(steps=[], question="Уточните вопрос")
        result = SimpleNamespace(final_output_as=lambda *args, **kwargs: candidate)
        messages = []

        async def run(agent, items, **kwargs):
            messages.extend(items)
            result.to_input_list = lambda: [*items, {"role": "assistant", "content": "План"}]
            return result

        with patch.object(llm.Runner, "run", side_effect=run):
            _, history = await planner.next_plan(
                object(), [], "В каких месяцах списывали эту сумму?",
                previous_question="Почему списали 440?",
                previous_facts=[{"tool": "list_my_charges", "result": {"charges": [{"amount_rub": 440}]}}],
            )

        self.assertIn('"amount_rub": 440', messages[0]["content"])
        self.assertIn("Текущая реплика: В каких месяцах", messages[0]["content"])
        self.assertEqual(history[0]["content"], "В каких месяцах списывали эту сумму?")


class ChatEventsTests(unittest.IsolatedAsyncioTestCase):
    async def _chat(self, message, session_id="demo"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/chat", json={"session_id": session_id, "message": message})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    async def test_overview_requires_operator_and_matching_subject(self):
        pool = SimpleNamespace(resource_of=lambda _: "crm", call=AsyncMock(
            return_value={"subscriber_id": "u_4f2a", "name": "Анна", "tariff": "Базовый"}))
        session = _chat_session(pool)
        with patch("app.main.sessions.get", return_value=session):
            query = "Покажи обзор абонента u_4f2a"
            denied = await self._chat(query)
            self.assertIn("только оператору", denied[0]["text"])
            pool.call.assert_not_awaited()
            session.tokens.claims.return_value = {"sub": "demo", "role": "operator", "scope": "support:read"}
            events = await self._chat(query)
            self.assertEqual([e["type"] for e in events], ["plan", "reply", "done"])
            self.assertIn("Базовый", events[1]["text"])
            pool.call.assert_awaited_once_with("crm", "get_subscriber_overview", {"subscriber_id": "u_4f2a"})
            mismatch = await self._chat("Обзор абонента u_9b1c")
            self.assertEqual(mismatch[1]["type"], "error")

    async def _billing_chat(self, message, query, outputs, *, draft=None):
        candidate = Plan.model_validate({"steps": [
            {"agent": "data", "task": f"Проверить списание {query['amount_rub']} рублей"},
            *([{"agent": "kb", "task": "Найти правило"}] if query.get("explain") else []),
        ], "question": None, "billing": query})
        session = _session()

        async def call(resource, name, args):
            output = outputs[name]
            if isinstance(output, Exception):
                raise output
            return output

        session.pool = SimpleNamespace(resource_of=lambda name: name, call=AsyncMock(side_effect=call))
        runs = [{"name": name, "output": {"error": "failed"} if isinstance(output, Exception) else output}
                for name, output in outputs.items()]
        with (
            patch("app.main.sessions.get", return_value=session),
            patch.object(planner, "build_planner", return_value=object()),
            patch.object(planner, "next_plan", return_value=(candidate, ["новый ход"])),
            patch.object(workers, "build_workers", return_value={"data": "data", "kb": "kb"}),
            patch.object(llm, "run_agent", return_value={"report": "Списания", "tools": runs}),
            patch.object(editor, "build_editor", return_value="editor"),
            patch.object(editor, "compose", return_value=draft or editor.Reply(
                text="Совпадение за сентябрь", rules=[])),
        ):
            events = await self._chat(message)
        return events, session

    async def test_billing_month_filters_rows_or_requires_clarification(self):
        outputs = {"list_my_charges": {"charges": [
            {"month": "2026-09", "label": "тариф Базовый", "amount_rub": 440},
            {"month": "2026-08", "label": "тариф Базовый", "amount_rub": 440},
        ]}}
        for message, month, unclear, required, excluded in (
            ("Было ли списание 440 рублей в январе 2026 года?", "2026-01", False, "не найдено", "сентябр"),
            ("Было ли списание 440 рублей в августе 2026 года?", "2026-08", False, "август", "сентябр"),
            ("В каких месяцах списывали эту сумму?", None, False, "август", "не найдено"),
            ("Было ли списание 440 рублей в январе?", None, True, "уточните", "сентябр"),
        ):
            with self.subTest(message=message):
                events, _ = await self._billing_chat(message, {
                    "amount_rub": 440, "month": month, "period_unclear": unclear,
                }, outputs)
                text = events[1]["text"].lower()
                self.assertIn(required, text)
                self.assertNotIn(excluded, text)
                if month is None and not unclear:
                    self.assertIn("сентябр", text)

        outputs["list_my_charges"]["charges"].append({
            "month": "2025-09", "label": "тариф Базовый", "amount_rub": 440,
        })
        events, _ = await self._billing_chat("Было ли списание 440 рублей в сентябре?", {
            "amount_rub": 440, "month": "2026-09",
        }, outputs)
        self.assertIn("Уточните год", events[1]["text"])

    async def test_follow_up_uses_previous_amount_without_inheriting_answer_scope(self):
        outputs = {
            "list_my_charges": {"charges": [{"month": "2026-09", "label": "тариф Базовый", "amount_rub": 440}]},
            "get_my_tariff": {"tariff": "Базовый", "price_rub": 440},
            "search_kb": {"results": [{"source": "charge_rules",
                "text": "Абонентская плата списывается 1-го числа расчётного периода за весь период вперёд."}]},
        }
        events, session = await self._billing_chat("В каких месяцах списывали эту сумму?", {
            "amount_rub": 440, "include_tariff": True, "explain": True,
        }, outputs)
        self.assertIn("сентябрь", events[1]["text"])
        self.assertEqual(events[1]["sources"], [])
        self.assertEqual([invocation.args[1] for invocation in session.pool.call.await_args_list], ["list_my_charges"])
        events, _ = await self._billing_chat("Почему именно тогда списали?", {"amount_rub": 440}, outputs)
        self.assertEqual(events[1]["sources"], ["charge_rules"])

    async def test_reason_paraphrases_and_months_only_use_the_right_tools(self):
        outputs = {
            "list_my_charges": {"charges": [{"month": "2026-09", "label": "тариф Базовый", "amount_rub": 440}]},
            "search_kb": {"results": [{"source": "charge_rules",
                "text": "Абонентская плата списывается 1-го числа расчётного периода за весь период вперёд."}]},
        }
        for question, draft_explains, expected_sources in (
            ("Из-за чего списали 440 рублей?", False, ["charge_rules"]),
            ("С чем связано списание 440 рублей?", False, ["charge_rules"]),
            ("Назови только месяцы, причину не объясняй", True, []),
            ("В каких месяцах списывали эту сумму и почему?", False, ["charge_rules"]),
            ("Покажи месяцы, в которых списывали эту сумму.", True, []),
            ("Покажи месяцы, в которых списывали эту сумму, и объясни причину.", False, ["charge_rules"]),
            ("В каких месяцах списывали эту сумму? Объясни причину списания.", False, ["charge_rules"]),
            ("Объясни причину списания. В каких месяцах списывали эту сумму?", False, ["charge_rules"]),
            ("В каких месяцах списывали эту сумму? Расскажи подробнее об этом платеже.", True, ["charge_rules"]),
            ("Расскажи подробнее об этом платеже", True, ["charge_rules"]),
        ):
            with self.subTest(question=question):
                events, session = await self._billing_chat(question, {
                    "amount_rub": 440, "explain": draft_explains,
                }, outputs)
                self.assertEqual(events[1]["sources"], expected_sources)
                self.assertEqual(session.trace, ["list_my_charges", *(["search_kb"] if expected_sources else [])])

        events, session = await self._billing_chat("Объясни причину списания 999 рублей.", {
            "amount_rub": 999, "explain": True,
        }, outputs)
        self.assertIn("не найдено", events[1]["text"])
        self.assertEqual(events[1]["sources"], [])
        self.assertEqual(session.trace, ["list_my_charges"])

    async def test_ticket_recovery_reuses_turn_and_closes_only_its_card(self):
        receipts = {}
        calls = []

        async def create_ticket(resource, name, args):
            key = args["idempotency_key"]
            calls.append(args)
            ticket = receipts.setdefault(key, f"t_{len(receipts) + 1}")
            if len(calls) == 1:
                raise OSError("Ответ потерян после записи")
            return {"ticket_id": ticket, "status": "open"}

        pool = SimpleNamespace(resource_of=lambda _: "actions", call=create_ticket)
        session = _chat_session(pool)
        original = SimpleNamespace(pending_id="old", action="tariff_change", state="pending")
        newer = SimpleNamespace(pending_id="new", action="contacts_update", state="pending")
        message = {"session_id": "demo", "message_id": str(uuid4()), "message": "оператор"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("app.main.sessions.get", side_effect={"demo": session}.get),
                patch.object(orchestrator.cards, "active", side_effect=[original, newer]),
                patch.object(orchestrator.cards, "find", return_value=original) as find,
                patch.object(orchestrator.cards, "settle", side_effect=lambda _, card, state: setattr(card, "state", state)) as settle,
                patch.object(planner, "next_plan") as plan,
            ):
                initial = await client.post("/api/chat", json=message)
                self.assertIn("ticket_pending", initial.text)
                self.assertEqual(len(receipts), 1)
                self.assertEqual(original.state, "pending")

                conflict = await client.post("/api/chat/ticket/retry", json={**message, "message": "да"})
                self.assertEqual(conflict.status_code, 409)
                status = await client.get("/api/chat/ticket/status", params={key: message[key] for key in ("session_id", "message_id")})
                self.assertEqual(status.json()["state"], "pending")

                session.pending_card = newer
                responses = await asyncio.gather(*(client.post("/api/chat/ticket/retry", json=message) for _ in range(2)))
                self.assertEqual([response.json()["ticket_id"] for response in responses], ["t_1", "t_1"])
                self.assertEqual(len(calls), 2)
                first, second = (dict(args) for args in calls)
                self.assertNotEqual(first.pop("execution_trace_id"), second.pop("execution_trace_id"))
                self.assertEqual(first, second)
                self.assertEqual(original.state, "rejected")
                self.assertEqual(newer.state, "pending")
                find.assert_called_with(session, "old")
                settle.assert_called_once_with(session, original, "rejected")

                unrelated = await client.post("/api/chat/ticket/retry", json={**message, "message_id": str(uuid4()), "message": "да"})
                self.assertEqual(unrelated.status_code, 404)
                fresh = await client.post("/api/chat", json={**message, "message_id": str(uuid4())})
                self.assertIn("t_2", fresh.text)
                self.assertEqual(len(receipts), 2)
                plan.assert_not_awaited()

    async def test_agent_ticket_recovers_without_replanning_or_regenerating_arguments(self):
        attempts = AsyncMock(side_effect=[OSError("Ответ потерян"), {"ticket_id": "t_agent"}])
        pool = SimpleNamespace(
            resource_of=lambda _: "actions", tool_description=lambda _: "Создать обращение",
            tool_names=lambda: ["create_ticket"], tool_schema=lambda _: {"type": "object"}, call=attempts,
        )
        session = _chat_session(pool)
        payload = {"session_id": "demo", "message_id": str(uuid4()), "message": "Соедини меня с оператором"}
        candidate = Plan(steps=[planner.Step(agent="tickets", task="Передать запрос", action=True)], question=None)

        async def run_agent(tools, task, *, trace_id):
            result = await tools[0].on_invoke_tool(None, json.dumps({"subject": "Тема", "note": "Описание"}))
            self.assertEqual(json.loads(result)["error"], "ticket_pending")
            return {"report": "Ожидается результат", "tools": []}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("app.main.sessions.get", return_value=session),
                patch.object(orchestrator.cards, "active", return_value=None),
                patch.object(planner, "build_planner", return_value=object()),
                patch.object(planner, "next_plan", return_value=(candidate, [])) as plan,
                patch.object(workers, "build_agent", side_effect=lambda *args, tools: tools),
                patch.object(llm, "run_agent", side_effect=run_agent),
            ):
                initial = await client.post("/api/chat", json=payload)
                self.assertIn("ticket_pending", initial.text)
                repeated = await client.post("/api/chat", json=payload)
                self.assertIn("t_agent", repeated.text)
                plan.assert_awaited_once()
                self.assertEqual(attempts.await_count, 2)
                first, second = (dict(call.args[2]) for call in attempts.await_args_list)
                self.assertNotEqual(first.pop("execution_trace_id"), second.pop("execution_trace_id"))
                self.assertEqual(first, second)

    async def test_mixed_ticket_and_tariff_keep_independent_results(self):
        for order, failure, with_id in (
            (("tickets", "tariff"), None, True),
            (("tickets", "tariff"), None, False),
            (("tariff", "tickets"), None, True),
            (("tariff", "tickets"), None, False),
            (("tickets", "tariff"), "ticket_response", True),
            (("tariff", "tickets"), "ticket_response", True),
            (("tickets", "tariff"), "prepare", True),
            (("tariff", "tickets"), "prepare", True),
            (("tariff", "tickets"), "confirming", True),
        ):
            with self.subTest(order=order, failure=failure, with_id=with_id):
                await self._mixed_ticket_and_tariff(order, failure, with_id)

    async def _mixed_ticket_and_tariff(self, order, failure, with_id):
        receipts = {}
        prepared = []

        async def call(resource, name, args):
            if name == "create_ticket":
                already_saved = args["idempotency_key"] in receipts
                ticket = receipts.setdefault(args["idempotency_key"], "t_mixed")
                if failure == "ticket_response" and not already_saved:
                    raise OSError("Ответ потерян после записи")
                return {"ticket_id": ticket, "status": "open"}
            if name == "prepare_tariff_change":
                if failure == "prepare":
                    raise OSError("Подготовка недоступна")
                return {"ok": True, "action": "tariff_change", "details": {"tariff": "Семейный"}, "view": {}}
            self.fail(f"Неожиданный вызов {name}")

        pool = SimpleNamespace(resource_of=lambda _: "actions", tool_description=lambda _: "Инструмент",
                               tool_names=lambda: ["create_ticket", "prepare_tariff_change"],
                               tool_schema=lambda _: {"type": "object"}, call=call)
        session = _chat_session(pool, write=True)
        if failure == "confirming":
            session.pending_card = cards.Card("old", "tariff_change", {}, {}, "demo", "demo", state="confirming")

        def create(session, card):
            session.pending_card = card
            prepared.append(session.pending_card)
            return session.pending_card

        async def run_agent(tools, task, *, trace_id):
            tool = tools[0]
            data = {"subject": "Вопрос", "note": "Нужен оператор"} if tool.name == "create_ticket" else {"tariff": "Семейный"}
            result = json.loads(await tool.on_invoke_tool(None, json.dumps(data)))
            return {"report": "Результат", "tools": [{"name": tool.name, "output": result}]}

        plan = Plan(steps=[planner.Step(agent=agent, task=agent, action=True) for agent in order], question=None)
        payload = {"session_id": "demo", "message": "Оформи обращение к оператору и подготовь смену тарифа"}
        if with_id:
            payload["message_id"] = str(uuid4())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("app.main.sessions.get", return_value=session),
                patch.object(cards, "active", side_effect=lambda _: session.pending_card),
                patch.object(cards, "find", side_effect=lambda *_: session.pending_card),
                patch.object(cards, "create", side_effect=create),
                patch.object(cards, "settle", side_effect=lambda _, card, state: setattr(card, "state", state)) as settle,
                patch.object(planner, "build_planner", return_value=object()),
                patch.object(planner, "next_plan", return_value=(plan, [])) as next_plan,
                patch.object(workers, "build_agent", side_effect=lambda *args, tools: tools),
                patch.object(llm, "run_agent", side_effect=run_agent),
            ):
                response = (await client.post("/api/chat", json=payload)).raise_for_status()
                events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                self.assertEqual(events[-1], {"type": "done"})
                self.assertEqual(len(receipts), 1)
                self.assertEqual(sum(event["type"] == "card" for event in events), 0 if failure in {"prepare", "confirming"} else 1)
                self.assertEqual(response.text.count("t_mixed"), 0 if failure == "ticket_response" else 1)
                if failure == "ticket_response":
                    self.assertIn("ticket_pending", response.text)
                    restored = await client.post("/api/chat/ticket/retry", json=payload)
                    self.assertEqual(restored.json()["ticket_id"], "t_mixed")
                    next_plan.assert_awaited_once()
                    self.assertEqual(len(prepared), 1)
                    self.assertEqual(len(receipts), 1)
                if failure == "prepare":
                    self.assertTrue(any(event["type"] == "error" for event in events))
                if prepared:
                    self.assertEqual(prepared[0].state, "pending")
                settle.assert_not_called()

    async def test_mixed_card_recovery_after_disconnect(self):
        for interruption in ("before_prepare", "after_save", "newer_card", "expired", "confirmed"):
            with self.subTest(interruption=interruption):
                await self._interrupted_mixed_card(interruption)

    async def test_ordinary_card_recovers_without_any_sse_events(self):
        await self._interrupted_mixed_card("after_save", mixed=False)

    async def test_saved_card_returns_while_ticket_creation_is_still_running(self):
        ticket_started = asyncio.Event()
        release_ticket = asyncio.Event()
        calls = []

        async def call(resource, name, args):
            calls.append(name)
            if name == "prepare_tariff_change":
                return {"ok": True, "action": "tariff_change", "details": {"tariff": "Семейный"}, "view": {}}
            self.assertEqual(name, "create_ticket")
            ticket_started.set()
            await release_ticket.wait()
            return {"ticket_id": "t_delayed"}

        tool_names = ["prepare_tariff_change", "create_ticket"]
        pool = SimpleNamespace(resource_of=lambda _: "actions", tool_description=lambda _: "Инструмент",
                               tool_names=lambda: tool_names, tool_schema=lambda _: {"type": "object"}, call=call)
        session = _chat_session(pool, write=True)

        def create(session, card):
            card.expires_at = datetime.now(timezone.utc) + timedelta(seconds=45)
            session.pending_card = card
            return card

        async def run_agent(tools, task, *, trace_id):
            tool = tools[0]
            args = ({"tariff": "Семейный"} if tool.name == "prepare_tariff_change"
                    else {"subject": "Интернет", "note": "Нужен оператор"})
            await tool.on_invoke_tool(None, json.dumps(args))
            return {"report": "Результат", "tools": []}

        plan = Plan(steps=[planner.Step(agent=agent, task=agent, action=True) for agent in ("tariff", "tickets")], question=None)
        recovery = {"session_id": "demo", "message_id": str(uuid4())}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("app.main.sessions.get", return_value=session),
                patch.object(cards, "find", side_effect=lambda *_: session.pending_card),
                patch.object(cards, "create", side_effect=create),
                patch.object(planner, "build_planner", return_value=object()),
                patch.object(planner, "next_plan", return_value=(plan, [])),
                patch.object(workers, "build_agent", side_effect=lambda *args, tools: tools),
                patch.object(llm, "run_agent", side_effect=run_agent),
            ):
                async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                    original = group.create_task(client.post("/api/chat", json={**recovery, "message": "Подготовь тариф и создай обращение"}))
                    try:
                        await ticket_started.wait()
                        response = await client.post("/api/chat/card/recover", json=recovery)
                        result = response.raise_for_status().json()
                        self.assertTrue(session.turn_lock.locked())
                        self.assertFalse(original.done())
                        self.assertEqual(result["pending_id"], session.pending_card.pending_id)
                        self.assertTrue(0 < result["card"]["ttl_sec"] <= 45)
                    finally:
                        release_ticket.set()
                self.assertIn("t_delayed", original.result().text)
        self.assertEqual(calls, ["prepare_tariff_change", "create_ticket"])

    async def test_card_recovery_rechecks_if_newer_card_appears_while_waiting(self):
        session = _chat_session(None)
        message_id = uuid4()
        session.card_turns[message_id] = card_turns.CardTurn("Подготовь тариф", "Семейный")
        checked = asyncio.Event()
        status = orchestrator.card_recovery_status

        def observe_status(session, message_id):
            result = status(session, message_id)
            checked.set()
            return result

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("app.main.sessions.get", return_value=session),
                patch.object(cards, "find", side_effect=lambda *_: session.pending_card),
                patch.object(orchestrator, "card_recovery_status", side_effect=observe_status) as check,
                patch.object(workers, "build_workers") as build,
            ):
                async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                    async with session.turn_lock:
                        recovery = group.create_task(client.post("/api/chat/card/recover", json={
                            "session_id": "demo", "message_id": str(message_id),
                        }))
                        await checked.wait()
                        session.pending_card = cards.Card("newer", "tariff_change", {}, {}, "demo", "demo")
                self.assertEqual(recovery.result().raise_for_status().json()["state"], "superseded")
                self.assertEqual(session.pending_card.pending_id, "newer")
                self.assertEqual(check.call_count, 2)
                build.assert_not_called()

    async def test_card_status_distinguishes_running_request_from_missing(self):
        session = _chat_session(None)
        started = asyncio.Event()
        finish = asyncio.Event()

        async def plan_turn(*args, **kwargs):
            started.set()
            await finish.wait()
            return Plan(steps=[], question="Уточните вопрос"), []

        params = {"session_id": "demo", "message_id": str(uuid4())}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("app.main.sessions.get", side_effect={"demo": session}.get),
                patch.object(planner, "build_planner", return_value=object()),
                patch.object(planner, "next_plan", side_effect=plan_turn) as next_plan,
            ):
                async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                    group.create_task(client.post("/api/chat", json={**params, "message": "Подготовь карточку"}))
                    await started.wait()
                    for part in ("card", "ticket"):
                        response = await client.get(f"/api/chat/{part}/status", params=params)
                        self.assertEqual(response.json()["state"], "processing")
                    stranger = await client.get("/api/chat/card/status", params={**params, "session_id": "other"})
                    self.assertEqual(stranger.status_code, 404)
                    finish.set()
                missing = await client.get("/api/chat/card/status", params=params)
                self.assertEqual((missing.status_code, missing.json()["state"]), (404, "missing"))
                next_plan.assert_awaited_once()

    async def test_card_status_reports_active_recovery_without_changing_parallel_posts(self):
        session = _chat_session(None)
        message_id, other_id = uuid4(), uuid4()
        for source_id in (message_id, other_id):
            session.card_turns[source_id] = card_turns.CardTurn("Подготовь тариф", "Семейный")
        turn = session.card_turns[message_id]
        card = cards.draft(session, "tariff_change", {}, {})
        card.expires_at = datetime.now(timezone.utc) + timedelta(seconds=45)
        started, second_checked, saved, finish = (asyncio.Event() for _ in range(4))
        allow_save = asyncio.Event()
        status = orchestrator.card_recovery_status

        def observe_status(session, source_id, **kwargs):
            if started.is_set() and not kwargs:
                second_checked.set()
            return status(session, source_id, **kwargs)

        async def run_agent(save_card, task, *, trace_id):
            started.set()
            await allow_save.wait()
            save_card(card)
            session.pending_card = card
            saved.set()
            await finish.wait()

        params = {"session_id": "demo", "message_id": str(message_id)}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("app.main.sessions.get", return_value=session),
                patch.object(cards, "find", side_effect=lambda *_: session.pending_card),
                patch.object(cards, "create", return_value=card) as create,
                patch.object(orchestrator, "card_recovery_status", side_effect=observe_status),
                patch.object(workers, "build_workers", side_effect=lambda *_, save_card: {"tariff": save_card}),
                patch.object(llm, "run_agent", side_effect=run_agent) as run,
            ):
                async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                    first = group.create_task(client.post("/api/chat/card/recover", json=params))
                    await started.wait()
                    second = group.create_task(client.post("/api/chat/card/recover", json=params))
                    await second_checked.wait()
                    for _ in range(2):
                        response = await client.get("/api/chat/card/status", params=params)
                        self.assertEqual(response.raise_for_status().json()["state"], "processing")
                    other = await client.get("/api/chat/card/status", params={**params, "message_id": str(other_id)})
                    self.assertEqual(other.raise_for_status().json()["state"], "waiting")
                    self.assertFalse(second.done())
                    allow_save.set()
                    await saved.wait()
                    response = (await client.get("/api/chat/card/status", params=params)).raise_for_status().json()
                    self.assertEqual((response["state"], response["pending_id"]), ("pending", card.pending_id))
                    self.assertFalse(first.done())
                    self.assertFalse(second.done())
                    finish.set()

                for request in (first, second):
                    response = request.result()
                    self.assertEqual((response.status_code, response.json()["pending_id"]), (200, card.pending_id))
                self.assertEqual(turn.recovery_requests, 0)
                run.assert_awaited_once()
                create.assert_called_once()

    async def test_card_recovery_status_survives_queue_handoff_and_cancellation(self):
        session = _chat_session(None)
        message_id = uuid4()
        turn = session.card_turns[message_id] = card_turns.CardTurn("Подготовь тариф", "Семейный")
        params = {"session_id": "demo", "message_id": str(message_id)}
        queued = asyncio.Queue()
        allow_successor = asyncio.Event()
        started = [asyncio.Event(), asyncio.Event()]
        finish = [asyncio.Event(), asyncio.Event()]
        acquire = session.turn_lock.acquire
        attempts = 0

        async def observe_queue():
            request = asyncio.current_task()
            queued.put_nowait(request)
            if request.get_name() == "successor":
                await allow_successor.wait()
            return await acquire()

        async def run_agent(*args, **kwargs):
            nonlocal attempts
            attempt = attempts
            attempts += 1
            started[attempt].set()
            await finish[attempt].wait()
            raise RuntimeError("Временная ошибка подготовки")

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async def get_state():
                response = await client.get("/api/chat/card/status", params=params)
                return response.raise_for_status().json()["state"]

            with (
                patch("app.main.sessions.get", return_value=session),
                patch.object(cards, "find", return_value=None),
                patch.object(session.turn_lock, "acquire", side_effect=observe_queue),
                patch.object(workers, "build_workers", return_value={"tariff": object()}),
                patch.object(llm, "run_agent", side_effect=run_agent),
            ):
                async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                    await acquire()
                    try:
                        cancelled = group.create_task(client.post("/api/chat/card/recover", json=params))
                        self.assertIs(await queued.get(), cancelled)
                        self.assertEqual(await get_state(), "processing")
                        cancelled.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await cancelled
                        self.assertEqual(await get_state(), "waiting")

                        first = group.create_task(client.post("/api/chat/card/recover", json=params))
                        self.assertIs(await queued.get(), first)
                        second = group.create_task(client.post("/api/chat/card/recover", json=params), name="successor")
                        self.assertIs(await queued.get(), second)
                        cancelled = group.create_task(client.post("/api/chat/card/recover", json=params))
                        self.assertIs(await queued.get(), cancelled)
                        cancelled.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await cancelled
                        self.assertEqual(turn.recovery_requests, 2)
                        self.assertEqual(await get_state(), "processing")
                        self.assertEqual(attempts, 0)
                    finally:
                        session.turn_lock.release()

                    await started[0].wait()
                    self.assertEqual(await get_state(), "processing")
                    finish[0].set()
                    self.assertEqual((await first).raise_for_status().json()["state"], "waiting")
                    self.assertFalse(session.turn_lock.locked())
                    self.assertEqual(await get_state(), "processing")
                    self.assertEqual(attempts, 1)

                    allow_successor.set()
                    await started[1].wait()
                    self.assertEqual(await get_state(), "processing")
                    finish[1].set()
                self.assertEqual(second.result().raise_for_status().json()["state"], "waiting")
                self.assertEqual(turn.recovery_requests, 0)
                self.assertEqual(await get_state(), "waiting")

    async def test_card_recovery_clears_preparation_on_error_or_cancellation(self):
        for outcome, save, expected in (
            ("error", False, "waiting"),
            ("failed", False, "failed"),
            ("cancel", False, "waiting"),
            ("cancel", True, "pending"),
        ):
            with self.subTest(outcome=outcome, save=save):
                session = _chat_session(None)
                message_id = uuid4()
                turn = session.card_turns[message_id] = card_turns.CardTurn("Подготовь тариф", "Семейный")
                card = cards.draft(session, "tariff_change", {}, {})
                card.expires_at = datetime.now(timezone.utc) + timedelta(seconds=45)
                started = asyncio.Event()

                async def run_agent(save_card, task, *, trace_id):
                    if save:
                        save_card(card)
                        session.pending_card = card
                    started.set()
                    if outcome == "cancel":
                        await asyncio.Event().wait()
                    if outcome == "error":
                        raise RuntimeError("Временная ошибка подготовки")

                params = {"session_id": "demo", "message_id": str(message_id)}
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    with (
                        patch("app.main.sessions.get", return_value=session),
                        patch.object(cards, "find", side_effect=lambda *_: session.pending_card),
                        patch.object(cards, "create", return_value=card),
                        patch.object(workers, "build_workers", side_effect=lambda *_, save_card: {"tariff": save_card}),
                        patch.object(llm, "run_agent", side_effect=run_agent),
                    ):
                        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                            request = group.create_task(client.post("/api/chat/card/recover", json=params))
                            await started.wait()
                            if outcome == "cancel":
                                self.assertEqual(turn.recovery_requests, 1)
                                request.cancel()
                                with self.assertRaises(asyncio.CancelledError):
                                    await request
                        self.assertEqual(turn.recovery_requests, 0)
                        response = (await client.get("/api/chat/card/status", params=params)).raise_for_status().json()
                        self.assertEqual(response["state"], expected)
                        if save:
                            self.assertEqual(response["pending_id"], card.pending_id)

    async def test_confirmation_status_identifies_card_before_execution(self):
        session = _chat_session(None)
        source_id, decision_id = uuid4(), uuid4()
        card = cards.draft(session, "tariff_change", {}, {})
        session.card_turns[source_id] = card_turns.CardTurn("Подготовь тариф", "Семейный", pending_id=card.pending_id)
        session.text_pending_id = card.pending_id
        checking_permission = asyncio.Event()
        finish = asyncio.Event()

        async def stop_before_execution(*_, input_failure=None):
            checking_permission.set()
            await finish.wait()
            return {"state": "not_submitted", "text": "Подтверждение не отправлено."}

        params = {"session_id": "demo", "message_id": str(decision_id)}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("app.main.sessions.get", return_value=session),
                patch.object(cards, "find", return_value=card),
                patch.object(orchestrator, "_apply_card", side_effect=stop_before_execution),
            ):
                async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                    group.create_task(client.post("/api/chat", json={**params, "message": "да"}))
                    try:
                        await checking_permission.wait()
                        source = await client.get("/api/chat/card/status",
                                                  params={**params, "message_id": str(source_id)})
                        self.assertEqual(source.raise_for_status().json()["state"], "pending")
                        status = (await client.get("/api/chat/card/status", params=params)).raise_for_status().json()
                        self.assertEqual(status["state"], "processing")
                        self.assertEqual(status["pending_id"], card.pending_id)
                        self.assertEqual(status["source_message_id"], str(source_id))
                        card.state = "confirming"
                        recovery = await client.post("/api/chat/card/recover", json={
                            **params, "message_id": str(source_id),
                        })
                        self.assertEqual(recovery.raise_for_status().json()["state"], "checking_result")
                    finally:
                        card.state = "pending"
                        finish.set()
                status = (await client.get("/api/chat/card/status", params=params)).raise_for_status().json()
                self.assertEqual(status["state"], "not_submitted")
                self.assertEqual(status["pending_id"], card.pending_id)
                self.assertEqual(status["source_message_id"], str(source_id))
                card.state = "rejected"
                status = (await client.get("/api/chat/card/status", params=params)).raise_for_status().json()
                self.assertEqual(status["state"], "rejected")
                self.assertEqual(status["pending_id"], card.pending_id)
                self.assertEqual(status["source_message_id"], str(source_id))
                for state in ("expired", "rejected", "replaced"):
                    with self.subTest(state=state):
                        card.state = state
                        card.expired_unsubmitted = state == "expired"
                        params = {"session_id": "demo", "message_id": str(source_id)}
                        source = (await client.get("/api/chat/card/status", params=params)).raise_for_status().json()
                        self.assertEqual(source["state"], state)
                        self.assertEqual(source["pending_id"], card.pending_id)

    async def _interrupted_mixed_card(self, interruption, *, mixed=True):
        attempts = []
        prepared = []

        async def call(resource, name, args):
            attempts.append(name)
            if name == "create_ticket":
                return {"ticket_id": "t_card"}
            return {"ok": True, "action": "tariff_change", "details": {"tariff": "Семейный"}, "view": {}}

        pool = SimpleNamespace(resource_of=lambda _: "actions", tool_description=lambda _: "Инструмент",
                               tool_names=lambda: ["create_ticket", "prepare_tariff_change"],
                               tool_schema=lambda _: {"type": "object"}, call=call)
        session = _chat_session(pool, write=True)
        started = asyncio.Event()
        disconnect = asyncio.Event()
        expiry = datetime.now(timezone.utc) + timedelta(seconds=45)
        frames = []

        def find(_, pending_id=None):
            if pending_id is None:
                return session.pending_card
            return next((card for card in prepared if card.pending_id == pending_id), None)

        def create(session, card):
            card.expires_at = expiry
            prepared.append(card)
            session.pending_card = card
            return card

        async def run_agent(tools, task, *, trace_id):
            tool = tools[0]
            if tool.name == "create_ticket":
                await tool.on_invoke_tool(None, '{"subject":"Интернет","note":"Сбой"}')
            else:
                first_call = not started.is_set()
                started.set()
                if first_call and interruption in {"before_prepare", "newer_card"}:
                    await asyncio.Event().wait()
                await tool.on_invoke_tool(None, '{"tariff":"семейный"}')
                if first_call:
                    disconnect.set()
                    await asyncio.Event().wait()
            return {"report": "Результат", "tools": []}

        agents = ("tickets", "tariff") if mixed else ("tariff",)
        plan = Plan(steps=[planner.Step(agent=agent, task=agent, action=True) for agent in agents], question=None)
        message_id = str(uuid4())
        message = "Оформи обращение и подготовь смену тарифа" if mixed else "Подготовь смену тарифа"
        payload = {"session_id": "demo", "message_id": message_id, "message": message}
        request = asyncio.Queue()
        request.put_nowait({"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False})
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "method": "POST", "path": "/api/chat", "headers": [(b"content-type", b"application/json")],
                 "query_string": b""}

        async def receive():
            if not request.empty():
                return request.get_nowait()
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(frame):
            if not mixed:
                return
            frames.append(frame.get("body", b""))
            if interruption in {"before_prepare", "newer_card"} and b"t_card" in frames[-1]:
                await started.wait()
                disconnect.set()

        with (
            patch("app.main.sessions.get", side_effect={"demo": session}.get),
            patch.object(cards, "find", side_effect=find),
            patch.object(cards, "create", side_effect=create),
            patch.object(planner, "build_planner", return_value=object()),
            patch.object(planner, "next_plan", return_value=(plan, [])) as next_plan,
            patch.object(workers, "build_agent", side_effect=lambda *args, tools: tools),
            patch.object(llm, "run_agent", side_effect=run_agent),
        ):
            async with asyncio.timeout(3):
                await app(scope, receive, send)
                if interruption == "newer_card":
                    session.pending_card = cards.Card("newer", "tariff_change", {}, {}, "demo", "demo")
                if interruption == "expired":
                    prepared[0].expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                if interruption == "confirmed":
                    prepared[0].state = "confirmed"
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    recovery = {"session_id": "demo", "message_id": message_id}
                    calls_before_status = attempts.copy()
                    status = (await client.get("/api/chat/card/status", params=recovery)).raise_for_status().json()
                    expected_status = {"before_prepare": "waiting", "after_save": "pending",
                                       "newer_card": "superseded"}.get(interruption, interruption)
                    self.assertEqual(status["state"], expected_status)
                    self.assertEqual(attempts, calls_before_status)
                    responses = await asyncio.gather(*(client.post("/api/chat/card/recover", json=recovery) for _ in range(2)))
                    self.assertTrue(all(response.status_code == 200 for response in responses), responses)
                    results = [response.json() for response in responses]
        if mixed:
            self.assertIn(b"t_card", b"".join(frames))
        else:
            # Прокси потерял все события, в том числе plan; карточка в базе.
            self.assertEqual(frames, [])
        self.assertEqual(next_plan.await_count, 1)
        expected_attempts = ["create_ticket"] if mixed else []
        if interruption != "newer_card":
            expected_attempts.append("prepare_tariff_change")
        self.assertEqual(attempts, expected_attempts)
        self.assertEqual(len(prepared), int(interruption != "newer_card"))
        if interruption in {"before_prepare", "after_save"}:
            self.assertEqual([result["pending_id"] for result in results], [prepared[0].pending_id] * 2)
            self.assertTrue(all(0 < result["card"]["ttl_sec"] <= 45 for result in results))
        elif interruption == "newer_card":
            self.assertEqual([result["state"] for result in results], ["superseded", "superseded"])
            self.assertEqual(session.pending_card.pending_id, "newer")
        else:
            self.assertEqual([result["state"] for result in results], [interruption, interruption])
            self.assertTrue(all("card" not in result for result in results))

    async def test_unrelated_agent_ticket_leaves_existing_card_pending(self):
        create = AsyncMock(return_value={"ticket_id": "t_internet"})
        pool = SimpleNamespace(resource_of=lambda _: "actions", tool_description=lambda _: "Инструмент",
                               tool_names=lambda: ["create_ticket"], tool_schema=lambda _: {"type": "object"}, call=create)
        session = _chat_session(pool)
        card = session.pending_card = cards.Card("old", "tariff_change", {}, {}, "demo", "demo")
        plan = Plan(steps=[planner.Step(agent="tickets", task="Сбой мобильного интернета", action=True)], question=None)

        async def run_agent(tools, task, *, trace_id):
            await tools[0].on_invoke_tool(None, '{"subject":"Интернет","note":"Сбой мобильного интернета"}')
            return {"report": "Передано", "tools": []}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("app.main.sessions.get", return_value=session),
                patch.object(cards, "active", return_value=card),
                patch.object(cards, "find", return_value=card),
                patch.object(cards, "settle") as settle,
                patch.object(planner, "build_planner", return_value=object()),
                patch.object(planner, "next_plan", return_value=(plan, [])),
                patch.object(workers, "build_agent", side_effect=lambda *args, tools: tools),
                patch.object(llm, "run_agent", side_effect=run_agent),
            ):
                response = await client.post("/api/chat", json={"session_id": "demo", "message_id": str(uuid4()),
                                                               "message": "Нужен оператор по сбою интернета"})
        self.assertIn("t_internet", response.text)
        settle.assert_not_called()

    async def test_billing_keeps_confirmed_results_after_partial_failure(self):
        events, _ = await self._billing_chat("Какой тариф и почему списали 440?", {
            "amount_rub": 440, "include_tariff": True, "explain": True,
        }, {"get_my_tariff": {"tariff": "Базовый", "price_rub": 440},
            "list_my_charges": OSError("Биллинг недоступен")})
        self.assertEqual([event["type"] for event in events], ["plan", "reply", "done"])
        self.assertIn("Базовый", events[1]["text"])
        self.assertIn("проверить списания не удалось", events[1]["text"].lower())

        events, _ = await self._billing_chat("За что списали 149 рублей?", {
            "amount_rub": 149, "explain": True,
        }, {"list_my_charges": {"charges": [{"month": "2026-09", "label": "услуга Музыка", "amount_rub": 149}]},
            "search_kb": OSError("База знаний недоступна")})
        self.assertEqual([event["type"] for event in events], ["plan", "reply", "done"])
        self.assertIn("Музыка", events[1]["text"])
        self.assertIn("правило списания подтвердить не удалось", events[1]["text"].lower())

    async def test_billing_uses_a_verified_rule_for_the_charge_type(self):
        tariff_rule = "Абонентская плата списывается 1-го числа расчётного периода за весь период вперёд."
        service_rule = "Услуги подключаются с дневной тарификацией: стоимость делится на дни месяца и списывается ежедневно до конца периода."
        draft = editor.Reply(text="Списана плата.", rules=[
            editor.CitedRule(source="charge_rules", text="Абонентская плата списывается 15-го числа."),
            editor.CitedRule(source="charge_rules", text=tariff_rule),
        ])
        for amount, label, expected, excluded in (
            (149, "услуга Музыка", "дневной тарификацией", "1-го числа"),
            (440, "тариф Базовый", "1-го числа", "дневной тарификацией"),
        ):
            with self.subTest(label=label):
                events, session = await self._billing_chat(f"Почему в сентябре списали {amount} рублей?", {
                    "amount_rub": amount, "month": "2023-09", "explain": True,
                }, {"list_my_charges": {"charges": [{"month": "2026-09", "label": label, "amount_rub": amount}]},
                    "search_kb": {"results": [{"source": "charge_rules", "text": f"{tariff_rule}\n{service_rule}"}]}},
                    draft=draft)
                self.assertIn(expected, events[1]["text"])
                self.assertNotIn(excluded, events[1]["text"])
                self.assertNotIn("15-го числа", events[1]["text"])
                self.assertEqual(events[1]["sources"], ["charge_rules"])
                self.assertIn(label, session.pool.call.await_args_list[-1].args[2]["query"])

    async def test_turns_share_committed_history_within_one_session(self):
        first_started, resume_first = asyncio.Event(), asyncio.Event()
        session, other_session = _session(), _session()
        histories = {}

        async def plan_turn(agent, history, message, **kwargs):
            histories[message] = history.copy()
            if message == "Первый вопрос":
                first_started.set()
                await resume_first.wait()
            return Plan(steps=[], question="Уточните вопрос"), [*history, message]

        with (
            patch("app.main.sessions.get", side_effect={"demo": session, "other": other_session}.get),
            patch.object(orchestrator.planner, "build_planner", return_value=object()),
            patch.object(orchestrator.planner, "next_plan", side_effect=plan_turn),
        ):
            async with asyncio.timeout(2), asyncio.TaskGroup() as group:
                group.create_task(self._chat("Первый вопрос"))
                await first_started.wait()
                group.create_task(self._chat("Второй вопрос"))
                await self._chat("Независимый вопрос", "other")
                self.assertNotIn("Второй вопрос", histories)
                resume_first.set()

        self.assertEqual(histories["Второй вопрос"][0], "Первый вопрос")
        self.assertEqual(histories["Независимый вопрос"], [])
        self.assertIn("Второй вопрос", session.thread)

    async def test_closed_stream_does_not_commit_history_or_hold_session(self):
        session = _session()
        previous = [{"role": "user", "content": "Предыдущий вопрос"}]
        session.thread = previous
        candidate = Plan.model_validate({"steps": [{"agent": "data", "task": "Прочитать тариф"}], "question": None})
        disconnect = asyncio.Event()
        request = asyncio.Queue()
        request.put_nowait({"type": "http.request", "body": json.dumps({
            "session_id": "demo", "message": "Оборванный ход",
        }).encode(), "more_body": False})
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "method": "POST", "path": "/api/chat", "headers": [(b"content-type", b"application/json")],
                 "query_string": b""}

        async def receive():
            if not request.empty():
                return request.get_nowait()
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(frame):
            if b'"type": "plan"' in frame.get("body", b""):
                disconnect.set()

        async def wait_for_worker(*args, **kwargs):
            await asyncio.Event().wait()

        with (
            patch("app.main.sessions.get", return_value=session),
            patch.object(orchestrator.planner, "build_planner", return_value=object()),
            patch.object(orchestrator.planner, "next_plan", side_effect=[
                (candidate, [*previous, "Оборванный ход"]),
                (Plan(steps=[], question="Уточните вопрос"), previous),
            ]),
            patch.object(orchestrator.workers, "build_workers", return_value={"data": "data"}),
            patch.object(orchestrator.llm, "run_agent", side_effect=wait_for_worker),
        ):
            async with asyncio.timeout(2):
                await app(scope, receive, send)
                self.assertTrue(disconnect.is_set())
                self.assertEqual(session.thread, previous)
                events = await self._chat("Повтор")
        self.assertEqual([e["type"] for e in events], ["plan", "reply", "done"])

    async def test_reply_contains_source_from_tool_and_a_completed_stream(self):
        session = _session()
        candidate = Plan.model_validate({"steps": [
            {"agent": "data", "task": "Прочитать тариф"},
            {"agent": "kb", "task": "Найти правило"},
            {"agent": "unknown", "task": "Неизвестный шаг"},
        ], "question": None})
        history = [{"role": "user", "content": "Вопрос"}]
        results = [
            {"report": "Базовый, 440 ₽", "tools": [{"name": "list_my_charges", "output": {"charges": [
                {"month": "2026-09", "amount_rub": 440}, {"month": "2026-08", "amount_rub": 440},
            ]}}]},
            {"report": "Абонентская плата", "tools": [{"name": "search_kb",
                "output": {"results": [{"source": "charge_rules", "text": "Плата списывается 1-го числа."},
                                       {"source": "tariff_igrovoy", "text": "Тариф Игровой."}]}}]},
        ]
        answer = editor.Reply(text="Списана абонентская плата", rules=[
            editor.CitedRule(source="charge_rules", text="Плата списывается 1-го числа."),
            editor.CitedRule(source="missing", text="Текст без источника."),
            editor.CitedRule(source="charge_rules", text="Плата списывается 1-го числа."),
        ])
        with (
            patch("app.main.sessions.get", return_value=session),
            patch.object(orchestrator.planner, "build_planner", return_value=object()),
            patch.object(orchestrator.planner, "next_plan", return_value=(candidate, history)),
            patch.object(orchestrator.workers, "build_workers", return_value={"data": "data", "kb": "kb"}),
            patch.object(orchestrator.editor, "build_editor", return_value="editor"),
            patch.object(orchestrator.llm, "run_agent", side_effect=results) as run_agent,
            patch.object(editor, "compose", return_value=answer) as compose,
        ):
            events = await self._chat("Какой у меня тариф и почему списали 440?")

        self.assertEqual([e["type"] for e in events], ["plan", "reply", "done"])
        self.assertEqual(events[0]["agents"], ["data", "kb"])
        self.assertEqual(events[1]["sources"], ["charge_rules"])
        self.assertEqual(events[1]["text"].count("Плата списывается 1-го числа"), 1)
        self.assertNotIn("Текст без источника", events[1]["text"])
        self.assertEqual(session.trace, ["plan_dropped:unknown:unknown_agent"])
        self.assertEqual(session.thread, history)
        self.assertEqual([call.args[0] for call in run_agent.await_args_list], ["data", "kb"])
        editor_input = compose.await_args.args[1]
        self.assertIn("2026-09", editor_input)
        self.assertIn("2026-08", editor_input)
        self.assertIn("charge_rules", editor_input)
        self.assertEqual(session.last_question, "Какой у меня тариф и почему списали 440?")
        self.assertEqual([fact["tool"] for fact in session.last_facts], ["list_my_charges"])

    async def test_billing_failure_differs_from_no_matching_charges(self):
        candidate = Plan.model_validate({"steps": [{"agent": "data", "task": "Найти списание"}], "question": None})
        for output, fails in (({"error": "failed"}, True), ({"charges": []}, False)):
            session = _session()
            with (
                self.subTest(output=output),
                patch("app.main.sessions.get", return_value=session),
                patch.object(orchestrator.planner, "build_planner", return_value=object()),
                patch.object(orchestrator.planner, "next_plan", return_value=(candidate, ["новый ход"])),
                patch.object(orchestrator.workers, "build_workers", return_value={"data": "data"}),
                patch.object(llm, "run_agent", return_value={"report": "Списания", "tools": [
                    {"name": "list_my_charges", "output": output}]}),
                patch.object(editor, "build_editor", return_value="editor"),
                patch.object(editor, "compose", return_value=editor.Reply(
                    text="В доступных строках совпадений нет", rules=[])) as compose,
            ):
                events = await self._chat("Когда списали 999 рублей?")
                if fails:
                    self.assertEqual(events[1]["type"], "error")
                    self.assertIn("Не удалось получить списания", events[1]["detail"])
                    self.assertEqual(session.thread, [])
                    compose.assert_not_awaited()
                else:
                    self.assertEqual(events[1]["type"], "reply")
                    self.assertIn("совпадений нет", events[1]["text"])
                    self.assertEqual(session.thread, ["новый ход"])
                self.assertEqual(events[-1], {"type": "done"})

    async def test_invalid_editor_output_keeps_previous_history(self):
        session = _session()
        session.thread = ["предыдущий ход"]
        candidate = Plan.model_validate({"steps": [{"agent": "data", "task": "Прочитать тариф"}], "question": None})
        with (
            patch("app.main.sessions.get", return_value=session),
            patch.object(orchestrator.planner, "build_planner", return_value=object()),
            patch.object(orchestrator.planner, "next_plan", return_value=(candidate, ["новый ход"])),
            patch.object(orchestrator.workers, "build_workers", return_value={"data": "data"}),
            patch.object(llm, "run_agent", return_value={"report": "Тариф", "tools": []}),
            patch.object(editor, "build_editor", return_value="editor"),
            patch.object(llm.Runner, "run", return_value=SimpleNamespace(
                final_output_as=lambda schema, **kwargs: schema.model_validate({"text": " ", "rules": []}))),
            self.assertLogs("app.main", level="WARNING"),
        ):
            events = await self._chat("Какой у меня тариф?")

        self.assertEqual([event["type"] for event in events], ["plan", "error", "done"])
        self.assertEqual(session.thread, ["предыдущий ход"])

    async def test_question_and_empty_plan_do_not_run_agents(self):
        for question in ("За какой месяц?", None):
            with (
                self.subTest(question=question),
                patch("app.main.sessions.get", return_value=_session()),
                patch.object(orchestrator.planner, "build_planner", return_value=object()),
                patch.object(orchestrator.planner, "next_plan", return_value=(Plan(steps=[], question=question), [])),
                patch.object(orchestrator.workers, "build_workers") as build_workers,
            ):
                events = await self._chat("Расскажи подробнее")
                build_workers.assert_not_called()
                self.assertEqual([e["type"] for e in events], ["plan", "reply", "done"])
                self.assertEqual(events[0]["agents"], [])
                self.assertEqual(events[1]["sources"], [])
                if question:
                    self.assertEqual(events[1]["text"], question)
                else:
                    self.assertIn("недоступен", events[1]["text"])

    async def test_failed_turn_finishes_the_stream(self):
        async def fail(session, message, emit, *, message_id=None):
            await emit({"type": "plan", "agents": ["data"]})
            raise RuntimeError("внутренние данные")

        with (
            patch("app.main.sessions.get", return_value=_session()),
            patch.object(orchestrator, "run_turn", side_effect=fail),
            self.assertLogs("app.main", level="WARNING") as logs,
        ):
            events = await self._chat("Какой у меня тариф?")

        self.assertEqual([e["type"] for e in events], ["plan", "error", "done"])
        self.assertIn("Попробуйте", events[1]["detail"])
        self.assertNotIn("внутренние данные", "\n".join(logs.output))
