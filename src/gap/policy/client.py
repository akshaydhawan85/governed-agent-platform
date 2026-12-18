"""Client for the policy decision point. Fails closed."""

from __future__ import annotations

import httpx

from gap.identity.tokens import Identity
from gap.policy.engine import Decision
from gap.settings import settings


async def decide(identity: Identity, action: str, resource: dict | None = None,
                 url: str | None = None) -> Decision:
    """Ask the policy service. Any error, timeout or odd answer means *deny*."""
    payload = {
        "subject": {"sub": identity.user, "roles": list(identity.roles), "region": identity.region},
        "action": action,
        "resource": resource,
    }
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.post(f"{url or settings.policy_url}/v1/decide", json=payload)
        resp.raise_for_status()
        body = resp.json()
        return Decision(bool(body["allowed"]), str(body["reason"]), dict(body.get("obligations") or {}))
    except Exception as exc:  # noqa: BLE001 - every failure must deny
        return Decision(False, f"policy service unavailable, denying by default ({type(exc).__name__})")
