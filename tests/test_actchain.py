"""Delegated identity: the act chain the IdP builds, the rules it enforces, and what verifiers can read."""

import base64
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from gap.identity.actchain import ALLOWED_ACTORS, EXCHANGE, ActChain, ChainError, DelegationPolicy
from gap.identity.idp import TOKEN_EXCHANGE, create_app
from gap.identity.tokens import InvalidToken, check_delegation, identity_from_claims

ISSUER = "http://idp.test"
CLIENTS = {"support-concierge": "s1", "refunds-specialist": "s2", "agent-gateway": "s3", "analytics-agent": "s4"}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_idp(policy: DelegationPolicy | None = None):
    records: list[dict] = []
    app = create_app(clients=CLIENTS, issuer=ISSUER, delegation=policy, private_key=KEY, audit_sink=records.append)
    return TestClient(app), records


@pytest.fixture()
def idp():
    return make_idp()


def claims(token):
    return jwt.decode(token, options={"verify_signature": False})


def login(client, user="alice", **extra):
    resp = client.post("/token", data={"grant_type": "password", "client_id": "support-console",
                                       "username": user, "password": f"{user}-demo", **extra})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def exchange(client, token, audience, actor, **extra):
    auth = base64.b64encode(f"{actor}:{CLIENTS[actor]}".encode()).decode()
    return client.post("/token", headers={"Authorization": f"Basic {auth}"},
                       data={"grant_type": TOKEN_EXCHANGE, "subject_token": token, "audience": audience, **extra})


def ok(resp):
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def refund_path(client, user="alice"):
    """concierge -> gateway -> refunds specialist -> gateway -> refunds tool."""
    gw = ok(exchange(client, login(client, user), "agent-gateway", "support-concierge"))
    specialist = ok(exchange(client, gw, "refunds-specialist", "agent-gateway"))
    gw2 = ok(exchange(client, specialist, "agent-gateway", "refunds-specialist"))
    return ok(exchange(client, gw2, "refunds-mcp", "agent-gateway"))


def forge(**overrides):
    """A token signed with the IdP's own key, as a compromised or buggy issuer path could produce."""
    now = int(time.time())
    body = {"iss": ISSUER, "sub": "alice", "aud": "agent-gateway", "iat": now, "exp": now + 300,
            "scope": "orders:read refunds:request", "roles": ["support_agent"], "region": "EU",
            "client_id": "support-concierge", "act": {"sub": "support-concierge"}}
    body.update(overrides)
    return jwt.encode({k: v for k, v in body.items() if v is not None}, KEY, algorithm="RS256")


# ------------------------------------------------------------------ the chain itself
def test_the_refund_token_carries_the_whole_nested_chain(idp):
    client, _ = idp
    c = claims(refund_path(client))
    assert c["act"] == {"sub": "agent-gateway", "act": {"sub": "refunds-specialist",
                        "act": {"sub": "agent-gateway", "act": {"sub": "support-concierge"}}}}
    who = identity_from_claims(c)
    assert who.chain.path == ("alice", "support-concierge", "agent-gateway", "refunds-specialist", "agent-gateway")
    assert who.chain.current == "agent-gateway" and who.actors[0] == "agent-gateway"  # nearest first, as before


def test_a_verifier_with_the_rules_accepts_the_real_chain(idp):
    client, _ = idp
    who = check_delegation(claims(refund_path(client)), "refunds-mcp", DelegationPolicy())
    assert who.user == "alice" and len(who.chain) == 4


def test_the_sign_in_channel_survives_every_hop(idp):
    client, _ = idp
    assert claims(refund_path(client))["channel"] == "support-console"


def test_audit_records_actor_ids_and_nothing_else(idp):
    client, records = idp
    refund_path(client)
    assert [r["audience"] for r in records] == ["agent-gateway", "refunds-specialist", "agent-gateway", "refunds-mcp"]
    last = records[-1]
    assert last == {"event": "idp.token_exchange", "user": "alice", "client": "agent-gateway",
                    "audience": "refunds-mcp", "allowed": True,
                    "chain": ["support-concierge", "agent-gateway", "refunds-specialist", "agent-gateway"]}
    assert "eyJ" not in json.dumps(records)  # no token ever reaches the audit log


