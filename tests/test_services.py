"""Tool servers called directly, the way the gateway calls them, with real tokens."""

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import exchange, login


def tool_token(user: str, audience: str) -> str:
    """Walk the real chain: console login -> concierge -> gateway -> tool audience."""
    gateway = exchange(login(user), "agent-gateway", "support-concierge")
    return exchange(gateway, audience, "agent-gateway")


def refund_token(user: str) -> str:
    """The refund chain: concierge -> gateway -> refunds specialist -> gateway -> refunds tool."""
    gateway = exchange(login(user), "agent-gateway", "support-concierge")
    specialist = exchange(gateway, "refunds-specialist", "agent-gateway")
    gateway_again = exchange(specialist, "agent-gateway", "refunds-specialist")
    return exchange(gateway_again, "refunds-mcp", "agent-gateway")


async def call(port: int, token: str, tool: str, **args) -> dict:
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http, \
            streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http) as (read, write, _), \
            ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool(tool, args)
        assert not result.isError, result.content
        return result.structuredContent


async def test_rows_are_filtered_by_region(stack):
    out = await call(9201, tool_token("alice", "orders-mcp"), "list_orders")
    assert {o["region"] for o in out["orders"]} == {"EU"} and len(out["orders"]) == 4
    assert all("note" not in o for o in out["orders"])  # list view is a summary

    out = await call(9201, tool_token("carol", "orders-mcp"), "list_orders")
    assert len(out["orders"]) == 8


async def test_other_region_order_is_refused(stack):
    out = await call(9201, tool_token("alice", "orders-mcp"), "get_order", order_id="ORD-2001")
    assert out["allowed"] is False and "region US" in out["reason"]


def test_token_for_another_audience_is_rejected(stack):
    gateway_token = exchange(login("alice"), "agent-gateway", "support-concierge")
    resp = httpx.post("http://127.0.0.1:9201/mcp", headers={"Authorization": f"Bearer {gateway_token}",
                                                            "Accept": "application/json, text/event-stream"},
                      json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["www-authenticate"]


def test_no_token_is_rejected(stack):
    resp = httpx.post("http://127.0.0.1:9202/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp.status_code == 401


@pytest.mark.parametrize("user, order, amount, approved, reason", [
    ("alice", "ORD-1001", 50, True, None),
    ("alice", "ORD-1002", 150, False, "escalate to a supervisor"),
    ("alice", "ORD-2001", 20, False, "region US"),
    ("alice", "ORD-1003", 10, False, "not refundable"),
    ("bob", "ORD-2002", 500, True, None),
])
async def test_refund_limits(stack, user, order, amount, approved, reason):
    out = await call(9202, refund_token(user), "request_refund", order_id=order, amount=amount, reason="test")
    assert out["approved"] is approved
    if approved:
        assert out["refund"]["issued_by"] == user
        assert out["refund"]["via"] == ["agent-gateway", "refunds-specialist", "agent-gateway", "support-concierge"]
    else:
        assert reason in out["reason"]


async def test_refund_needs_the_scope(stack):
    out = await call(9202, refund_token("carol"), "request_refund", order_id="ORD-1001", amount=5, reason="test")
    assert out["approved"] is False and "scope" in out["reason"]


async def test_refund_must_come_through_the_specialist(stack):
    out = await call(9202, tool_token("alice", "refunds-mcp"), "request_refund",
                     order_id="ORD-1001", amount=5, reason="test")
    assert out["approved"] is False and "refunds specialist" in out["reason"]


def test_specialist_rejects_unauthenticated_calls_and_card_fetches(stack):
    assert httpx.get("http://127.0.0.1:9300/.well-known/agent-card.json").status_code == 401
    token = exchange(exchange(login("alice"), "agent-gateway", "support-concierge"), "refunds-specialist",
                     "agent-gateway")
    card = httpx.get("http://127.0.0.1:9300/.well-known/agent-card.json",
                     headers={"Authorization": f"Bearer {token}"}).json()
    assert card["name"] == "refunds-specialist" and "bearer" in card["securitySchemes"]
    resp = httpx.post("http://127.0.0.1:9300/", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                                      "params": {}})
    assert resp.status_code == 401


def test_concierge_requires_a_user_token(stack):
    assert httpx.post("http://127.0.0.1:8080/chat", json={"message": "hi"}).status_code == 401
    wrong_audience = exchange(login("alice"), "agent-gateway", "support-concierge")
    resp = httpx.post("http://127.0.0.1:8080/chat", json={"message": "hi"},
                      headers={"Authorization": f"Bearer {wrong_audience}"})
    assert resp.status_code == 401
