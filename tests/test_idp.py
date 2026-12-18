"""The token rules the whole platform rests on, tested against the IdP in-process."""

import base64

import jwt
import pytest
from fastapi.testclient import TestClient

from gap.identity.idp import TOKEN_EXCHANGE, create_app

CLIENTS = {"support-concierge": "s1", "refunds-specialist": "s2", "agent-gateway": "s3"}


@pytest.fixture(scope="module")
def idp():
    return TestClient(create_app(clients=CLIENTS, issuer="http://idp.test"))


def claims(token):
    return jwt.decode(token, options={"verify_signature": False})


def login(idp, user="alice"):
    resp = idp.post("/token", data={"grant_type": "password", "client_id": "support-console",
                                    "username": user, "password": f"{user}-demo"})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def exchange(idp, token, audience, client, secret=None, **extra):
    auth = base64.b64encode(f"{client}:{secret or CLIENTS[client]}".encode()).decode()
    return idp.post("/token", headers={"Authorization": f"Basic {auth}"},
                    data={"grant_type": TOKEN_EXCHANGE, "subject_token": token, "audience": audience, **extra})


def test_login_issues_a_token_for_the_concierge_only(idp):
    c = claims(login(idp))
    assert (c["sub"], c["aud"], c["region"]) == ("alice", "support-concierge", "EU")
    assert "act" not in c


def test_wrong_password(idp):
    resp = idp.post("/token", data={"grant_type": "password", "client_id": "support-console",
                                    "username": "alice", "password": "nope"})
    assert resp.json()["error"] == "invalid_grant"


def test_each_hop_is_recorded_in_act(idp):
    user = login(idp)
    gw = exchange(idp, user, "agent-gateway", "support-concierge").json()["access_token"]
    tool = exchange(idp, gw, "orders-mcp", "agent-gateway").json()["access_token"]
    c = claims(tool)
    assert c["sub"] == "alice" and c["aud"] == "orders-mcp"
    assert c["act"] == {"sub": "agent-gateway", "act": {"sub": "support-concierge"}}
    assert c["exp"] <= claims(user)["exp"]


def test_a_client_cannot_skip_the_gateway(idp):
    resp = exchange(idp, login(idp), "orders-mcp", "support-concierge")
    assert resp.status_code == 400 and resp.json()["error"] == "invalid_target"


def test_only_the_audience_may_exchange_a_token(idp):
    # The gateway holds a token minted for the concierge: it is not the audience, so it cannot use it.
    resp = exchange(idp, login(idp), "orders-mcp", "agent-gateway")
    assert resp.json()["error"] == "invalid_grant"


def test_bad_client_secret(idp):
    resp = exchange(idp, login(idp), "agent-gateway", "support-concierge", secret="wrong")
    assert resp.status_code == 401 and resp.headers["www-authenticate"] == "Basic"


def test_scope_can_narrow_but_not_widen(idp):
    user = login(idp, "carol")  # orders:read only
    narrowed = exchange(idp, login(idp), "agent-gateway", "support-concierge", scope="orders:read")
    assert claims(narrowed.json()["access_token"])["scope"] == "orders:read"
    widened = exchange(idp, user, "agent-gateway", "support-concierge", scope="orders:read refunds:request")
    assert widened.json()["error"] == "invalid_scope"


def test_forged_token_is_rejected(idp):
    forged = jwt.encode({"sub": "alice", "aud": "support-concierge", "iss": "http://idp.test", "iat": 0,
                         "exp": 9999999999}, "an-attacker-chosen-key-of-32-bytes!", algorithm="HS256")
    assert exchange(idp, forged, "agent-gateway", "support-concierge").json()["error"] == "invalid_grant"