def test_act_chain_round_trips_and_rejects_malformed_claims():
    chain = ActChain("alice", ("support-concierge", "agent-gateway"))
    assert ActChain.from_claims({"sub": "alice", "act": chain.to_claim()}) == chain
    assert ActChain("bob").to_claim() is None
    for bad in ({"act": "support-concierge"}, {"act": {"name": "x"}}, {"act": {"sub": ""}}):
        with pytest.raises(ChainError):
            ActChain.from_claims({"sub": "alice", **bad})
    deep: dict = {"sub": "a"}
    for _ in range(100):
        deep = {"sub": "a", "act": deep}
    with pytest.raises(ChainError, match="too long"):
        ActChain.from_claims({"sub": "alice", "act": deep})


# ---------------------------------------------------------------------- attacks
def test_forged_chain_with_a_tampered_payload_fails_the_signature(idp):
    client, _ = idp
    real = ok(exchange(client, login(client), "agent-gateway", "support-concierge"))
    header, payload, signature = real.split(".")
    body = claims(real) | {"act": {"sub": "refunds-specialist", "act": {"sub": "support-concierge"}}}
    tampered_payload = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    resp = exchange(client, f"{header}.{tampered_payload}.{signature}", "refunds-mcp", "agent-gateway")
    assert resp.json()["error"] == "invalid_grant" and "Signature" in resp.json()["error_description"]


@pytest.mark.parametrize("token, reason", [
    # The specialist claims a request came to it straight from the user, skipping concierge and gateway.
    (dict(act={"sub": "refunds-specialist"}, client_id="refunds-specialist"), "no user signs in to"),
    # A tool server's id inside a chain: tools never pass requests on.
    (dict(act={"sub": "orders-mcp", "act": {"sub": "support-concierge"}}, client_id="orders-mcp"),
     "may not act for audience"),
    # The concierge handed straight to the specialist: not an edge the exchange rules allow.
    (dict(act={"sub": "refunds-specialist", "act": {"sub": "support-concierge"}}, client_id="refunds-specialist"),
     "cannot hand a request"),
    # The chain says the concierge holds it, but client_id says someone else.
    (dict(client_id="refunds-specialist"), "client_id does not match"),
    # A user token that claims to come from a client users don't sign in through.
    (dict(act=None, aud="support-concierge", client_id="some-other-app"), "sign-in token"),
])
def test_forged_chain_signed_by_the_idp_is_still_refused(idp, token, reason):
    client, records = idp
    actor = "support-concierge" if token.get("aud") == "support-concierge" else "agent-gateway"
    target = "agent-gateway" if actor == "support-concierge" else "orders-mcp"
    resp = exchange(client, forge(**token), target, actor)
    assert resp.status_code == 400 and resp.json()["error"] == "invalid_grant"
    assert reason in resp.json()["error_description"]
    assert records[-1]["allowed"] is False and records[-1]["error"] == "invalid_grant"


def test_a_verifier_with_the_rules_refuses_a_forged_chain():
    forged = claims(forge(act={"sub": "refunds-specialist"}, client_id="refunds-specialist"))
    identity_from_claims(forged)  # without rules, a verifier only reads the chain
    with pytest.raises(InvalidToken, match="delegation chain refused"):
        check_delegation(forged, "agent-gateway", DelegationPolicy())


def test_a_caller_cannot_supply_its_own_actor_token(idp):
    client, _ = idp
    resp = exchange(client, login(client), "agent-gateway", "support-concierge",
                    actor_token=forge(sub="refunds-specialist"),
                    actor_token_type="urn:ietf:params:oauth:token-type:access_token")
    assert resp.json()["error"] == "invalid_request" and "actor_token" in resp.json()["error_description"]


def test_an_actor_not_allowed_for_the_audience_is_refused():
    # A new analytics agent may call the gateway, but nobody listed it for the refunds tool.
    policy = DelegationPolicy(exchange={**EXCHANGE, "analytics-agent": frozenset({"agent-gateway"})},
                              allowed_actors={**ALLOWED_ACTORS,
                                              "agent-gateway": ALLOWED_ACTORS["agent-gateway"] | {"analytics-agent"},
                                              "orders-mcp": ALLOWED_ACTORS["orders-mcp"] | {"analytics-agent"}},
                              sign_in_audiences=frozenset({"support-concierge", "analytics-agent"}))
    client, records = make_idp(policy)
    analytics_token = forge(aud="analytics-agent", client_id="support-console", act=None)
    # Stand-in for a user signing in to the analytics agent: its token goes to the gateway.
    gw = ok(exchange(client, analytics_token, "agent-gateway", "analytics-agent"))
    assert ok(exchange(client, gw, "orders-mcp", "agent-gateway"))  # listed for orders: fine
    resp = exchange(client, gw, "refunds-mcp", "agent-gateway")
    assert resp.json()["error"] == "invalid_grant"
    assert resp.json()["error_description"] == "actor 'analytics-agent' may not act for audience 'refunds-mcp'"
    assert records[-1]["chain"] == ["analytics-agent"] and records[-1]["allowed"] is False


