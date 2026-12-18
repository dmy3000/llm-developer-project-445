"""Проверки изоляции учебного HTTP API от исполнения действий."""
from __future__ import annotations

import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from starlette.applications import Starlette

from core import config, internal_auth, issuer
from pdp import service
from services import rest


class DemoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "token"
        self.enterContext(patch.object(internal_auth, "_TOKEN_FILE", self.path))
        self.enterContext(patch.dict(os.environ, INTERNAL_SERVICE_TOKEN=""))
        self.enterContext(patch.object(service.db, "execute"))
        self.enterContext(patch.object(service.sandbox, "generation", return_value=1))
        internal_auth.provision()

    def client(self, app):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")

    def test_provision_is_private_and_idempotent(self):
        initial = internal_auth.headers()
        self.assertTrue(initial)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        internal_auth.provision()
        self.assertTrue(initial == internal_auth.headers())

    async def test_policy_simulation_cannot_issue_or_claim_permissions(self):
        app = service.build_app()
        subject = {"sub": "u_4f2a", "role": "client", "scopes": ["tariffs:read", "tariffs:write"]}
        body = {"session_id": "sample", "subject": subject}
        payload = {**subject, "action": "tariff_change", "guard_ok": True, "details": "{}", "pending_id": "p"}
        async with self.client(app) as c:
            self.assertEqual((await c.post("/session", json=body)).json()["decision"], "Allow")
            for stage in ("Prepare", "ConfirmCard", "Execute"):
                path = "/confirm" if stage == "ConfirmCard" else "/authorize"
                data = {"session_id": "sample", "action": stage, "input": payload}
                result = (await c.post(path, json=data)).json()
                self.assertEqual(result["decision"], "Allow")
                self.assertNotIn("grant", result)
            self.assertFalse(app.state.policy.sessions)
            self.assertFalse(app.state.policy.grants)
            self.assertEqual((await c.post("/claim", json={})).status_code, 401)
            real = await c.post("/authorize", json=data, headers=internal_auth.headers())
            self.assertEqual(real.json()["reason"], "policy_session_missing")

    async def test_demo_cannot_issue_action_token_or_change_data(self):
        app = Starlette(routes=issuer.issuer_routes() + rest.mock_routes())
        async with self.client(app) as c:
            body = {"user": "anna", "resource": config.RESOURCES["actions"]}
            self.assertEqual((await c.post("/token", json=body)).status_code, 401)
            for path in ("/mock/admin/reset", "/mock/billing/tariff-change", "/mock/crm/contacts"):
                self.assertEqual((await c.post(path, json={})).status_code, 401)
            body["resource"] = config.RESOURCES["crm"]
            self.assertEqual((await c.post("/token", json=body)).status_code, 200)
            for headers in ({"Origin": "http://example.org"}, {"Host": "example.org"},
                            {internal_auth.HEADER: "invalid"}):
                self.assertEqual((await c.post("/token", json=body, headers=headers)).status_code, 401)
            with patch.dict(os.environ, INTERNAL_SERVICE_TOKEN=secrets.token_urlsafe(32)):
                self.assertEqual((await c.post("/token", json=body)).status_code, 401)
