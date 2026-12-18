"""Регрессии на границе подготовки и исполнения действий."""

import json
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from actions import service
from actions.contracts import ActionError, normalize_email, normalize_phone
from app import audit, guardrail_client, cards, idempotency, orchestrator, permissions, wrap
from domain.actions import PolicyDecision
from domain.actions import Operation, TariffTerms, tariff_change_refusal
from domain.billing_intent import BillingIntent, billing_intent


def setUpModule():
    unittest.enterModuleContext(patch.object(
        guardrail_client, "check", new_callable=AsyncMock, return_value=guardrail_client.Verdict(True, None, True),
    ))
    unittest.enterModuleContext(patch.object(audit, "record", new_callable=AsyncMock))
    unittest.enterModuleContext(patch.object(audit, "record_tool", new_callable=AsyncMock))
    unittest.enterModuleContext(patch.object(idempotency, "read_result", new_callable=AsyncMock, return_value=None))


class ActionInputTests(unittest.TestCase):
    def test_only_explicit_confirmation_is_accepted(self):
        cases = {"да, подтверждаю!": "yes", "не подтверждаю": "no", "нет": "no",
                 "давай сначала узнаем цену": "topic", "как когда-то списывали?": "topic",
                 "позови оператора": "operator"}
        for text, answer in cases.items():
            with self.subTest(text=text):
                self.assertEqual(cards.classify_answer(text), answer)

    def test_normalizes_contacts_and_reports_invalid_values(self):
        self.assertEqual(normalize_phone("8 (900) 123-45-67"), "+79001234567")
        self.assertEqual(normalize_email(" User@EXAMPLE.RU "), "User@example.ru")
        for normalize, value, code in ((normalize_phone, "abc", "bad_phone"),
                                       (normalize_email, "user@two..invalid", "bad_email")):
            with self.subTest(value=value), self.assertRaises(ActionError) as error:
                normalize(value)
            self.assertEqual(error.exception.to_tool_result()["error"], code)


class DomainRulesTests(unittest.TestCase):
    def test_bill_checks_both_prices_and_the_source_tariff(self):
        quoted = TariffTerms("Базовый", "Семейный", Decimal(440), Decimal(890))
        for actual, expected_outcome in (
            (quoted, None),
            (TariffTerms("Игровой", "Семейный", Decimal(590), Decimal(890)), {"outcome": "stale_terms"}),
            (TariffTerms("Базовый", "Семейный", Decimal(440), Decimal(910)), {"outcome": "stale_terms"}),
        ):
            with self.subTest(actual=actual):
                result = tariff_change_refusal(actual, expected=quoted, require_terms=True,
                                               target_available=True, used=0, limit=3)
                self.assertEqual(result, expected_outcome)

    def test_receipt_requires_same_subscriber_operation_and_payload(self):
        operation = Operation.from_payload("demo", "contacts_update", {"email": "demo@example.ru", "phone": None})
        identical = Operation.from_payload("demo", "contacts_update", {"phone": None, "email": "demo@example.ru"})
        self.assertTrue(operation.accepts_receipt("demo", "contacts_update", identical.request_hash))
        self.assertFalse(operation.accepts_receipt("other", "contacts_update", identical.request_hash))
        self.assertFalse(operation.accepts_receipt("demo", "create_ticket", identical.request_hash))
        self.assertFalse(operation.accepts_receipt("demo", "contacts_update", "changed-payload"))

    def test_answer_scope_comes_from_the_current_question(self):
        self.assertEqual(billing_intent("В каких месяцах списывали эту сумму?"), BillingIntent(False, False))
        self.assertEqual(billing_intent("Почему именно тогда списали?"), BillingIntent(False, True))
        self.assertEqual(billing_intent("Какой у меня тариф и за что списали 440?"), BillingIntent(True, True))


class CardDecisionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = SimpleNamespace(session_id="owner", generation=1, trace_id="tr_original",
                                       user=SimpleNamespace(sub="demo", scopes=["tariffs:write"]))
        allowlist = permissions.allowlist_from_claims({"sub": "demo", "role": "client", "scope": "tariffs:write"})
        self.session.allowlist = allowlist
        self.session.refresh_permissions = AsyncMock(return_value=allowlist)
        self.session.pep = SimpleNamespace(
            open=AsyncMock(return_value=PolicyDecision(True)), confirm=AsyncMock(return_value=PolicyDecision(True)),
            execute=AsyncMock(return_value=PolicyDecision(True, grant="policy-grant")),
        )
        self.card = cards.Card("pending", "tariff_change", {"tariff": "Семейный"}, {}, "owner", "demo")

    async def test_declined_expired_and_completed_cards_do_not_execute(self):
        with (patch.object(orchestrator, "call_mcp", new_callable=AsyncMock) as execute,
              patch.object(cards, "settle") as settle):
            declined = await orchestrator._apply_card(self.session, self.card, "no")
            settle.assert_called_once_with(self.session, self.card, "rejected")
            self.card.state = "expired"
            self.card.expired_unsubmitted = True
            expired = await orchestrator._apply_card(self.session, self.card, "yes")
            self.card.state = "confirmed"
            repeat = await orchestrator._apply_card(self.session, self.card, "yes")
        self.assertEqual([item["outcome"] for item in (declined, expired, repeat)],
                         ["rejected", "expired", "duplicate"])
        execute.assert_not_awaited()

    async def test_retry_uses_the_same_key_and_only_success_closes_the_card(self):
        unavailable = {"error": "tool_failed"}
        success = {"outcome": "executed"}
        with (patch.object(self.session.pep, "dispatch", create=True, new_callable=AsyncMock,
                           side_effect=[unavailable, success]) as execute,
              patch.object(cards, "settle") as settle):
            first = await orchestrator._apply_card(self.session, self.card, "yes")
            self.assertTrue(first["pending"])
            settle.assert_called_once_with(self.session, self.card, "confirming")
            self.card.state = "confirming"
            cancel = await orchestrator._apply_card(self.session, self.card, "no")
            self.assertEqual(cancel["outcome"], "awaiting_result")
            second = await orchestrator._apply_card(self.session, self.card, "yes")
            self.assertEqual(second["outcome"], "executed")
            self.assertEqual(settle.call_args_list, [call(self.session, self.card, "confirming"),
                                                    call(self.session, self.card, "confirmed")])
        self.assertEqual([call.args[2] for call in execute.await_args_list], ["tariff_change:pending"] * 2)

    async def test_legacy_expired_waits_for_receipt_and_then_recovers_read_only(self):
        self.card.state = "expired"
        saved = idempotency.Receipt({"outcome": "executed"}, None, "original")
        with (patch.object(idempotency, "read_result", side_effect=[None, saved]),
              patch.object(cards, "settle") as settle,
              patch.object(orchestrator, "call_mcp", new_callable=AsyncMock) as execute,
              patch.object(audit, "committed", new_callable=AsyncMock) as committed):
            waiting = await orchestrator._apply_card(self.session, self.card, "yes")
            self.assertTrue(waiting["pending"])
            self.assertTrue(waiting["reconcile_only"])
            settle.assert_not_called()
            self.assertEqual((await orchestrator._apply_card(self.session, self.card, "yes"))["outcome"], "duplicate")
            settle.assert_called_once_with(self.session, self.card, "confirmed", recovered=True)
            self.assertIs(committed.await_args.kwargs["receipt"], saved)
        execute.assert_not_awaited()
        self.session.refresh_permissions.assert_not_awaited()

    async def test_model_cannot_choose_sub_or_receive_execution_tool(self):
        names = ["execute_action", "prepare_tariff_change"]
        self.session.pool = SimpleNamespace(
            tool_names=lambda: names, tool_description=lambda _: "Подготовка",
            tool_schema=lambda _: {"type": "object", "properties": {"tariff": {"type": "string"}},
                                   "required": ["tariff"], "additionalProperties": False},
        )
        tool, = wrap.wrap_tools(self.session, names)
        self.assertEqual(tool.name, "prepare_tariff_change")
        self.assertNotIn("sub", tool.params_json_schema["properties"])
        remote = AsyncMock(return_value={"ok": True, "action": "tariff_change", "details": self.card.details, "view": {}})
        with patch.object(wrap, "call_mcp", new=remote), patch.object(cards, "create", return_value=self.card):
            answer = await tool.on_invoke_tool(None, json.dumps({"sub": "other", "tariff": "Семейный"}))
        remote.assert_not_awaited()
        self.assertEqual(json.loads(answer), {"error": "denied", "reason": "object_from_arguments:sub"})

    async def test_tariff_card_keeps_the_confirmed_prices_and_source_tariff(self):
        catalog = [
            {"name": "Базовый", "price_rub": 440, "available": True},
            {"name": "Семейный", "price_rub": 890, "available": True},
        ]
        response = SimpleNamespace(raise_for_status=lambda: SimpleNamespace(json=lambda: {"tariffs": catalog}))
        client = SimpleNamespace(get=AsyncMock(return_value=response))
        manager = AsyncMock()
        manager.__aenter__.return_value = client
        with (patch.object(service.httpx, "AsyncClient", return_value=manager),
              patch.object(service, "_subscriber", return_value={"tariff": "Базовый"})):
            prepared = await service.prepare_tariff_change("demo", "семейный")
        self.assertEqual(prepared["details"]["expected_terms"], {
            "current_tariff": "Базовый", "target_tariff": "Семейный", "current_price": "440", "target_price": "890",
        })

    async def test_contacts_execution_forwards_the_operation_key(self):
        response = SimpleNamespace(raise_for_status=lambda: SimpleNamespace(json=lambda: {"outcome": "updated"}))
        client = SimpleNamespace(post=AsyncMock(return_value=response))
        manager = AsyncMock()
        manager.__aenter__.return_value = client
        with patch.object(service.httpx, "AsyncClient", return_value=manager):
            await service.execute_action("demo", "contacts_update", '{"phone":"+79001234567"}', "contacts:p1", generation=1)
        self.assertEqual(client.post.await_args.kwargs["json"]["idempotency_key"], "contacts:p1")

    async def test_ticket_retries_share_the_key_for_a_turn(self):
        self.session.trace_id = "tr_first"
        self.session.note = lambda _: None
        self.session.pool = SimpleNamespace(
            resource_of=lambda _: "actions", tool_description=lambda _: "Эскалация",
            tool_schema=lambda _: {"type": "object", "properties": {key: {"type": "string"} for key in (
                "subject", "note", "idempotency_key", "execution_trace_id")},
                "required": ["subject", "note"]},
            call=AsyncMock(return_value={"ticket_id": "t_1"}),
        )
        args = {"subject": "Тема", "note": "Описание"}
        with patch.object(cards, "active", return_value=None):
            self.assertIn("t_1", await orchestrator._escalate(self.session))
        tool = wrap.wrap_mcp_tool(self.session, "create_ticket")
        self.assertNotIn("idempotency_key", tool.params_json_schema["properties"])
        self.assertNotIn("execution_trace_id", tool.params_json_schema["properties"])
        with audit.request_trace() as server_trace:
            model_args = {**args, "idempotency_key": "model", "execution_trace_id": "tr_model"}
            denied = await tool.on_invoke_tool(None, json.dumps(model_args))
            self.assertEqual(json.loads(denied)["reason"], "server_argument")
            self.assertIn("t_1", await tool.on_invoke_tool(None, json.dumps(args)))
        self.assertEqual(self.session.pool.call.await_args.args[2]["execution_trace_id"], server_trace)
        await tool.on_invoke_tool(None, json.dumps(args))
        self.session.trace_id = "tr_second"
        await wrap.call_mcp(self.session, "create_ticket", args)
        keys = [invocation.args[2]["idempotency_key"] for invocation in self.session.pool.call.await_args_list]
        self.assertEqual(keys[:3], ["ticket:tr_first"] * 3)
        self.assertEqual(keys[3], "ticket:tr_second")
