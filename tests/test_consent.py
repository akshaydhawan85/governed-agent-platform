"""Consent by purpose, data-subject requests across the local stores, retention, and the endpoints."""

import dataclasses
import json
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import login
from gap.identity.tokens import Identity, InvalidToken
from gap.policy.engine import PolicyEngine
from gap.policy.layers import Authorizer, AuthzRequest
from gap.policy.service import create_app
from gap.privacy import audit, jsonl
from gap.privacy.consent import ConsentClient, ConsentRegistry, UnknownPurpose
from gap.privacy.dsr import RETENTION, DataSubjectRequests, purge
from gap.privacy.memory import ConversationMemory


class Recorder:
    def __init__(self):
        self.events: list[dict] = []

    def __call__(self, event, **fields):
        self.events.append(audit.content_free({"event": event, **fields}))


@pytest.fixture()
def registry(tmp_path):
    rec = Recorder()
    reg = ConsentRegistry(tmp_path / "consent.json", audit_write=rec)
    reg.recorder = rec
    return reg


# ---------------------------------------------------------------- the registry
def test_contract_purposes_are_on_and_consent_purposes_off_until_chosen(registry):
    assert registry.check("C-1", "order-history") and registry.check("C-1", "refund-processing")
    assert not registry.check("C-1", "conversation-memory") and not registry.check("C-1", "third-party-sharing")
    assert not registry.check("C-1", "marketing")  # unknown purposes are never allowed
    state = registry.state("C-1")
    assert state["order-history"] == {"granted": True, "chosen": False, "ts": None, "basis": "contract"}


def test_grant_revoke_and_audit_without_content(registry):
    registry.grant("C-1", "conversation-memory")
    assert registry.check("C-1", "conversation-memory")
    registry.revoke("C-1", "order-history", actor="privacy-officer-1")
    assert not registry.check("C-1", "order-history")
    assert registry.check("C-2", "order-history")  # one person's choice is theirs alone
    assert [(e["event"], e["user"], e["data_subject"], e["purpose"]) for e in registry.recorder.events] == [
        ("consent.grant", "C-1", "C-1", "conversation-memory"),
        ("consent.revoke", "privacy-officer-1", "C-1", "order-history")]
    with pytest.raises(UnknownPurpose):
        registry.grant("C-1", "marketing")


def test_a_revoke_reaches_another_process_on_its_next_call(tmp_path):
    writer = ConsentRegistry(tmp_path / "c.json", audit_write=Recorder())
    reader = ConsentRegistry(tmp_path / "c.json", audit_write=Recorder())  # e.g. a tool server
    writer.grant("C-1", "third-party-sharing")
    assert reader.check("C-1", "third-party-sharing")
    writer.revoke("C-1", "third-party-sharing")
    assert not reader.check("C-1", "third-party-sharing")


