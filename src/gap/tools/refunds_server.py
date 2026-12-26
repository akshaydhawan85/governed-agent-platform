"""Refunds MCP server: the one tool that changes something, so it checks the most.

Run: python -m gap.tools.refunds_server   (listens on :9202, path /mcp)
"""

from __future__ import annotations

import os
import uuid
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from strands.tools.mcp.mcp_instrumentation import mcp_instrumentation

from gap import telemetry
from gap.policy import client as policy
from gap.settings import AUD_REFUNDS_MCP, settings
from gap.telemetry import tool_span
from gap.tools.common import JwtVerifier, audit, auth_settings, current_identity, load_orders

PORT = int(os.environ.get("REFUNDS_MCP_PORT", "9202"))

# Join each tool call to the calling agent's trace: Strands sends the context in `_meta`.
telemetry.setup("refunds-mcp", start_traces=False)
mcp_instrumentation()

mcp = FastMCP(
    "refunds",
    instructions="Issue refunds. Limits depend on the caller's role and the order's region and status.",
    token_verifier=JwtVerifier(AUD_REFUNDS_MCP),
    auth=auth_settings(AUD_REFUNDS_MCP, PORT),
    host=settings.bind_host,
    port=PORT,
    stateless_http=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)
ORDERS = load_orders()
REFUNDS: list[dict] = []
# Agents allowed to move money. The gateway enforces the same rule; this server checks
# again so the rule holds where no gateway rule exists (AgentCore Gateway, direct calls).
REFUND_AGENTS = frozenset({"refunds-specialist"})


@mcp.tool()
async def request_refund(order_id: str, amount: float, reason: str) -> dict[str, Any]:
    """Refund part or all of an order. Refunds above your role's limit are refused."""
    who = current_identity()
    with tool_span("request_refund", who):
        order = ORDERS.get(order_id.strip().upper())
        if order is None:
            audit("refunds.request", who, order_id=order_id, amount=amount, allowed=False, reason="not found")
            return {"approved": False, "reason": f"order {order_id} not found"}
        if "refunds:request" not in who.scopes:
            audit("refunds.request", who, order_id=order["id"], amount=amount, allowed=False, reason="missing scope")
            return {"approved": False, "reason": "token lacks the refunds:request scope"}
        if not REFUND_AGENTS & set(who.actors):
            audit("refunds.request", who, order_id=order["id"], amount=amount, allowed=False, reason="wrong agent")
            return {"approved": False, "reason": "refunds may only be issued through the refunds specialist agent"}
        decision = await policy.decide(who, "refunds.request", {
            "region": order["region"], "status": order["status"], "amount": amount, "order_total": order["total"]},
            tool="refunds.request_refund")
        if not decision.allowed:
            audit("refunds.request", who, order_id=order["id"], amount=amount, allowed=False, reason=decision.reason)
            return {"approved": False, "reason": decision.reason}
        refund = {"refund_id": f"RF-{uuid.uuid4().hex[:8].upper()}", "order_id": order["id"],
                  "amount": round(float(amount), 2), "reason": reason, "issued_by": who.user, "via": list(who.actors)}
        REFUNDS.append(refund)
        audit("refunds.request", who, order_id=order["id"], amount=amount, allowed=True, refund_id=refund["refund_id"])
        return {"approved": True, "refund": refund}


app = mcp.streamable_http_app()

if __name__ == "__main__":
    mcp.run(transport="streamable-http")
