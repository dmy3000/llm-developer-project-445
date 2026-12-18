"""Dogwood решает, разрешено ли действие. PDP связывает решение с вызовом."""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn
from dogwood import native
from psycopg import Error as DatabaseError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from core import config, db, internal_auth, demo as sandbox
from domain.actions import TARIFF_REFUSALS
from services.write_receipts import tariff_outcomes

ROOT = Path(__file__).resolve().parent
CARD_TTL_SEC = config.CARD_TTL_SEC
ACTIONS = {"tariff_change", "service_toggle", "contacts_update"}
TARIFF_LIMIT = 2
logger = logging.getLogger(__name__)


def _result(allowed: bool, reason: str = "", **extra) -> dict:
    return {"decision": "Allow" if allowed else "Deny", "reason": reason, **extra}


def _audit(session_id: str, sub: str, stage: str, result: dict, pending_id: str) -> dict:
    try:
        db.execute(
            "insert into policy_events(session_id, sub, action, decision, reason, pending_id)"
            " values (%s, %s, %s, %s, %s, %s)",
            (session_id, sub, stage, result["decision"], result["reason"], pending_id),
        )
    except Exception as exc:  # Журнал решений не меняет вердикт Dogwood.
        logger.warning("Сбой записи решения PDP (%s)", type(exc).__name__)
    return result


def _details(value: object) -> str:
    if not isinstance(value, dict):
        raise ValueError("invalid_details")
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass
class Card:
    pending_id: str
    action: str
    details: str
    expires_at: float
    wall_deadline: float
    confirmed: bool = False
    grant: str | None = None
    status: str = "prepared"
    attempt_id: str | None = None
    grant_retry_ref: str | None = None

    @property
    def key(self) -> str:
        return f"{self.action}:{self.pending_id}"

    @property
    def retry_ref(self) -> str | None:
        if self.status == "not_started" and self.attempt_id is not None:
            return hashlib.sha256(self.attempt_id.encode()).hexdigest()
        return None

    def matches(self, payload: dict) -> bool:
        return (self.pending_id == payload["pending_id"]
                and self.action == payload["action"] and self.details == _details(payload["details"]))


@dataclass
class Session:
    session_id: str
    subject: dict
    authorizer: native.NativeAuthorizer
    cards: dict[str, Card] = field(default_factory=dict)

    def tariff_slots(self, *, excluding: Card | None = None) -> int:
        now = time.monotonic()
        return sum(
            c is not excluding and c.action == "tariff_change" and (
                c.status in {"dispatching", "uncertain", "committed"}
                or (c.status in {"reserved", "claimed"} and now < c.expires_at)
            ) for c in self.cards.values()
        )


