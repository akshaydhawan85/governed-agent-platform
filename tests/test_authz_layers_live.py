"""The five layers on the live tool path: /v1/decide with a tool, as the MCP servers call it."""

import asyncio
import copy
import dataclasses
import itertools

import pytest
from fastapi.testclient import TestClient

from gap.identity.actchain import ActChain
from gap.identity.idp import DEMO_USERS
from gap.identity.tokens import identity_from_claims
from gap.policy import client as policy
from gap.policy.engine import PolicyEngine
from gap.policy.layers import DEFAULT_CHANNEL, Authorizer, decide_request, layered_decision
from gap.policy.service import create_app
from gap.privacy.consent import ConsentRegistry

CONCIERGE = ("support-concierge", "agent-gateway")
SPECIALIST = ("support-concierge", "agent-gateway", "refunds-specialist", "agent-gateway")


def identity(user, actors=CONCIERGE, *, channel="support-console", scope=None, **extra):
    """An identity as a tool server sees it: claims from the demo IdP, with the act chain."""
    u = DEMO_USERS[user]
    claims = {"sub": user, "roles": u["roles"], "region": u["region"], "scope": scope or u["scope"],
              "client_id": actors[-1] if actors else "support-console", **extra}
    if channel is not None:
        claims["channel"] = channel
    if act := ActChain(user, tuple(actors)).to_claim():
        claims["act"] = act
    return identity_from_claims(claims)


@pytest.fixture()
def decider(tmp_path):
    engine = PolicyEngine()
    engine.policies = copy.deepcopy(engine.policies)
    return Authorizer(engine, ConsentRegistry(tmp_path / "consent.json"), require_agent=False)


def ask(decider, who, tool, action, resource=None, session_id=None):
    payload = policy._payload(who, action, resource, tool)
    request = decide_request(payload["subject"], tool, actors=payload["actors"], session_id=session_id,
                             resource=resource)
    return layered_decision(decider, request, action)


# Every call the demo makes: who, through which agent, which tool, on what.
REFUNDS = [{"region": r, "status": s, "amount": a, "order_total": 240.0}
           for r, s, a in itertools.product(("EU", "US"), ("delivered", "returned"), (5, 50, 150, 800))]
CALLS = ([("orders.list_orders", "orders.read", CONCIERGE, None),
          ("knowledge.search_docs", "docs.read", CONCIERGE, None)]
         + [("orders.get_order", "orders.read", actors, {"region": r})
            for actors in (CONCIERGE, SPECIALIST) for r in ("EU", "US")]
         + [("refunds.request_refund", "refunds.request", SPECIALIST, res) for res in REFUNDS])


@pytest.mark.parametrize("user", sorted(DEMO_USERS))
def test_every_demo_call_gets_exactly_the_role_rules_answer(decider, user):
    """Allowed, reason and obligations unchanged: on today's paths the other layers add no limit."""
    for tool, action, actors, resource in CALLS:
        who = identity(user, actors)
        before = decider.engine.decide({"sub": user, "roles": list(who.roles), "region": who.region}, action,
                                       resource)
        assert ask(decider, who, tool, action, resource) == before, (user, tool, resource)


def test_the_concierge_cannot_refund_even_where_the_role_rule_allows_it(decider):
    refund = {"region": "EU", "status": "delivered", "amount": 50, "order_total": 89.9}
    assert decider.engine.decide({"sub": "alice", "roles": ["support_agent"], "region": "EU"}, "refunds.request",
                                 refund).allowed
    d = ask(decider, identity("alice", CONCIERGE), "refunds.request_refund", "refunds.request", refund)
    assert not d.allowed and d.reason == "agent 'support-concierge' may not use refunds.request_refund " \
                                         "(L3 agent session scope)"


def test_a_token_without_the_tools_scope_is_refused(decider):
    d = ask(decider, identity("alice", scope="orders:read"), "knowledge.search_docs", "docs.read")
    assert not d.allowed and d.reason == "the token lacks the 'kb:read' scope (L2 subject and consent)"


def test_the_customer_portal_narrows_documents_and_offers_no_refunds(decider):
    portal = identity("bob", channel="customer-portal")
    d = ask(decider, portal, "knowledge.search_docs", "docs.read")
    assert d.allowed and d.obligations == {"regions": ["US"], "classifications": ["public"]}
    refund = {"region": "US", "status": "delivered", "amount": 5, "order_total": 50}
    d = ask(decider, identity("bob", SPECIALIST, channel="customer-portal"), "refunds.request_refund",
            "refunds.request", refund)
    assert not d.allowed and d.reason.endswith("(L1 channel)")
    assert not ask(decider, identity("bob", channel="kiosk"), "orders.list_orders", "orders.read").allowed


def test_a_policy_relaxation_mid_session_adds_no_tool(decider):
    agents = decider.engine.policies["agents"]
    who = identity("alice", SPECIALIST)
    assert not ask(decider, who, "knowledge.search_docs", "docs.read", session_id="trace-1").allowed
    agents["refunds-specialist"] = [*agents["refunds-specialist"], "knowledge.search_docs"]
    later = ask(decider, who, "knowledge.search_docs", "docs.read", session_id="trace-1")
    assert not later.allowed and "when this session started" in later.reason
    assert ask(decider, who, "knowledge.search_docs", "docs.read", session_id="trace-2").allowed


def test_revoked_consent_for_the_data_subject_refuses_the_call(decider):
    request = decide_request({"sub": "alice", "roles": ["support_agent"], "region": "EU",
                              "scopes": ["orders:read"], "channel": "support-console"}, "orders.get_order",
                             actors=CONCIERGE, data_subject="C-7", resource={"region": "EU"})
    assert layered_decision(decider, request, "orders.read").allowed
    decider.layers[1].consent.revoke("C-7", "order-history", actor="C-7")
    d = layered_decision(decider, request, "orders.read")
    assert not d.allowed and "has not agreed to 'order-history'" in d.reason


