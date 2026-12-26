"""Five narrowing authorization layers: what each one decides, and that adding one never grants more."""

import copy
import dataclasses
import random

import pytest

from gap.policy.engine import PolicyEngine
from gap.policy.layers import (
    TOP,
    AgentSessionLayer,
    Authorizer,
    AuthzRequest,
    ChannelLayer,
    DataLayer,
    Grant,
    RowRule,
    SessionRegistry,
    SubjectConsentLayer,
    ToolPolicyLayer,
    authorize,
    tool_key,
)

CONCIERGE = ("support-concierge", "agent-gateway")
SPECIALIST = ("support-concierge", "agent-gateway", "refunds-specialist", "agent-gateway")
ORDERS = [
    {"id": "ORD-1", "customer_id": "C-1", "region": "EU", "status": "delivered", "amount": 40},
    {"id": "ORD-2", "customer_id": "C-2", "region": "EU", "status": "delivered", "amount": 90},
    {"id": "ORD-3", "customer_id": "C-1", "region": "US", "status": "shipped", "amount": 20},
    {"id": "ORD-4", "customer_id": "C-3", "region": "US", "status": "returned", "amount": 300},
]


class FakeConsent:
    """Purposes refused per customer; anything not refused is allowed (contract-basis purposes)."""

    def __init__(self):
        self.refused: set[tuple[str, str]] = set()

    def check(self, subject, purpose):
        return (subject, purpose) not in self.refused


@pytest.fixture()
def setup():
    engine = PolicyEngine()
    engine.policies = copy.deepcopy(engine.policies)  # tests below edit the policy
    consent = FakeConsent()
    return Authorizer(engine, consent), engine, consent


def alice(tool, actors=CONCIERGE, **kw):
    return AuthzRequest(tool=tool, user="alice", roles=("support_agent",), region="EU",
                        scopes=frozenset({"orders:read", "refunds:request", "kb:read"}), channel="support-console",
                        actors=actors, **kw)


def customer(tool, customer_id="C-1", **kw):
    return AuthzRequest(tool=tool, user="dana", roles=("customer",), region="EU",
                        scopes=frozenset({"orders:read", "kb:read"}), channel="customer-portal",
                        actors=CONCIERGE, customer_id=customer_id, **kw)


# ----------------------------------------------------------------- each layer
def test_a_support_agent_reads_orders_in_her_region(setup):
    authz, _, _ = setup
    d = authz.authorize(alice("orders.list_orders"))
    assert d.allowed and d.layers[-1] == "L5 data"
    assert [o["id"] for o in d.visible(ORDERS)] == ["ORD-1", "ORD-2"]
    assert d.to_dict()["obligations"]["regions"] == ["EU"]


def test_l1_the_customer_channel_offers_no_refund_tool_and_public_documents_only(setup):
    authz, _, _ = setup
    d = authz.authorize(customer("refunds.request_refund"))
    assert (d.allowed, d.denied_by) == (False, "L1 channel")
    docs = [{"id": "KB-1", "classification": "public", "region": "ALL"},
            {"id": "KB-2", "classification": "internal", "region": "ALL"}]
    staff_view = authz.authorize(alice("knowledge.search_docs")).visible(docs)
    customer_view = authz.authorize(customer("knowledge.search_docs")).visible(docs)
    assert [d["id"] for d in staff_view] == ["KB-1", "KB-2"] and [d["id"] for d in customer_view] == ["KB-1"]


def test_l1_an_unknown_channel_gets_nothing(setup):
    authz, _, _ = setup
    req = alice("orders.list_orders")
    d = authz.authorize(dataclasses.replace(req, channel="kiosk"))
    assert d.denied_by == "L1 channel" and "not known" in d.reason


def test_l2_scope_and_consent(setup):
    authz, _, consent = setup
    carol = AuthzRequest(tool="refunds.request_refund", user="carol", roles=("auditor",), region="ALL",
                         scopes=frozenset({"orders:read", "kb:read"}), channel="support-console", actors=SPECIALIST)
    assert authz.authorize(carol).denied_by == "L2 subject and consent"
    consent.refused.add(("C-2", "order-history"))
    # The customer is named: the call itself is refused.
    d = authz.authorize(alice("orders.get_order", data_subject="C-2", resource=ORDERS[1]))
    assert (d.denied_by, d.reason) == ("L2 subject and consent", "the customer has not agreed to 'order-history'")
    # No customer named (a list): that customer's records drop out, the rest stay.
    assert [o["id"] for o in authz.authorize(alice("orders.list_orders")).visible(ORDERS)] == ["ORD-1"]


