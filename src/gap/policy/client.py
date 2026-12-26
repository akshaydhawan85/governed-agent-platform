"""Client for the policy decision point. Fails closed.

A tool server names the tool it serves (``tool=``). The request then carries the token's
scopes, channel and act chain, and the policy service runs all five authorization layers
(``gap.policy.layers.layered_decision``). The trace id stands in for the session id, so an
agent's tools are frozen for the request. Without ``tool`` only the role rule (L4) decides.
"""

from __future__ import annotations

import httpx
from opentelemetry.trace import SpanKind

from gap import telemetry
from gap.identity.tokens import Identity
from gap.policy.engine import Decision, PolicyEngine
from gap.policy.layers import Authorizer, decide_request, layered_decision
from gap.settings import settings

_embedded: PolicyEngine | None = None
_embedded_layers: Authorizer | None = None


async def decide(identity: Identity, action: str, resource: dict | None = None,
                 url: str | None = None, *, tool: str | None = None) -> Decision:
    """Ask the policy service (or the in-process engine). Any error means *deny*."""
    with telemetry.tracer().start_as_current_span(f"policy.decide {action}", kind=SpanKind.CLIENT,
                                                  attributes={"gap.policy.action": action}) as span:
        decision = await _decide(identity, action, resource, url, tool)
        span.set_attribute("gap.decision.allowed", decision.allowed)
        span.set_attribute("gap.decision.reason", decision.reason)
        return decision


def _payload(identity: Identity, action: str, resource: dict | None, tool: str | None) -> dict:
    payload: dict = {
        "subject": {"sub": identity.user, "roles": list(identity.roles), "region": identity.region},
        "action": action,
        "resource": resource,
    }
    if tool is not None:
        claims = identity.claims or {}
        payload["subject"].update(scopes=sorted(identity.scopes), channel=claims.get("channel"),
                                  customer_id=claims.get("customer_id"))
        payload.update(tool=tool, actors=list(reversed(identity.actors)), session_id=telemetry.current_trace_id())
    return payload


async def _decide(identity: Identity, action: str, resource: dict | None, url: str | None,
                  tool: str | None = None) -> Decision:
    payload = _payload(identity, action, resource, tool)
    target = url or settings.policy_url
    try:
        if target == "embedded":
            global _embedded, _embedded_layers
            _embedded = _embedded or PolicyEngine()
            if tool is None:
                return _embedded.decide(payload["subject"], action, resource)
            if _embedded_layers is None:
                from gap.privacy.consent import ConsentRegistry

                _embedded_layers = Authorizer(_embedded, ConsentRegistry(), require_agent=False)
            request = decide_request(payload["subject"], tool, actors=payload["actors"],
                                     session_id=payload["session_id"], resource=resource)
            return layered_decision(_embedded_layers, request, action)
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.post(f"{target}/v1/decide", json=payload, headers=telemetry.inject())
        resp.raise_for_status()
        body = resp.json()
        return Decision(bool(body["allowed"]), str(body["reason"]), dict(body.get("obligations") or {}))
    except Exception as exc:  # noqa: BLE001 - every failure must deny
        return Decision(False, f"policy service unavailable, denying by default ({type(exc).__name__})")
