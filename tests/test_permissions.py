"""Проверки JWT и границ разрешения без модели и демо-базы."""
from __future__ import annotations

import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.shared.exceptions import MCPError

from actions import server

from core import config, guardrail_client
from core.server_auth import JwtVerifier
from domain.actions import PolicyDecision
from pdp import service


def setUpModule():
    unittest.enterModuleContext(patch.object(
        guardrail_client, "check", new_callable=AsyncMock, return_value=guardrail_client.Verdict(True, None, True),
    ))


class JwtTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_complete_current_token_for_actions_is_accepted(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        verifier = JwtVerifier(config.RESOURCES["actions"])
        verifier.jwks.get = AsyncMock(return_value=jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True))
        claims = {"iss": config.ISSUER_URL, "aud": verifier.resource, "sub": "u_test",
                  "role": "client", "scope": "tariffs:write", "exp": int(time.time()) + 60}

        def sign(payload):
            return jwt.encode(payload, key, algorithm="RS256", headers={"kid": "test-key"})

        accepted = await verifier.verify_token(sign(claims))
        self.assertEqual(accepted.subject, "u_test")
        self.assertEqual(accepted.scopes, ["tariffs:write"])
        for field in claims:
            with self.subTest(missing=field):
                self.assertIsNone(await verifier.verify_token(sign({k: v for k, v in claims.items() if k != field})))
        for override in ({"exp": int(time.time()) - 1}, {"exp": str(claims["exp"])},
                         {"aud": config.RESOURCES["crm"]}, {"aud": [verifier.resource]},
                         {"iss": "https://example.test"}, {"role": "other"}, {"scope": []}, {"sub": ""}):
            with self.subTest(override=override):
                self.assertIsNone(await verifier.verify_token(sign({**claims, **override})))
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        unrelated = jwt.encode(claims, other, algorithm="RS256", headers={"kid": "test-key"})
        self.assertIsNone(await verifier.verify_token(unrelated))


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.pdp = service.PolicyService()
        self.subject = {"sub": "u_test", "role": "client", "scopes": ["tariffs:write"]}
        self.assertEqual(self.pdp.open_session("session", self.subject)["decision"], "Allow")
        audit = patch.object(service, "_audit", side_effect=lambda _, __, ___, result, pending_id: result)
        audit.start()
        self.addCleanup(audit.stop)
        lookup = patch.object(service, "tariff_outcomes", return_value={})
        self.outcomes = lookup.start()
        self.addCleanup(lookup.stop)

    def card(self, pending_id, action="tariff_change"):
        return {"sub": "u_test", "action": action, "pending_id": pending_id, "guard_ok": True,
                "expires_at": time.time() + 30, "details": {"target": "подтверждено"}}

    def authorize(self, stage, card):
        return self.pdp.authorize("session", stage, card)

    def permit(self, card):
        self.assertEqual(self.authorize("Prepare", card)["decision"], "Allow")
        self.assertEqual(self.authorize("ConfirmCard", card)["decision"], "Allow")
        result = self.authorize("Execute", card)
        self.assertEqual(result["decision"], "Allow")
        return {**card, "session_id": "session", "grant": result["grant"], "attempt_id": "attempt1",
                "idempotency_key": f"{card['action']}:{card['pending_id']}"}

    def test_guard_required_by_dogwood_and_pdp_including_replays(self):
        card = self.card("guard")
        auth = service.native.NativeAuthorizer(self.pdp.policy, self.pdp.schema)
        for stage in ("Prepare", "ConfirmCard", "Execute"):
            with self.subTest(stage=stage):
                for flag, expected in ((False, "Deny"), (True, "Allow")):
                    verdict = auth.authorize_request(
                        f"Tel::Action::{stage}", 'Tel::OAuthUser::"u_test"', 'Tel::Gateway::"pdp"',
                        {**self.subject, "pending_id": "guard", "action": card["action"], "details": "{}",
                         "guard_ok": flag, "tariff_slots": 0},
                    )
                    self.assertEqual(verdict, expected)
                denied = {**card, "guard_ok": False}
                self.assertEqual(self.authorize(stage, denied)["reason"], "guard_not_ok")
                allowed = self.authorize(stage, card)
                self.assertEqual(allowed["decision"], "Allow")
                self.assertEqual(self.authorize(stage, denied)["reason"], "guard_not_ok")
                self.assertEqual(self.authorize(stage, card), allowed)

    def test_confirm_and_claim_are_bound_and_expire_with_card(self):
        card = self.card("one")
        self.assertEqual(self.authorize("ConfirmCard", card)["reason"], "card_not_prepared")
        self.assertEqual(self.authorize("Prepare", card)["decision"], "Allow")
        changed = {**card, "details": {"target": "другое"}}
        self.assertEqual(self.authorize("ConfirmCard", changed)["reason"], "confirmation_mismatch")
        self.assertEqual(self.authorize("Execute", card)["reason"], "confirmation_missing")
        approved = self.permit(card)
        for override in ({"sub": "u_other"}, {"session_id": "other"}, {"pending_id": "other"},
                         {"action": "contacts_update"}, {"details": {}}, {"idempotency_key": "other"}):
            with self.subTest(override=override):
                self.assertEqual(self.pdp.begin("claim", {**approved, **override})["reason"], "permission_mismatch")
        deadline = self.pdp.sessions["session"].cards["one"].expires_at
        with patch.object(service.time, "monotonic", return_value=deadline):
            self.assertEqual(self.authorize("ConfirmCard", card)["reason"], "confirmation_expired")
            self.assertEqual(self.authorize("Execute", card)["reason"], "confirmation_expired")
            self.assertEqual(self.pdp.begin("claim", approved)["reason"], "confirmation_expired")

    def test_reconciles_quota_from_terminal_billing_results(self):
        first = self.permit(self.card("one"))
        second = self.permit(self.card("two"))
        third = self.card("three")
        self.authorize("Prepare", third)
        self.authorize("ConfirmCard", third)
        for record in (first, second):
            self.assertEqual(self.pdp.begin("claim", record)["decision"], "Allow")
            self.assertEqual(self.pdp.begin("start", record)["decision"], "Allow")
        self.assertEqual(self.authorize("Execute", third)["reason"], "session_limit")

        self.outcomes.return_value = {first["idempotency_key"]: "executed"}
        self.assertEqual(self.authorize("Execute", third)["reason"], "session_limit")
        self.outcomes.return_value = {second["idempotency_key"]: "daily_limit"}
        self.assertEqual(self.authorize("Execute", third)["decision"], "Allow")
        self.assertEqual(self.pdp.sessions["session"].cards["one"].status, "committed")
        self.assertEqual(self.pdp.sessions["session"].cards["two"].status, "failed")

    def test_releases_expired_claim_but_preserves_possible_dispatch(self):
        first = self.permit(self.card("one"))
        second = self.permit(self.card("two"))
        for approved in (first, second):
            self.assertEqual(self.pdp.begin("claim", approved)["decision"], "Allow")
        self.assertEqual(self.pdp.begin("start", second)["decision"], "Allow")
        session = self.pdp.sessions["session"]
        deadline = max(card.expires_at for card in session.cards.values())
        with patch.object(service.time, "monotonic", return_value=deadline + 1):
            self.assertEqual(session.tariff_slots(), 1)
            self.assertEqual(self.pdp.begin("start", first)["reason"], "confirmation_expired")
            self.assertEqual(self.pdp.status("session", first)["reason"], "not_started")
            self.assertEqual(self.pdp.status("session", second)["reason"], "result_pending")

    def test_old_attempt_cannot_reset_reissued_permission(self):
        approved = self.permit(self.card("one"))
        self.assertEqual(self.pdp.begin("claim", approved)["decision"], "Allow")
        self.assertEqual(self.pdp.begin("start", approved)["decision"], "Allow")
        ended = {**approved, "status": "not_started"}
        self.assertEqual(self.pdp.finish(ended)["decision"], "Allow")
        self.assertEqual(self.pdp.finish(ended)["decision"], "Allow")
        reference = self.pdp.status("session", approved)["retry_ref"]
        self.assertEqual(self.authorize("Execute", approved)["reason"], "retry_confirmation_required")
        request = {**approved, "retry_ref": reference}
        deadline = self.pdp.sessions["session"].cards["one"].expires_at
        with patch.object(service.time, "monotonic", return_value=deadline):
            self.assertEqual(self.authorize("Execute", request)["reason"], "confirmation_expired")
        new = self.authorize("Execute", request)
        self.assertNotEqual(new["grant"], approved["grant"])
        self.assertEqual(self.authorize("Execute", request), new)
        retry = {**approved, "grant": new["grant"], "attempt_id": "attempt2"}
        self.assertEqual(self.pdp.begin("claim", retry)["decision"], "Allow")
        self.assertEqual(self.authorize("Execute", request)["reason"], "stale_retry")
        self.assertEqual(self.pdp.finish(ended)["reason"], "permission_missing")
        self.assertEqual(self.pdp.begin("start", retry)["decision"], "Allow")
        self.assertEqual(self.pdp.sessions["session"].tariff_slots(), 1)

    def test_reserved_retry_keeps_quota_deadline_and_authorization(self):
        occupied = self.permit(self.card("other"))
        approved = self.permit(self.card("one"))
        self.assertEqual(self.pdp.finish({**approved, "status": "not_started"})["decision"], "Allow")
        reference = self.pdp.status("session", approved)["retry_ref"]
        request = {**approved, "retry_ref": reference}
        reservation = self.authorize("Execute", request)
        session = self.pdp.sessions["session"]
        card = session.cards["one"]
        deadline = card.expires_at

        self.assertEqual(self.authorize("Execute", request), reservation)
        self.assertEqual(session.tariff_slots(), 2)
        self.assertEqual(len(self.pdp.grants), 2)
        self.assertIn(occupied["grant"], self.pdp.grants)
        self.assertEqual(card.expires_at, deadline)
        self.assertEqual(self.authorize("Execute", approved)["reason"], "retry_confirmation_required")
        for override in ({"retry_ref": "old"}, {"sub": "u_other"}, {"details": {}}, {"guard_ok": False}):
            with self.subTest(override=override):
                self.assertEqual(self.authorize("Execute", {**request, **override})["decision"], "Deny")
        self.pdp.open_session("other-session", self.subject)
        self.assertEqual(self.pdp.authorize("other-session", "Execute", request)["decision"], "Deny")
        for subject in ({"scopes": []}, {"role": "operator"}):
            with self.subTest(subject=subject), patch.dict(session.subject, subject):
                self.assertEqual(self.authorize("Execute", request)["decision"], "Deny")
        with patch.object(service.time, "monotonic", return_value=deadline):
            self.assertEqual(self.authorize("Execute", request)["reason"], "confirmation_expired")
        first_claim = {**approved, "grant": reservation["grant"], "attempt_id": "first-claim"}
        self.assertEqual(self.pdp.begin("claim", first_claim)["decision"], "Allow")
        self.assertEqual(self.pdp.begin("claim", {**first_claim, "attempt_id": "second-claim"})["decision"], "Deny")
        self.assertEqual(self.authorize("Execute", request)["decision"], "Deny")

    def test_cancellation_precedes_delayed_claim_and_start(self):
        approved = self.permit(self.card("one"))
        self.assertEqual(self.pdp.finish({**approved, "status": "not_started"})["decision"], "Allow")
        self.assertEqual(self.pdp.begin("claim", approved)["reason"], "permission_used")
        self.assertEqual(self.pdp.begin("start", approved)["reason"], "permission_used")
        self.assertEqual(self.pdp.sessions["session"].tariff_slots(), 0)

    def test_service_retry_requires_known_not_started_at_grant_issuance(self):
        card = self.card("one", action="service_toggle")
        previous = self.permit(card)
        request = {**card, "retry_unsubmitted": True}
        self.assertEqual(self.pdp.status("session", card)["reason"], "result_pending")
        self.assertEqual(self.authorize("Execute", request)["reason"], "result_pending")
        self.assertEqual(self.pdp.begin("claim", previous)["decision"], "Allow")
        self.assertEqual(self.pdp.begin("start", previous)["decision"], "Allow")
        self.assertEqual(self.authorize("Execute", request)["reason"], "result_pending")
        self.assertEqual(self.pdp.finish({**previous, "status": "not_started"})["decision"], "Allow")
        self.assertEqual(self.pdp.status("session", card)["reason"], "not_started")
        retry = self.authorize("Execute", request)
        self.assertEqual(retry["decision"], "Allow")
        self.assertNotEqual(retry["grant"], previous["grant"])
        self.assertEqual(self.authorize("Execute", request)["reason"], "result_pending")
        self.assertEqual(self.pdp.begin("start", previous)["reason"], "permission_missing")

    def test_unknown_service_toggle_cannot_be_executed_again(self):
        approved = self.permit(self.card("one", action="service_toggle"))
        self.assertEqual(self.pdp.begin("claim", approved)["decision"], "Allow")
        self.assertEqual(self.pdp.begin("start", approved)["decision"], "Allow")
        self.assertEqual(self.pdp.finish({**approved, "status": "uncertain"})["decision"], "Allow")
        self.assertEqual(self.pdp.begin("claim", {**approved, "attempt_id": "attempt2"})["reason"], "permission_used")


