"""HTTP-адаптер доверенных клиентов PDP."""
from __future__ import annotations

import asyncio
import math

import httpx

from core import config, internal_auth
from domain.actions import PolicyDecision


async def request(path: str, body: dict) -> PolicyDecision:
    try:
        async with asyncio.timeout(config.PDP_REQUEST_TIMEOUT_SEC):
            async with httpx.AsyncClient(base_url=config.PDP_URL, trust_env=False,
                                         timeout=config.PDP_REQUEST_TIMEOUT_SEC) as client:
                response = await client.post(path, json=body, headers=internal_auth.headers())
                if response.status_code == 404:
                    return PolicyDecision(False, "policy_session_missing")
                response.raise_for_status()
                result = response.json()
        verdict, reason, grant = result["decision"], result["reason"], result.get("grant")
        expires_at = result.get("expires_at")
        retry_ref = result.get("retry_ref")
        if (verdict in ("Allow", "Deny") and isinstance(reason, str)
                and (grant is None or isinstance(grant, str) and verdict == "Allow")
                and (retry_ref is None or isinstance(retry_ref, str) and retry_ref
                     and verdict == "Allow" and reason == "not_started")
                and (expires_at is None or type(expires_at) in (int, float) and math.isfinite(expires_at))):
            return PolicyDecision(verdict == "Allow", reason, grant, expires_at, retry_ref)
    except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError):
        pass
    return PolicyDecision(False, "pdp_unavailable")