def test_the_specialist_cannot_loop_back_to_itself(idp):
    client, _ = idp
    gw = ok(exchange(client, login(client), "agent-gateway", "support-concierge"))
    specialist = ok(exchange(client, gw, "refunds-specialist", "agent-gateway"))
    gw2 = ok(exchange(client, specialist, "agent-gateway", "refunds-specialist"))
    resp = exchange(client, gw2, "refunds-specialist", "agent-gateway")
    assert "may not act for audience 'refunds-specialist'" in resp.json()["error_description"]


def test_a_chain_longer_than_the_limit_is_refused():
    client, records = make_idp(DelegationPolicy(max_actors=3))
    gw = ok(exchange(client, login(client), "agent-gateway", "support-concierge"))
    specialist = ok(exchange(client, gw, "refunds-specialist", "agent-gateway"))
    gw2 = ok(exchange(client, specialist, "agent-gateway", "refunds-specialist"))  # third actor: still fine
    resp = exchange(client, gw2, "refunds-mcp", "agent-gateway")  # would be the fourth
    assert resp.json() == {"error": "invalid_grant", "error_description": "delegation chain too long"}
    assert records[-1]["reason"] == "delegation chain too long"


def test_a_forged_overlong_chain_is_refused_by_the_default_limit(idp):
    client, _ = idp
    act: dict = {"sub": "support-concierge"}
    for actor in ["agent-gateway", "refunds-specialist", "agent-gateway", "refunds-specialist", "agent-gateway"]:
        act = {"sub": actor, "act": act}
    resp = exchange(client, forge(act=act, client_id="agent-gateway", aud="refunds-specialist"),
                    "agent-gateway", "refunds-specialist")
    assert resp.json()["error_description"] == "delegation chain too long"


# ------------------------------------------------------------- sign-in audiences
def test_the_console_can_sign_in_to_the_privacy_endpoints_only_by_name(idp):
    client, _ = idp
    assert claims(login(client, resource="privacy-api"))["aud"] == "privacy-api"
    resp = client.post("/token", data={"grant_type": "password", "client_id": "support-console", "username": "alice",
                                       "password": "alice-demo", "resource": "refunds-mcp"})
    assert resp.json()["error"] == "invalid_target"


# ------------------------------------------------------------ the live A2A path
@pytest.mark.integration
def test_a_live_delegated_refund_carries_the_chain_through_every_hop(full_stack):
    """Through the real stack: concierge -> gateway -> A2A 1.0 -> specialist -> gateway -> refunds tool."""
    import httpx

    from conftest import login
    from gap import devstack

    log = devstack.LOCAL / "audit.jsonl"
    before = len(log.read_text().splitlines()) if log.exists() else 0
    resp = httpx.post("http://127.0.0.1:8080/chat", json={"message": "Refund $5 on ORD-1001, it arrived damaged"},
                      headers={"Authorization": f"Bearer {login('alice')}"}, timeout=120)
    assert resp.status_code == 200 and "Refund RF-" in resp.json()["reply"]
    new = [json.loads(line) for line in log.read_text().splitlines()[before:] if line.strip()]
    exchanges = {r["audience"]: r["chain"] for r in new if r["event"] == "idp.token_exchange" and r["allowed"]}
    assert exchanges["agent-gateway"][:1] == ["support-concierge"]
    assert exchanges["refunds-specialist"] == ["support-concierge", "agent-gateway"]  # the A2A hop
    assert exchanges["refunds-mcp"] == ["support-concierge", "agent-gateway", "refunds-specialist", "agent-gateway"]
    refund = next(r for r in new if r["event"] == "refunds.request")
    assert refund["allowed"] and refund["via"] == ["agent-gateway", "refunds-specialist", "agent-gateway",
                                                   "support-concierge"]
