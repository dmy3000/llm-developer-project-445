"""Допуск инструментов агента по проверенным утверждениям JWT."""
from __future__ import annotations

from dataclasses import dataclass, field

from actions.contracts import PREPARE_ACTIONS
from domain.actions import PolicyDecision

IDENTITY_ARGS = {"user_id", "account", "subscriber", "msisdn", "sub"}


@dataclass
class Allowlist:
    sub: str
    role: str
    scopes: list[str] = field(default_factory=list)
    read_ops: list[str] = field(default_factory=list)
    write_ops: list[str] = field(default_factory=list)


def allowlist_from_claims(claims: dict) -> Allowlist:
    sub, role, scopes = claims["sub"], claims["role"], claims["scope"].split()
    reads = ["get_my_profile", "search_kb"]
    if role == "client":
        reads.append("create_ticket")
    if "tariffs:read" in scopes:
        reads.extend(("get_my_tariff", "list_tariffs"))
    if "charges:read" in scopes:
        reads.append("list_my_charges")
    if role == "operator" and "support:read" in scopes:
        reads.append("get_subscriber_overview")
    writes = list(PREPARE_ACTIONS) if role == "client" and "tariffs:write" in scopes else []
    return Allowlist(sub, role, scopes, reads, writes)


def visible_tools(allowlist: Allowlist, names: list[str]) -> list[str]:
    permitted = set(allowlist.read_ops) | set(allowlist.write_ops)
    return [name for name in names if name in permitted]


def admit(allowlist: Allowlist, operation: str, args: dict) -> PolicyDecision:
    if not visible_tools(allowlist, [operation]):
        return PolicyDecision(False, f"operation_not_allowed:{operation}")
    forbidden = IDENTITY_ARGS & args.keys()
    if "subscriber_id" in args and operation != "get_subscriber_overview":
        forbidden.add("subscriber_id")
    if forbidden:
        return PolicyDecision(False, f"object_from_arguments:{min(forbidden)}")
    if {"policy_grant", "policy_session_id", "idempotency_key", "execution_trace_id"} & args.keys():
        return PolicyDecision(False, "server_argument")
    return PolicyDecision(True)