def test_l3_the_concierge_may_not_refund_but_the_specialist_may(setup):
    authz, _, _ = setup
    refund = {"region": "EU", "status": "delivered", "amount": 50, "order_total": 89.9}
    d = authz.authorize(alice("refunds.request_refund", resource=refund))
    assert d.denied_by == "L3 agent session scope" and "may not use" in d.reason
    d = authz.authorize(alice("refunds.request_refund", actors=SPECIALIST, resource=refund))
    assert d.allowed and d.grant.max_amount == 100


def test_l3_scope_is_frozen_at_session_start(setup):
    authz, engine, _ = setup
    agents = engine.policies["agents"]
    assert not authz.authorize(alice("knowledge.search_docs", actors=SPECIALIST, session_id="s1")).allowed
    agents["refunds-specialist"] = [*agents["refunds-specialist"], "knowledge.search_docs"]  # policy relaxed
    later = authz.authorize(alice("knowledge.search_docs", actors=SPECIALIST, session_id="s1"))
    assert later.denied_by == "L3 agent session scope" and "when this session started" in later.reason
    assert authz.authorize(alice("knowledge.search_docs", actors=SPECIALIST, session_id="s2")).allowed
    # Tightening still applies mid-session.
    agents["refunds-specialist"] = ["orders.get_order"]
    assert not authz.authorize(alice("knowledge.search_docs", actors=SPECIALIST, session_id="s2")).allowed


def test_l3_sessions_expire_and_are_bounded():
    now = [0.0]
    sessions = SessionRegistry(ttl=10, max_sessions=2, clock=lambda: now[0])
    assert sessions.freeze("a", "x", frozenset({"t1"})) == {"t1"}
    assert sessions.freeze("a", "x", frozenset({"t1", "t2"})) == {"t1"}
    now[0] = 11
    assert sessions.freeze("a", "x", frozenset({"t1", "t2"})) == {"t1", "t2"}  # a new session after expiry
    sessions.freeze("b", "x", frozenset())
    sessions.freeze("c", "x", frozenset())
    assert len(sessions._frozen) == 2


def test_l4_the_policy_engine_still_decides_region_and_limit(setup):
    authz, _, _ = setup
    us_order = {"region": "US", "status": "delivered", "amount": 20, "order_total": 129}
    d = authz.authorize(alice("refunds.request_refund", actors=SPECIALIST, resource=us_order))
    assert d.denied_by == "L4 tool policy" and "region US" in d.reason


def test_l5_a_customer_sees_only_their_own_orders(setup):
    authz, _, _ = setup
    d = authz.authorize(customer("orders.list_orders"))
    assert [o["id"] for o in d.visible(ORDERS)] == ["ORD-1", "ORD-3"]
    other = authz.authorize(customer("orders.get_order", resource=ORDERS[1]))
    assert other.denied_by == "L5 data"
    no_id = authz.authorize(customer("orders.list_orders", customer_id=None))
    assert no_id.visible(ORDERS) == []  # a customer without an id sees nothing


def test_consent_revoked_mid_session_applies_to_the_next_call(setup):
    authz, _, consent = setup
    call = alice("orders.get_order", session_id="s9", data_subject="C-1", resource=ORDERS[0])
    assert authz.authorize(call).allowed
    consent.refused.add(("C-1", "order-history"))
    assert authz.authorize(call).denied_by == "L2 subject and consent"


def test_tool_names_from_either_gateway():
    assert tool_key("orders_get_order") == "orders.get_order"
    assert tool_key("refunds___request_refund") == "refunds.request_refund"
    assert tool_key("knowledge.search_docs") == "knowledge.search_docs"


def test_a_permissive_layer_cannot_undo_a_refusal():
    class Fixed:
        def __init__(self, name, grant):
            self.name, self._grant = name, grant

        def grant(self, request):
            return self._grant

    req = alice("orders.get_order")
    deny = Fixed("deny", Grant(tools=frozenset()))
    everything = Fixed("everything", TOP)
    assert not authorize(req, [deny, everything]).allowed
    assert not authorize(req, [everything, deny]).allowed