def test_a_customers_own_records_rule_is_never_left_out(decider):
    who = identity("alice", channel="customer-portal", customer_id="C-1")
    who = dataclasses.replace(who, roles=("customer",))
    d = ask(decider, who, "orders.list_orders", "orders.read")
    assert not d.allowed and "own records only" in d.reason  # the orders server cannot filter by customer
    assert not ask(decider, who, "orders.get_order", "orders.read", {"region": "EU"}).allowed  # no customer id


def test_defaults_for_inputs_a_call_site_does_not_have(decider):
    base = ask(decider, identity("carol", CONCIERGE), "knowledge.search_docs", "docs.read")
    assert ask(decider, identity("carol", CONCIERGE, channel=None), "knowledge.search_docs", "docs.read") == base
    assert decide_request({"sub": "x"}, "orders.list_orders").channel == DEFAULT_CHANNEL
    no_chain = ask(decider, identity("carol", ()), "knowledge.search_docs", "docs.read")  # e.g. an external IdP
    assert no_chain == base
    assert not ask(decider, identity("carol", ()), "refunds.request_refund", "refunds.request",
                   REFUNDS[0]).allowed  # L4 still refuses an auditor
    d = ask(decider, identity("alice"), "orders.list_orders", "docs.read")
    assert not d.allowed and "is not a tool for 'docs.read'" in d.reason


# ------------------------------------------------------------ service and client
def test_the_service_runs_the_layers_only_when_a_tool_is_named(tmp_path):
    service = TestClient(create_app(consent=ConsentRegistry(tmp_path / "consent.json")))
    subject = {"sub": "alice", "roles": ["support_agent"], "region": "EU"}
    refund = {"region": "EU", "status": "delivered", "amount": 50, "order_total": 89.9}
    old = service.post("/v1/decide", json={"subject": subject, "action": "refunds.request", "resource": refund})
    assert old.json()["allowed"] is True and old.json()["obligations"] == {"regions": ["EU"], "max_amount": 100}
    body = policy._payload(identity("alice", CONCIERGE), "refunds.request", refund, "refunds.request_refund")
    new = service.post("/v1/decide", json=body).json()
    assert new["allowed"] is False and new["reason"].endswith("(L3 agent session scope)")
    body = policy._payload(identity("alice", SPECIALIST), "refunds.request", refund, "refunds.request_refund")
    assert service.post("/v1/decide", json=body).json() == old.json()


def test_the_client_sends_the_chain_and_still_fails_closed(monkeypatch, tmp_path):
    who = identity("alice", SPECIALIST)
    body = policy._payload(who, "orders.read", {"region": "EU"}, "orders.get_order")
    assert body["actors"] == list(SPECIALIST) and body["tool"] == "orders.get_order"
    assert body["subject"]["scopes"] == ["kb:read", "orders:read", "refunds:request"]
    assert body["subject"]["channel"] == "support-console"
    assert "tool" not in policy._payload(who, "docs.read", None, None)  # an action-level question: L4 only
    monkeypatch.chdir(tmp_path)  # the embedded consent registry uses the default path
    embedded = asyncio.run(policy.decide(identity("alice", CONCIERGE), "refunds.request",
                                         {"region": "EU", "status": "delivered", "amount": 5, "order_total": 50},
                                         url="embedded", tool="refunds.request_refund"))
    assert not embedded.allowed and embedded.reason.endswith("(L3 agent session scope)")
    down = asyncio.run(policy.decide(who, "orders.read", {"region": "EU"}, url="http://127.0.0.1:9",
                                     tool="orders.get_order"))
    assert not down.allowed and down.reason.startswith("policy service unavailable")


# ------------------------------------------------------------ the running stack
async def call_tool(port: int, token: str, tool: str, **args) -> dict:
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http, \
            streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http) as (read, write, _), \
            ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool(tool, args)
        assert not result.isError, result.content
        return result.structuredContent


@pytest.mark.integration
def test_the_running_tool_servers_ask_all_five_layers(stack):
    """Calls the role rule (L4) allows, refused by L2 and L3 on the live path."""
    from conftest import exchange, login
    from gap.identity.tokens import exchange_token_sync
    from gap.settings import read_secret

    gateway = exchange(login("alice"), "agent-gateway", "support-concierge")
    # L2: the gateway asks for a narrower scope at the last hop; the role rule alone would allow the search.
    no_kb = exchange_token_sync(gateway, "knowledge-mcp", "agent-gateway", read_secret("agent-gateway"),
                                scope="orders:read")
    out = asyncio.run(call_tool(9203, no_kb, "search_docs", query="returns"))
    assert out == {"allowed": False, "reason": "the token lacks the 'kb:read' scope (L2 subject and consent)",
                   "results": []}
    # L3: the refunds specialist may read one order, but listing orders is not among its tools.
    specialist = exchange(exchange(gateway, "refunds-specialist", "agent-gateway"), "agent-gateway",
                          "refunds-specialist")
    orders = exchange(specialist, "orders-mcp", "agent-gateway")
    assert asyncio.run(call_tool(9201, orders, "get_order", order_id="ORD-1001"))["allowed"] is True
    out = asyncio.run(call_tool(9201, orders, "list_orders"))
    assert out["allowed"] is False and out["reason"] == ("agent 'refunds-specialist' may not use orders.list_orders "
                                                         "(L3 agent session scope)")