class PolicyTransportTests(unittest.IsolatedAsyncioTestCase):
    async def execute_with_lost_reply(self, lost_path: str, times: int, *, lose_finish: bool = False):
        policy = PolicyTests()
        policy.setUp()
        self.addCleanup(policy.doCleanups)
        card = policy.permit(policy.card("one"))
        seen = []

        async def send(path, payload):
            seen.append((path, payload.copy()))
            if path == "/finish":
                if lose_finish:
                    return PolicyDecision(False, "pdp_unavailable")
                result = policy.pdp.finish(payload)
            else:
                result = policy.pdp.begin(path[1:], payload)
            if path == lost_path and sum(name == path for name, _ in seen) <= times:
                return PolicyDecision(False, "pdp_unavailable")
            return PolicyDecision(result["decision"] == "Allow", result["reason"], expires_at=result.get("expires_at"))

        token = SimpleNamespace(subject=card["sub"], claims={"role": "client"}, scopes=["tariffs:write"])
        mutate = AsyncMock(return_value={"outcome": "executed"})
        with (patch.object(server, "get_access_token", return_value=token),
              patch.object(server.policy_client, "request", side_effect=send),
              patch.object(server.actions, "execute_action", mutate)):
            args = (card["action"], json.dumps(card["details"]), card["pending_id"],
                    card["idempotency_key"], card["grant"], card["session_id"])
            if times < 2:
                self.assertEqual((await server.execute_action(*args))["outcome"], "executed")
            else:
                with self.assertRaises(MCPError) as error:
                    await server.execute_action(*args)
                self.assertEqual(error.exception.data["reason"], "pdp_unavailable")
        self.assertEqual(len({entry["attempt_id"] for _, entry in seen}), 1)
        return policy.pdp.sessions["session"], mutate, seen

    async def test_one_lost_policy_response_uses_the_same_attempt(self):
        for path in ("/claim", "/start", "/finish"):
            with self.subTest(path=path):
                session, mutate, seen = await self.execute_with_lost_reply(path, 1)
                self.assertEqual([name for name, _ in seen].count(path), 2)
                mutate.assert_awaited_once()
                self.assertEqual(session.cards["one"].status, "committed")

    async def test_lost_claim_answers_and_unreachable_finish_leave_only_an_expiring_claim(self):
        session, mutate, seen = await self.execute_with_lost_reply("/claim", 2, lose_finish=True)
        self.assertEqual([name for name, _ in seen], ["/claim", "/claim", "/finish", "/finish"])
        mutate.assert_not_awaited()
        self.assertEqual(session.cards["one"].status, "claimed")
        with patch.object(service.time, "monotonic", return_value=session.cards["one"].expires_at + 1):
            self.assertEqual(session.tariff_slots(), 0)

    async def test_lost_start_answers_record_not_started_without_a_business_call(self):
        session, mutate, seen = await self.execute_with_lost_reply("/start", 2)
        mutate.assert_not_awaited()
        self.assertEqual(seen[-1][1]["status"], "not_started")
        self.assertEqual(session.tariff_slots(), 0)

    async def test_lost_finish_keeps_dispatch_until_reconciliation(self):
        session, mutate, seen = await self.execute_with_lost_reply("/finish", 0, lose_finish=True)
        mutate.assert_awaited_once()
        self.assertEqual(session.cards["one"].status, "dispatching")
        self.assertEqual([name for name, _ in seen].count("/finish"), 2)


if __name__ == "__main__":
    unittest.main()
