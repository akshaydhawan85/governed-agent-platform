import socket

import pytest

from gap.identity.tokens import Identity
from gap.policy import client
from gap.policy.engine import PolicyEngine

ALICE = {"user": "alice", "roles": ["support_agent"], "region": "EU"}
BOB = {"user": "bob", "roles": ["supervisor"], "region": "US"}
CAROL = {"user": "carol", "roles": ["auditor"], "region": "ALL"}
NOBODY = {"user": "mallory", "roles": ["contractor"], "region": "EU"}


@pytest.fixture(scope="module")
def engine():
    return PolicyEngine()


def refund(region="EU", status="delivered", amount=50, total=240):
    return {"region": region, "status": status, "amount": amount, "order_total": total}


def test_unknown_role_is_denied(engine):
    assert not engine.decide(NOBODY, "orders.read").allowed


def test_unknown_action_is_denied(engine):
    assert not engine.decide(ALICE, "orders.delete").allowed


def test_read_is_limited_to_own_region(engine):
    d = engine.decide(ALICE, "orders.read")
    assert d.allowed and d.obligations["regions"] == ["EU"]
    assert not engine.decide(ALICE, "orders.read", {"region": "US"}).allowed


def test_auditor_reads_every_region_but_cannot_refund(engine):
    assert engine.decide(CAROL, "orders.read").obligations["regions"] == ["*"]
    assert not engine.decide(CAROL, "refunds.request", refund()).allowed


@pytest.mark.parametrize("subject, resource, allowed, reason", [
    (ALICE, refund(amount=50), True, "allowed"),
    (ALICE, refund(amount=100), True, "allowed"),
    (ALICE, refund(amount=100.01), False, "escalate"),
    (ALICE, refund(region="US"), False, "region US"),
    (ALICE, refund(status="shipped"), False, "not refundable"),
    (ALICE, refund(amount=0), False, "positive"),
    (ALICE, refund(amount=90, total=89.90), False, "exceeds the order total"),
    (BOB, refund(region="US", amount=500, total=860), True, "allowed"),
    (BOB, refund(region="US", amount=1200, total=1290), False, "escalate"),
])
def test_refund_rules(engine, subject, resource, allowed, reason):
    d = engine.decide(subject, "refunds.request", resource)
    assert d.allowed is allowed
    assert reason in d.reason


async def test_client_denies_when_the_policy_service_is_down():
    with socket.socket() as s:  # a port with nothing listening on it
        s.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{s.getsockname()[1]}"
    alice = Identity(user="alice", roles=("support_agent",), region="EU", scopes=frozenset(), actors=(), claims={})
    decision = await client.decide(alice, "orders.read", {"region": "EU"}, url=url)
    assert not decision.allowed
    assert decision.reason.startswith("policy service unavailable")