# ------------------------------------------------------------ property: never widen
TOOLS = ["orders.list_orders", "orders.get_order", "refunds.request_refund", "knowledge.search_docs"]
REGIONS = ["EU", "US", "APAC", "ALL"]
CLASSES = ["public", "internal", "confidential"]
CUSTOMERS = ["C-1", "C-2", "C-3", None]


def random_row(rng):
    row = {"id": f"R-{rng.randrange(10**6)}", "region": rng.choice(REGIONS), "amount": rng.choice([5, 50, 500])}
    if rng.random() < 0.5:
        row["classification"] = rng.choice(CLASSES)
    if (cid := rng.choice(CUSTOMERS)) is not None:
        row["customer_id"] = cid
    return row


def random_subset(rng, items):
    return None if rng.random() < 0.3 else frozenset(x for x in items if rng.random() < 0.6)


def random_grant(rng):
    rules = []
    for _ in range(rng.randrange(3)):
        allowed = random_subset(rng, CUSTOMERS) or frozenset()
        rules.append(RowRule(f"customer in {sorted(map(str, allowed))}",
                             lambda r, a=allowed: r.get("customer_id") in a))
    return Grant(tools=random_subset(rng, TOOLS), regions=random_subset(rng, ["EU", "US", "APAC"]),
                 classifications=random_subset(rng, CLASSES),
                 max_amount=None if rng.random() < 0.5 else rng.choice([10, 100, 1000]), rows=tuple(rules))


class RandomLayer:
    def __init__(self, rng, i):
        self.name, self._grant = f"random-{i}", random_grant(rng)

    def grant(self, request):
        return self._grant


def real_layers(rng):
    engine = PolicyEngine()
    consent = FakeConsent()
    for cid in CUSTOMERS[:-1]:
        if rng.random() < 0.3:
            consent.refused.add((cid, rng.choice(["order-history", "refund-processing"])))

    def policies():
        return engine.policies

    return [ChannelLayer(policies), SubjectConsentLayer(policies, consent),
            AgentSessionLayer(policies, SessionRegistry()), ToolPolicyLayer(engine), DataLayer(policies)]


def random_request(rng):
    persona = rng.choice([
        dict(user="alice", roles=("support_agent",), region="EU", channel="support-console", customer_id=None),
        dict(user="bob", roles=("supervisor",), region="US", channel="support-console", customer_id=None),
        dict(user="carol", roles=("auditor",), region="ALL", channel="support-console", customer_id=None),
        dict(user="dana", roles=("customer",), region="EU", channel="customer-portal", customer_id="C-1"),
    ])
    resource = random_row(rng) | {"status": rng.choice(["delivered", "shipped"]), "order_total": 600} \
        if rng.random() < 0.5 else None
    return AuthzRequest(tool=rng.choice(TOOLS), scopes=frozenset(rng.sample(["orders:read", "refunds:request",
                                                                             "kb:read"], rng.randrange(4))),
                        actors=rng.choice([CONCIERGE, SPECIALIST, ()]), resource=resource,
                        data_subject=rng.choice(CUSTOMERS), session_id=rng.choice([None, "s1"]), **persona)


def narrower_or_equal(wide, narrow):
    a, b = wide.grant, narrow.grant
    for attr in ("regions", "classifications"):
        x, y = getattr(a, attr), getattr(b, attr)
        assert x is None or (y is not None and y <= x), attr
    if a.max_amount is not None:
        assert b.max_amount is not None and b.max_amount <= a.max_amount


@pytest.mark.parametrize("seed", range(5))
def test_adding_any_layer_never_grants_more(seed):
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not secrets
    rows = [random_row(rng) for _ in range(30)]
    for _ in range(400):
        pool = [RandomLayer(rng, i) for i in range(4)] + real_layers(rng)
        base = rng.sample(pool, rng.randrange(len(pool)))
        extra = rng.choice([layer for layer in pool if layer not in base])
        with_extra = list(base)
        with_extra.insert(rng.randrange(len(base) + 1), extra)
        req = random_request(rng)

        before, after = authorize(req, base), authorize(req, with_extra)
        assert not (after.allowed and not before.allowed), (req, [layer.name for layer in with_extra])
        if after.allowed:
            assert {r["id"] for r in after.visible(rows)} <= {r["id"] for r in before.visible(rows)}
            narrower_or_equal(before, after)

        shuffled = rng.sample(with_extra, len(with_extra))
        again = authorize(req, shuffled)
        assert again.allowed == after.allowed
        assert {r["id"] for r in again.visible(rows)} == {r["id"] for r in after.visible(rows)}