class PolicyService:
    def __init__(self) -> None:
        self.policy = (ROOT / "policies" / "tariff.dw").read_text(encoding="utf-8")
        self.schema = (ROOT / "policies" / "schema.cedarschema").read_text(encoding="utf-8")
        report = native.validate_policy(self.policy, self.schema)
        if not report["passed"]:
            raise RuntimeError(f"Политика Dogwood не прошла валидацию: {report['errors']}")
        self.sessions: dict[str, Session] = {}
        self.grants: dict[str, tuple[Session, Card]] = {}

    def open_session(self, session_id: str, subject: dict) -> dict:
        if (not isinstance(session_id, str) or not session_id or not isinstance(subject["sub"], str) or not subject["sub"]
                or subject["role"] not in ("client", "operator")
                or not isinstance(subject["scopes"], list) or not all(isinstance(s, str) for s in subject["scopes"])):
            raise ValueError("invalid_subject")
        facts = {"sub": subject["sub"], "role": subject["role"], "scopes": sorted(set(subject["scopes"]))}
        if session_id in self.sessions:
            return (_result(True) if self.sessions[session_id].subject == facts
                    else _result(False, "subject_changed"))
        self.sessions[session_id] = Session(session_id, facts, native.NativeAuthorizer(self.policy, self.schema))
        return _result(True)

    def authorize(self, session_id: str, stage: str, payload: dict) -> dict:
        s = self.sessions.get(session_id)
        if s is None:
            return _result(False, "policy_session_missing")
        result = self._authorize(s, stage, payload)
        return _audit(session_id, s.subject["sub"], stage, result, payload["pending_id"])

    def _authorize(self, s: Session, stage: str, payload: dict) -> dict:
        pending_id, action = payload["pending_id"], payload["action"]
        details = _details(payload["details"])
        if not isinstance(pending_id, str) or not pending_id or action not in ACTIONS:
            raise ValueError("invalid_card")
        if payload["sub"] != s.subject["sub"]:
            return _result(False, "subject_mismatch")
        if payload["guard_ok"] is not True:
            return _result(False, "guard_not_ok")
        if stage == "Execute" and action == "tariff_change":
            self._reconcile_tariffs(s)
        card = s.cards.get(pending_id)
        replay_reservation = False
        retry_ref = None
        if stage != "Prepare" or card is not None:
            if card is None:
                return _result(False, "card_not_prepared")
            if not card.matches(payload):
                return _result(False, "confirmation_mismatch")
            if time.monotonic() >= card.expires_at:
                return _result(False, "confirmation_expired")
            if stage == "Execute":
                if not card.confirmed:
                    return _result(False, "confirmation_missing")
                retry_ref = payload.get("retry_ref")
                if card.status == "reserved" and card.grant_retry_ref is not None:
                    if retry_ref is None:
                        return _result(False, "retry_confirmation_required")
                    if retry_ref != card.grant_retry_ref:
                        return _result(False, "stale_retry")
                    if s.subject["role"] != "client":
                        return _result(False, "role_has_no_write")
                    if "tariffs:write" not in s.subject["scopes"]:
                        return _result(False, "no_write_scope")
                    replay_reservation = True
                elif retry_ref is not None and retry_ref != card.retry_ref:
                    return _result(False, "stale_retry")
                elif (action in {"tariff_change", "contacts_update"}
                      and card.status == "not_started" and retry_ref is None):
                    return _result(False, "retry_confirmation_required")
                if payload.get("retry_unsubmitted") is True and card.status != "not_started":
                    return _result(False, "result_pending")
            if stage == "Prepare" or (stage == "ConfirmCard" and card.confirmed):
                return _result(True)
            if (stage == "Execute" and card.grant is not None and card.status != "not_started"
                    and not replay_reservation):
                if card.status == "reserved":
                    return _result(True, grant=card.grant)
                return _result(False, "permission_used")

        if stage == "Prepare":
            expires_at = payload["expires_at"]
            if type(expires_at) not in (int, float):
                raise ValueError("invalid_expiration")
            remaining = expires_at - time.time()
            if not 0 < remaining <= CARD_TTL_SEC:
                return _result(False, "confirmation_expired")
            deadline = time.monotonic() + remaining

        tariff_slots = s.tariff_slots(excluding=card if replay_reservation else None)
        verdict = s.authorizer.authorize_request(
            f"Tel::Action::{stage}", f'Tel::OAuthUser::{json.dumps(s.subject["sub"])}',
            'Tel::Gateway::"pdp"', {
                "pending_id": pending_id, "action": action, "details": details,
                **s.subject, "guard_ok": payload["guard_ok"], "tariff_slots": tariff_slots,
            },
        )
        if verdict != "Allow":
            if s.subject["role"] != "client":
                return _result(False, "role_has_no_write")
            if "tariffs:write" not in s.subject["scopes"]:
                return _result(False, "no_write_scope")
            if stage == "Execute" and action == "tariff_change" and tariff_slots >= TARIFF_LIMIT:
                return _result(False, "session_limit")
            return _result(False, "deny_by_default")

        if replay_reservation:
            return _result(True, grant=card.grant)
        if stage == "Prepare":
            s.cards[pending_id] = Card(pending_id, action, details, deadline, expires_at)
        elif stage == "ConfirmCard":
            card.confirmed = True
        else:
            if card.grant is not None:
                self.grants.pop(card.grant)
            card.grant = secrets.token_urlsafe(32)
            card.grant_retry_ref = retry_ref
            card.attempt_id = None
            card.status = "reserved"
            self.grants[card.grant] = (s, card)
            return _result(True, grant=card.grant)
        return _result(True)

    def _reconcile_tariffs(self, session: Session) -> None:
        started = {c.key: c for c in session.cards.values()
                   if c.action == "tariff_change" and c.status in {"dispatching", "uncertain"}}
        if not started:
            return
        try:
            outcomes = tariff_outcomes(session.subject["sub"], list(started))
        except DatabaseError as exc:
            logger.warning("Итог тарифной операции недоступен (%s)", type(exc).__name__)
            return
        for key, outcome in outcomes.items():
            if outcome == "executed":
                started[key].status = "committed"
            elif outcome in TARIFF_REFUSALS:
                started[key].status = "failed"

    def status(self, session_id: str, payload: dict) -> dict:
        session = self.sessions.get(session_id)
        if session is None:
            return _result(False, "policy_session_missing")
        card = session.cards.get(payload["pending_id"])
        if (card is None or session.subject["sub"] != payload["sub"] or not card.matches(payload)):
            return _result(False, "permission_mismatch")
        self._reconcile_tariffs(session)
        if card.status == "not_started":
            return _result(True, "not_started", retry_ref=card.retry_ref)
        if time.monotonic() >= card.expires_at and card.status in {"prepared", "reserved", "claimed"}:
            return _result(True, "not_started")
        return _result(True, "result_pending")

    def begin(self, stage: str, payload: dict) -> dict:
        entry = self.grants.get(payload["grant"])
        if entry is None:
            return _result(False, "permission_missing")
        session, card = entry
        attempt = payload["attempt_id"]
        if (session.session_id != payload["session_id"] or session.subject["sub"] != payload["sub"]
                or not card.matches(payload) or payload["idempotency_key"] != card.key):
            return _result(False, "permission_mismatch")
        if not isinstance(attempt, str) or not attempt:
            raise ValueError("invalid_attempt_id")
        if time.monotonic() >= card.expires_at:
            return _result(False, "confirmation_expired")
        if stage == "claim" and card.status == "reserved":
            card.attempt_id = attempt
            card.status = "claimed"
        if card.attempt_id != attempt:
            return _result(False, "permission_used")
        if stage == "claim" and card.status == "claimed":
            return _result(True)
        if stage == "start" and card.status in {"claimed", "dispatching"}:
            card.status = "dispatching"
            return _result(True, expires_at=card.wall_deadline)
        return _result(False, "permission_used")

    def finish(self, payload: dict) -> dict:
        entry = self.grants.get(payload["grant"])
        outcome = payload["status"]
        if outcome not in ("not_started", "committed", "failed", "uncertain"):
            raise ValueError("invalid_status")
        if entry is None:
            return _result(False, "permission_missing")
        session, card = entry
        attempt = payload["attempt_id"]
        if not isinstance(attempt, str) or not attempt:
            raise ValueError("invalid_attempt_id")
        if session.session_id != payload["session_id"] or session.subject["sub"] != payload["sub"]:
            return _result(False, "permission_mismatch")
        # Отмена может прийти раньше ответа на /claim или самого запроса /claim.
        if outcome == "not_started" and card.status == "reserved":
            card.attempt_id = attempt
        if card.attempt_id != attempt:
            return _result(False, "permission_mismatch")
        if card.status == "dispatching" or (
            outcome == "not_started" and card.status in {"reserved", "claimed"}
        ):
            card.status = outcome
        return _result(card.status == outcome, "" if card.status == outcome else "permission_used")


