"""The feedback loop: a user rates a turn, and a thumbs-down becomes a draft eval that can't pass yet."""

from __future__ import annotations

import importlib.util
import json
import sys

import httpx
import yaml

from conftest import ROOT, login

CONCIERGE = "http://127.0.0.1:8080"
FEEDBACK_LOG = ROOT / ".local" / "feedback.jsonl"


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "evals" / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


drafts = _load("gap_feedback_to_eval", "feedback_to_eval.py")
eval_runner = _load("gap_eval_runner", "run.py")


def _chat(token: str, message: str) -> dict:
    resp = httpx.post(f"{CONCIERGE}/chat", json={"message": message},
                      headers={"Authorization": f"Bearer {token}"}, timeout=120)
    resp.raise_for_status()
    return resp.json()


def _rate(token: str, turn_id: str, rating: str, **fields) -> httpx.Response:
    return httpx.post(f"{CONCIERGE}/feedback", json={"turn_id": turn_id, "rating": rating, **fields},
                      headers={"Authorization": f"Bearer {token}"}, timeout=10)


def test_only_the_user_who_had_the_conversation_can_rate_it(stack):
    alice = login("alice")
    turn = _chat(alice, "Show me my orders")
    assert turn["turn_id"] and turn["trace_id"]

    assert _rate(login("bob"), turn["turn_id"], "down").status_code == 403
    assert _rate(alice, "0" * 32, "down").status_code == 404
    assert _rate(alice, turn["turn_id"], "sideways").status_code == 422

    resp = _rate(alice, turn["turn_id"], "down", comment="listed the wrong orders", expected="only open orders")
    assert resp.status_code == 200
    record = json.loads(FEEDBACK_LOG.read_text().splitlines()[-1])
    # The record is built from what really happened, not from what the client claims.
    assert record["user"] == "alice" and record["message"] == "Show me my orders"
    assert record["trace_id"] == turn["trace_id"] and record["tools_called"] == ["orders_list_orders"]


def test_a_thumbs_down_becomes_a_draft_the_runner_refuses(tmp_path):
    feedback = tmp_path / "feedback.jsonl"
    rows = [{"turn_id": "a1" * 16, "trace_id": "ff" * 16, "user": "alice", "rating": "down",
             "comment": "refunded the wrong order", "expected": "ask which order", "message": "Refund my last order",
             "reply": "Refund RF-1 issued", "tools_called": ["delegate_refund"]},
            {"turn_id": "b2" * 16, "trace_id": None, "user": "bob", "rating": "up", "comment": "", "expected": "",
             "message": "Show me my orders", "reply": "Found 2 orders", "tools_called": ["orders_list_orders"]}]
    feedback.write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = tmp_path / "candidates.yaml"

    assert drafts.convert(feedback, out, scenarios=tmp_path / "none.yaml") == 1  # thumbs-up is not drafted
    (draft,) = yaml.safe_load(out.read_text())
    assert draft == {"id": f"feedback-{'a1' * 6}", "control": "TODO", "user": "alice",
                     "message": "Refund my last order", "expect": {}}
    assert "refunded the wrong order" in out.read_text()       # the comment is kept for the reviewer
    assert eval_runner.incomplete(draft)                       # and the runner fails it until it is finished
    assert drafts.convert(feedback, out, scenarios=tmp_path / "none.yaml") == 0  # already drafted


def test_every_committed_scenario_is_complete():
    scenarios = yaml.safe_load((ROOT / "evals" / "scenarios.yaml").read_text())
    assert [s["id"] for s in scenarios if eval_runner.incomplete(s)] == []


def test_trace_viewer_renders_a_turn(stack):
    turn = _chat(login("alice"), "Show me my orders")
    spans = eval_runner.trace_spans(turn["trace_id"])  # waits for the root span to be written
    viewer = _load("gap_show_trace", "../scripts/show_trace.py")
    text = viewer.render(viewer.pick(spans, turn["trace_id"][:8]))
    assert "POST /chat" in text and "invoke_agent" in text and "tools/call list_orders" in text