def test_an_unreadable_file_falls_back_to_defaults_never_to_yes(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{not json")
    reg = ConsentRegistry(path, audit_write=Recorder())
    assert not reg.check("C-1", "conversation-memory") and reg.check("C-1", "order-history")


def test_the_remote_client_caches_only_yes_for_its_ttl():
    granted = {"value": True}
    calls = []

    def handler(request):
        calls.append(request.url.params["purpose"])
        return httpx.Response(200, json={"granted": granted["value"]})

    now = [0.0]
    client = ConsentClient("http://policy", ttl=2.0, clock=lambda: now[0], transport=httpx.MockTransport(handler))
    assert client.check("C-1", "order-history") and client.check("C-1", "order-history")
    assert len(calls) == 1  # the second answer came from the cache
    granted["value"] = False  # revoked at the policy service
    now[0] = 1.9
    assert client.check("C-1", "order-history")  # still inside the documented TTL
    now[0] = 2.1
    assert not client.check("C-1", "order-history")
    assert not client.check("C-1", "order-history") and len(calls) == 3  # "no" is never cached


def test_the_remote_client_fails_closed():
    client = ConsentClient("http://policy", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert not client.check("C-1", "order-history")


def test_consent_revoked_mid_session_stops_the_next_tool_call(registry):
    authz = Authorizer(PolicyEngine(), registry)
    call = AuthzRequest(tool="orders.get_order", user="alice", roles=("support_agent",), region="EU",
                        scopes=frozenset({"orders:read"}), channel="support-console",
                        actors=("support-concierge", "agent-gateway"), session_id="s-1", data_subject="C-1",
                        resource={"id": "ORD-1", "region": "EU", "customer_id": "C-1"})
    assert authz.authorize(call).allowed
    registry.revoke("C-1", "order-history")
    d = authz.authorize(call)
    assert (d.allowed, d.denied_by) == (False, "L2 subject and consent")


# --------------------------------------------------------- conversation memory
def test_memory_keeps_nothing_without_consent_and_forgets_on_revoke(tmp_path, registry):
    memory = ConversationMemory(registry, tmp_path / "memory.jsonl")
    assert memory.remember("alice", "t1", "hello", "hi") is False
    assert not (tmp_path / "memory.jsonl").exists()
    registry.grant("alice", "conversation-memory")
    assert memory.remember("alice", "t2", "my order?", "ORD-1001 is delivered")
    assert [r["turn_id"] for r in memory.recall("alice")] == ["t2"]
    assert (tmp_path / "memory.jsonl").stat().st_mode & 0o777 == 0o600
    registry.revoke("alice", "conversation-memory")
    assert memory.recall("alice") == []  # checked on every read


# -------------------------------------------------------- data-subject requests
@pytest.fixture()
def stores(tmp_path):
    now = time.time()
    files = {"feedback": tmp_path / "feedback.jsonl", "memory": tmp_path / "memory.jsonl",
             "audit": tmp_path / "audit.jsonl", "traces": tmp_path / "traces.jsonl"}
    rows = {
        "feedback": [{"ts": now, "user": "alice", "message": "SECRET-ALICE", "rating": "down"},
                     {"ts": now, "user": "bob", "message": "bob text", "rating": "up"}],
        "memory": [{"ts": now, "user": "alice", "message": "SECRET-ALICE-2"}],
        "audit": [{"ts": now, "event": "docs.search", "user": "alice", "returned": ["KB-101"]},
                  {"ts": now, "event": "orders.get", "user": "bob", "order_id": "ORD-2001"},
                  {"ts": now, "event": "refunds.request", "user": "alice", "allowed": True, "amount": 50.0},
                  {"ts": now, "event": "idp.token_exchange", "user": "alice", "chain": ["support-concierge"]}],
        "traces": [{"start_ns": int(now * 1e9), "name": "POST /chat", "attributes": {"user.id": "alice"}},
                   {"start_ns": int(now * 1e9), "name": "POST /chat", "attributes": {"user.id": "bob"}}],
    }
    for name, records in rows.items():
        files[name].write_text("".join(json.dumps(r) + "\n" for r in records))
    paths = {"feedback": files["feedback"], "conversation-memory": files["memory"], "access-log": files["audit"],
             "decision-audit": files["audit"], "traces": files["traces"]}
    return tuple(dataclasses.replace(s, path=lambda p=paths[s.name]: p) for s in RETENTION), files


def test_export_returns_everything_about_the_person_and_audits_counts(stores, registry):
    store_set, _ = stores
    registry.grant("alice", "conversation-memory")
    rec = Recorder()
    out = DataSubjectRequests(registry, store_set, rec).export("alice", requested_by="alice")
    assert out["counts"] == {"feedback": 1, "conversation-memory": 1, "access-log": 1, "decision-audit": 2,
                             "traces": 1}
    assert out["consent"]["conversation-memory"]["granted"] is True
    assert out["stores"]["feedback"][0]["message"] == "SECRET-ALICE"  # the person gets their own content
    assert rec.events[-1]["event"] == "dsr.export" and "SECRET" not in json.dumps(rec.events)


def test_erase_deletes_content_pseudonymises_logs_and_keeps_decisions(stores, registry):
    store_set, files = stores
    registry.grant("alice", "conversation-memory")
    rec = Recorder()
    out = DataSubjectRequests(registry, store_set, rec).erase("alice", requested_by="alice")
    assert out["counts"]["feedback"] == {"deleted": 1} and out["counts"]["conversation-memory"] == {"deleted": 1}
    assert out["counts"]["access-log"] == {"pseudonymised": 1} and out["counts"]["traces"] == {"pseudonymised": 1}
    assert out["counts"]["decision-audit"] == {"retained": 2} and out["counts"]["consent"] == {"deleted": 1}

    text = {name: path.read_text() for name, path in files.items()}
    assert "SECRET-ALICE" not in text["feedback"] + text["memory"] and "bob text" in text["feedback"]
    audit_rows = list(jsonl.records(files["audit"]))
    search = next(r for r in audit_rows if r["event"] == "docs.search")
    assert search["user"].startswith("erased-") and search["returned"] == ["KB-101"]
    assert next(r for r in audit_rows if r["event"] == "refunds.request")["user"] == "alice"  # a decision stays
    assert next(r for r in audit_rows if r["event"] == "orders.get")["user"] == "bob"
    spans = list(jsonl.records(files["traces"]))
    assert spans[0]["attributes"]["user.id"].startswith("erased-") and spans[1]["attributes"]["user.id"] == "bob"
    assert registry.state("alice")["conversation-memory"]["chosen"] is False
    assert rec.events[-1]["event"] == "dsr.erase" and rec.events[-1]["data_subject"] == "alice"


def test_pseudonyms_cannot_be_linked_across_requests(stores, registry):
    store_set, files = stores
    dsr = DataSubjectRequests(registry, store_set, Recorder())
    dsr.erase("alice", requested_by="alice")
    first = next(r for r in jsonl.records(files["audit"]) if r["event"] == "docs.search")["user"]
    files["audit"].write_text(json.dumps({"ts": time.time(), "event": "docs.search", "user": "alice"}) + "\n")
    dsr.erase("alice", requested_by="alice")
    second = next(r for r in jsonl.records(files["audit"]))["user"]
    assert first != second and "alice" not in first


def test_retention_purges_old_records_per_store(stores):
    store_set, files = stores
    old = time.time() - 31 * 86_400
    with files["feedback"].open("a") as fh:
        fh.write(json.dumps({"ts": old, "user": "carol", "message": "old"}) + "\n")
    with files["audit"].open("a") as fh:
        fh.write(json.dumps({"ts": old, "event": "docs.search", "user": "carol"}) + "\n")  # 90 days: stays
    removed = purge(store_set)
    assert removed["feedback"] == 1 and removed["access-log"] == 0
    assert "old" not in files["feedback"].read_text()
    assert purge(store_set, now=time.time() + 401 * 86_400)["decision-audit"] == 2


def test_a_rewrite_never_loses_an_append_made_while_it_runs(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text(json.dumps({"user": "alice"}) + "\n")
    started = threading.Event()

    def slow(record):
        started.set()
        time.sleep(0.3)
        return None

    eraser = threading.Thread(target=jsonl.rewrite, args=(path, slow))
    eraser.start()
    started.wait()
    audit.append_line(path, json.dumps({"user": "bob"}))  # waits for the lock, then appends
    eraser.join()
    assert [r["user"] for r in jsonl.records(path)] == ["bob"]


def test_the_audit_writer_refuses_content():
    with pytest.raises(audit.NotContentFree):
        audit.content_free({"event": "x", "message": "hello"})
    with pytest.raises(audit.NotContentFree):
        audit.content_free({"event": "x", "reason": "a" * 500})
    assert audit.content_free({"event": "x", "counts": {"feedback": {"deleted": 1}}})


# ----------------------------------------------------------------- endpoints
class FakeVerifier:
    PEOPLE = {"alice-token": ("alice", ("support_agent",)), "dpo-token": ("dpo", ("privacy_officer",))}

    def verify(self, token):
        if token not in self.PEOPLE:
            raise InvalidToken("bad")
        user, roles = self.PEOPLE[token]
        return Identity(user=user, roles=roles, region="EU", scopes=frozenset(), actors=(), claims={})


@pytest.fixture()
def service(tmp_path, stores, registry):
    store_set, _ = stores
    memory = ConversationMemory(registry, tmp_path / "memory.jsonl")
    app = create_app(consent=registry, privacy_verifier=FakeVerifier(), memory=memory,
                     dsr=DataSubjectRequests(registry, store_set, Recorder()))
    return TestClient(app)


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_privacy_endpoints_need_a_token_and_act_only_on_your_own_data(service):
    assert service.get("/v1/privacy/consent").status_code == 401
    assert service.get("/v1/privacy/consent", headers=auth("forged")).status_code == 401
    assert service.get("/v1/privacy/consent", params={"subject": "bob"}, headers=auth("alice-token")).status_code == 403
    assert service.post("/v1/privacy/export", json={"subject": "bob"}, headers=auth("alice-token")).status_code == 403
    officer = service.get("/v1/privacy/consent", params={"subject": "bob"}, headers=auth("dpo-token"))
    assert officer.status_code == 200 and officer.json()["subject"] == "bob"


def test_consent_round_trip_over_http_and_the_internal_check(service):
    r = service.put("/v1/privacy/consent/conversation-memory", headers=auth("alice-token"))
    assert r.status_code == 200 and r.json()["granted"] is True
    check = service.get("/v1/consent/check", params={"subject": "alice", "purpose": "conversation-memory"})
    assert check.json()["granted"] is True
    service.delete("/v1/privacy/consent/conversation-memory", headers=auth("alice-token"))
    check = service.get("/v1/consent/check", params={"subject": "alice", "purpose": "conversation-memory"})
    assert check.json()["granted"] is False
    assert service.put("/v1/privacy/consent/marketing", headers=auth("alice-token")).status_code == 404


def test_revoking_memory_consent_over_http_deletes_what_was_kept(service, tmp_path):
    service.put("/v1/privacy/consent/conversation-memory", headers=auth("alice-token"))
    memory = service.app.state.memory
    memory.remember("alice", "t9", "remember this", "ok")
    service.delete("/v1/privacy/consent/conversation-memory", headers=auth("alice-token"))
    assert "remember this" not in (tmp_path / "memory.jsonl").read_text()


def test_erase_needs_confirmation_and_then_reports_counts(service):
    assert service.post("/v1/privacy/erase", json={}, headers=auth("alice-token")).status_code == 400
    out = service.post("/v1/privacy/erase", json={"confirm": True}, headers=auth("alice-token")).json()
    assert out["subject"] == "alice" and out["counts"]["feedback"] == {"deleted": 1}


def test_authorize_endpoint_runs_the_five_layers(service):
    body = {"tool": "orders_list_orders", "actors": ["support-concierge", "agent-gateway"],
            "subject": {"sub": "alice", "roles": ["support_agent"], "region": "EU", "scopes": ["orders:read"],
                        "channel": "support-console"},
            "rows": [{"id": "A", "region": "EU", "customer_id": "C-1"}, {"id": "B", "region": "US"}]}
    out = service.post("/v1/authorize", json=body).json()
    assert out["allowed"] and [r["id"] for r in out["rows"]] == ["A"]
    assert out["layers"] == ["L1 channel", "L2 subject and consent", "L3 agent session scope", "L4 tool policy",
                             "L5 data"]
    refused = service.post("/v1/authorize", json={**body, "tool": "refunds_request_refund"}).json()
    assert refused["denied_by"] == "L2 subject and consent" and refused["obligations"] == {}


# ------------------------------------------------------------------ live stack
def test_the_running_policy_service_takes_consent_from_a_privacy_token(stack):
    token = login_privacy("alice")
    headers = auth(token)
    r = httpx.put("http://127.0.0.1:9100/v1/privacy/consent/third-party-sharing", headers=headers)
    assert r.status_code == 200, r.text
    check = httpx.get("http://127.0.0.1:9100/v1/consent/check",
                      params={"subject": "alice", "purpose": "third-party-sharing"}).json()
    assert check["granted"] is True
    httpx.delete("http://127.0.0.1:9100/v1/privacy/consent/third-party-sharing", headers=headers)
    # A token for the concierge is not a token for the privacy endpoints.
    assert httpx.get("http://127.0.0.1:9100/v1/privacy/consent", headers=auth(login("alice"))).status_code == 401


def login_privacy(user: str) -> str:
    from gap.settings import settings

    resp = httpx.post(settings.token_url, data={"grant_type": "password", "client_id": "support-console",
                                                 "username": user, "password": f"{user}-demo",
                                                 "resource": "privacy-api"})
    resp.raise_for_status()
    return resp.json()["access_token"]
