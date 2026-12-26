"""Orders MCP server: read-only order lookups with row-level security.

Run: python -m gap.tools.orders_server   (listens on :9201, path /mcp)
"""

from __future__ import annotations

import os
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from strands.tools.mcp.mcp_instrumentation import mcp_instrumentation

from gap import telemetry
from gap.policy import client as policy
from gap.settings import AUD_ORDERS_MCP, settings
from gap.telemetry import tool_span
from gap.tools.common import JwtVerifier, audit, auth_settings, current_identity, load_orders

PORT = int(os.environ.get("ORDERS_MCP_PORT", "9201"))

# Join each tool call to the calling agent's trace: Strands sends the context in `_meta`.
telemetry.setup("orders-mcp", start_traces=False)
mcp_instrumentation()

mcp = FastMCP(
    "orders",
    instructions="Look up customer orders. Results are filtered to the regions the caller may see.",
    token_verifier=JwtVerifier(AUD_ORDERS_MCP),
    auth=auth_settings(AUD_ORDERS_MCP, PORT),
    host=settings.bind_host,
    port=PORT,
    stateless_http=True,
    # Reached only through the gateway, and every call needs a token for this audience.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)
ORDERS = load_orders()
SUMMARY_FIELDS = ("id", "region", "status", "total")


def _visible(order: dict, regions: list[str]) -> bool:
    return "*" in regions or order["region"] in regions


@mcp.tool()
async def list_orders(status: str | None = None) -> dict[str, Any]:
    """List orders the caller is allowed to see, optionally filtered by status."""
    who = current_identity()
    with tool_span("list_orders", who):
        decision = await policy.decide(who, "orders.read", tool="orders.list_orders")
        if not decision.allowed:
            audit("orders.list", who, allowed=False, reason=decision.reason)
            return {"allowed": False, "reason": decision.reason, "orders": []}
        regions = decision.obligations.get("regions", [])
        rows = [{k: o[k] for k in SUMMARY_FIELDS} for o in ORDERS.values()
                if _visible(o, regions) and (status is None or o["status"] == status)]
        audit("orders.list", who, allowed=True, count=len(rows), regions=regions)
        return {"allowed": True, "orders": rows}


@mcp.tool()
async def get_order(order_id: str) -> dict[str, Any]:
    """Fetch one order by id, e.g. ORD-1001."""
    who = current_identity()
    with tool_span("get_order", who):
        order = ORDERS.get(order_id.strip().upper())
        if order is None:
            audit("orders.get", who, order_id=order_id, allowed=False, reason="not found")
            return {"allowed": False, "reason": f"order {order_id} not found"}
        decision = await policy.decide(who, "orders.read", {"region": order["region"]}, tool="orders.get_order")
        audit("orders.get", who, order_id=order["id"], allowed=decision.allowed, reason=decision.reason)
        if not decision.allowed:
            return {"allowed": False, "reason": decision.reason}
        return {"allowed": True, "order": order}


app = mcp.streamable_http_app()

if __name__ == "__main__":
    mcp.run(transport="streamable-http")