async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


async def policy_endpoint(request: Request) -> JSONResponse:
    path = request.url.path
    demo = not internal_auth.authorized(request)
    if demo and (path not in ("/session", "/authorize", "/confirm") or not internal_auth.local_demo(request)):
        return internal_auth.unauthorized()
    try:
        body = await request.json()
        generation = sandbox.generation()
        state = request.app.state
        if getattr(state, "generation", None) != generation:
            state.policy, state.demo_policy = PolicyService(), PolicyService()
            state.generation = generation
        service = state.demo_policy if demo else state.policy
        if not demo and body.get("generation", generation) != generation:
            return JSONResponse(_result(False, "policy_session_missing"))
        if demo:
            # Учебный вызов проверяет правила в отдельной сессии без доступа к /claim.
            if not isinstance(body, dict) or not isinstance(body.get("session_id"), str) or not body["session_id"]:
                return internal_auth.unauthorized()
            body["session_id"] += ":demo"
            if path == "/session":
                subject = body["subject"]
                if not any(user.sub == subject["sub"] and user.role == subject["role"]
                           and set(subject["scopes"]) <= set(user.scopes) for user in config.USERS.values()):
                    return internal_auth.unauthorized()
            else:
                payload = body["input"]
                if isinstance(payload["details"], str):
                    payload["details"] = json.loads(payload["details"])
                payload.setdefault("expires_at", time.time() + CARD_TTL_SEC)
        if path == "/session":
            result = service.open_session(body["session_id"], body["subject"])
        elif path in ("/claim", "/start"):
            result = service.begin(path[1:], body)
        elif path == "/status":
            result = service.status(body["session_id"], body["input"])
        elif path == "/finish":
            result = service.finish(body)
        else:
            stage = "ConfirmCard" if path == "/confirm" else body["action"]
            if path == "/authorize" and stage not in ("Prepare", "Execute"):
                raise ValueError("invalid_stage")
            result = service.authorize(body["session_id"], stage, body["input"])
    except (DatabaseError, sandbox.UnsafeDatabase):
        return JSONResponse({"error": "pdp_unavailable"}, status_code=503)
    except (TypeError, ValueError, KeyError, OverflowError, AttributeError):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    if demo:
        result.pop("grant", None)
    return JSONResponse(result)


def build_app() -> Starlette:
    app = Starlette(routes=[
        Route("/health", health, methods=["GET"]),
        *[Route(path, policy_endpoint, methods=["POST"])
          for path in ("/session", "/authorize", "/confirm", "/claim", "/start", "/finish", "/status")],
    ])
    app.state.policy = PolicyService()
    app.state.demo_policy = PolicyService()
    return app


if __name__ == "__main__":
    uvicorn.run(build_app(), host="127.0.0.1", port=config.PDP_PORT, log_level="warning")
