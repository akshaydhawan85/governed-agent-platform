"""Delegation from the concierge to specialists: discovery per user, the guard, and the final answer.

No services and no fixed ports: cards and tasks come from fakes, and the scripted model runs the loop.
"""

from __future__ import annotations

import json

import httpx
import pytest
from strands import Agent, tool

from gap.agents import a2a_client
from gap.agents.a2a_client import CardResult, TaskOutcome
from gap.agents.delegation import (
    CardCache,
    DelegationLimits,
    DelegationRecord,
    DelegationScope,
    Specialist,
    build_delegation_tools,
    discover,
    final_answer,
    incoming_delegation,
)
from gap.agents.grounding import Fact, StructuredAnswer
from gap.agents.mock_model import ScriptedModel
from gap.agents.runtime import tool_trace

REFUNDS = Specialist("refunds-specialist", "http://gw/a2a/refunds", tool_name="delegate_refund")
BILLING = Specialist("billing-specialist", "http://gw/a2a/billing")
CARD = {"name": "refunds-specialist", "description": "Issues refunds.", "capabilities": {"streaming": True},
        "supportedInterfaces": [{"url": "http://gw/a2a/refunds/", "protocolBinding": "JSONRPC",
                                 "protocolVersion": "1.0"}],
        "skills": [{"id": "refund", "name": "Request a refund", "description": "Refund an order."}]}
LIMITS = DelegationLimits(call_timeout=1.0, delegation_timeout=1.5, request_timeout=3.0)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Cards:
    """A card endpoint that answers per (token, agent url) and counts every fetch."""

    def __init__(self, answers: dict):
        self.answers, self.calls = answers, []

    def __call__(self, url: str, token: str, timeout: float) -> CardResult:
        self.calls.append((url, token))
        return self.answers.get((token, url), CardResult("refused", "card_refused", http_status=403))


def ok(card=CARD) -> CardResult:
    return CardResult("ok", "ok", card=card, http_status=200)


def answer(**kw) -> StructuredAnswer:
    facts = kw.pop("facts", [Fact(label="refund id", value="RF-1", source="refunds_request_refund#1",
                                  verified=True)])
    return StructuredAnswer(answer=kw.pop("text", "Refund RF-1 issued."), facts=facts,
                            confidence=kw.pop("confidence", "high"), **kw)


def completed(ans: StructuredAnswer, task_id="task-1") -> TaskOutcome:
    return TaskOutcome(task_id=task_id, state="TASK_STATE_COMPLETED", text=ans.answer, data=ans.model_dump())


class Tasks:
    """Stands in for the A2A call: records every call and returns the outcomes it was given."""

    def __init__(self, *outcomes: TaskOutcome):
        self.outcomes, self.calls, self.cancels = list(outcomes), [], []

    def run(self, url, token, text, data, metadata, *, deadline, on_task_id=None, should_stop=None):
        self.calls.append({"url": url, "token": token, "text": text, "data": data, "metadata": metadata,
                           "deadline": deadline})
        out = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if out.task_id and on_task_id:
            on_task_id(out.task_id)
        return out

    def cancel(self, url, token, task_id, timeout):
        self.cancels.append(task_id)
        return True


def call(tool_obj, args: dict) -> dict:
    """Invoke a delegation tool the way the agent loop does, and return its JSON body."""
    result = tool_obj._tool_func({"toolUseId": "t1", "name": tool_obj.tool_name, "input": args})
    return result["content"][0]["json"] | {"_status": result["status"]}


# --------------------------------------------------------------- discovery
def test_cards_are_fetched_with_the_users_own_token_and_cached_per_user():
    cards, cache = Cards({("alice-token", REFUNDS.url): ok(), ("bob-token", REFUNDS.url): ok()}), CardCache(60)
    for _ in range(3):
        found = discover([REFUNDS], "alice", "alice-token", cache, timeout=1, fetch=cards)
        assert [s.name for s, _ in found.available] == ["refunds-specialist"]
    assert cards.calls == [(REFUNDS.url, "alice-token")]  # once, then from the cache

    discover([REFUNDS], "bob", "bob-token", cache, timeout=1, fetch=cards)
    assert cards.calls[-1] == (REFUNDS.url, "bob-token")  # alice's card is never reused for bob


def test_cache_expires_after_its_ttl():
    clock = Clock()
    cards, cache = Cards({("t", REFUNDS.url): ok()}), CardCache(ttl=60, clock=clock)
    discover([REFUNDS], "alice", "t", cache, timeout=1, fetch=cards)
    clock.now += 59
    discover([REFUNDS], "alice", "t", cache, timeout=1, fetch=cards)
    assert len(cards.calls) == 1
    clock.now += 2
    discover([REFUNDS], "alice", "t", cache, timeout=1, fetch=cards)
    assert len(cards.calls) == 2


@pytest.mark.parametrize("refusal", [CardResult("refused", "card_refused", http_status=401),
                                     CardResult("refused", "card_refused", http_status=403),
                                     CardResult("error", "agent_unreachable", http_status=503),
                                     CardResult("error", "agent_unreachable")])
def test_refusals_and_errors_are_never_cached(refusal):
    cards, cache = Cards({("t", REFUNDS.url): refusal}), CardCache(60)
    for _ in range(2):
        found = discover([REFUNDS], "carol", "t", cache, timeout=1, fetch=cards)
        assert found.available == [] and found.missing == {"refunds-specialist": refusal.code}
    assert len(cards.calls) == 2  # asked again: a refusal is not remembered

    cards.answers[("t", REFUNDS.url)] = ok()  # permission granted a moment later is seen at once
    assert discover([REFUNDS], "carol", "t", cache, timeout=1, fetch=cards).available


def test_per_user_isolation_one_users_refusal_does_not_touch_anothers_access():
    cards = Cards({("alice-token", REFUNDS.url): ok()})  # carol is refused
    cache = CardCache(60)
    assert discover([REFUNDS], "alice", "alice-token", cache, timeout=1, fetch=cards).available
    assert not discover([REFUNDS], "carol", "carol-token", cache, timeout=1, fetch=cards).available
    assert discover([REFUNDS], "alice", "alice-token", cache, timeout=1, fetch=cards).available


def test_no_permission_no_tool():
    cards = Cards({("t", REFUNDS.url): ok(), ("t", BILLING.url): CardResult("refused", "card_refused", 403)})
    found = discover([REFUNDS, BILLING], "alice", "t", CardCache(60), timeout=1, fetch=cards)
    tools = build_delegation_tools(found, "t", DelegationScope(LIMITS))
    assert [t.tool_name for t in tools] == ["delegate_refund"]
    assert BILLING.tool == "ask_billing_specialist"  # the default name for any other specialist
    spec = tools[0].tool_spec
    assert "Issues refunds." in spec["description"] and spec["inputSchema"]["json"]["required"] == ["request"]
    typed = Specialist("refunds-specialist", REFUNDS.url, fields=(("order_id", "string", "The order."),))
    found = discover([typed], "alice", "t", CardCache(60), timeout=1, fetch=Cards({("t", REFUNDS.url): ok()}))
    schema = build_delegation_tools(found, "t", DelegationScope(LIMITS))[0].tool_spec["inputSchema"]["json"]
    assert schema["properties"]["order_id"] == {"type": "string", "description": "The order."}
    assert schema["required"] == ["request"]


def test_the_model_is_offered_only_the_specialists_this_user_may_see():
    """The scripted model delegates when the tool exists, and cannot when the user's card fetch was refused."""

    @tool
    def orders_get_order(order_id: str) -> dict:
        """Fetch one order."""
        return {"order": {"id": order_id, "status": "delivered", "total": 10.0, "region": "EU"}}

    def turn(card_result):
        tasks = Tasks(completed(answer()))
        found = discover([REFUNDS], "u", "t", CardCache(60), timeout=1, fetch=Cards({("t", REFUNDS.url): card_result}))
        tools = build_delegation_tools(found, "t", DelegationScope(LIMITS), run_task=tasks.run,
                                       cancel_task=tasks.cancel)
        agent = Agent(model=ScriptedModel(), tools=[orders_get_order, *tools], callback_handler=None)
        reply = str(agent("Refund $20 on ORD-1001")).strip()
        return reply, [c["tool"] for c in tool_trace(agent.messages)], tasks

    reply, called, tasks = turn(ok())
    assert called == ["delegate_refund"] and reply == "Refund RF-1 issued."
    assert tasks.calls[0]["text"].startswith("Refund ORD-1001 $20.00")
    assert tasks.calls[0]["data"] == {"order_id": "ORD-1001", "amount": 20.0, "reason": "Refund $20 on ORD-1001"}

    reply, called, tasks = turn(CardResult("refused", "card_refused", http_status=403))
    assert called == ["orders_get_order"] and tasks.calls == []  # never offered, never called


def _card_server(status: int, body: dict | None, seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body or {})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_card_reads_a_1_0_card_and_sends_the_callers_token():
    seen: list = []
    result = a2a_client.fetch_card("http://gw/a2a/refunds", "alice-token", 1, client=_card_server(200, CARD, seen))
    assert result.status == "ok" and result.card["name"] == "refunds-specialist"
    assert str(seen[0].url) == "http://gw/a2a/refunds/.well-known/agent-card.json"
    assert seen[0].headers["authorization"] == "Bearer alice-token"


@pytest.mark.parametrize("status, body, expected", [
    (401, None, ("refused", "card_refused")),
    (403, None, ("refused", "card_refused")),
    (500, None, ("error", "agent_unreachable")),
    (200, {"name": "x", "url": "http://old", "preferredTransport": "JSONRPC", "capabilities": {"streaming": True}},
     ("error", "incompatible_card")),  # an A2A 0.3 card
    (200, {**CARD, "capabilities": {"streaming": False}}, ("error", "incompatible_card")),
    (200, {"description": "no name"}, ("error", "invalid_card")),
])
def test_fetch_card_classifies_refusals_and_bad_cards(status, body, expected):
    result = a2a_client.fetch_card("http://gw/a", "t", 1, client=_card_server(status, body, []))
    assert (result.status, result.code) == expected and result.card is None


# ------------------------------------------------------------------ guard
def tool_for(scope, tasks, spec=REFUNDS):
    found = discover([spec], "u", "t", CardCache(60), timeout=1, fetch=Cards({("t", spec.url): ok()}))
    return build_delegation_tools(found, "t", scope, run_task=tasks.run, cancel_task=tasks.cancel)[0]


def test_at_most_six_delegations_per_request():
    tasks, scope = Tasks(completed(answer())), DelegationScope(LIMITS)
    delegate = tool_for(scope, tasks)
    results = [call(delegate, {"request": f"refund ORD-100{i} $1"}) for i in range(8)]
    assert [r["_status"] for r in results] == ["success"] * 6 + ["error"] * 2
    assert results[6]["code"] == "delegation_limit_reached" and len(tasks.calls) == 6


def test_depth_goes_out_in_the_message_metadata_with_the_call_deadline():
    clock = Clock()
    tasks, scope = Tasks(completed(answer())), DelegationScope(LIMITS, clock=clock, request_id="req-12345678")
    call(tool_for(scope, tasks), {"request": "refund ORD-1001 $5", "order_id": "ORD-1001"})
    sent = tasks.calls[0]
    assert sent["metadata"] == {"gap.delegation": {"depth": 1, "requestId": "req-12345678", "deadlineMs": 1000}}
    assert sent["deadline"] == clock.now + LIMITS.call_timeout and sent["data"] == {"order_id": "ORD-1001"}


def test_deadlines_nest_call_inside_delegation_inside_request():
    clock = Clock()
    scope = DelegationScope(LIMITS, clock=clock)
    clock.now += 2.7  # 0.3 s of the request left: the call gets only that
    tasks = Tasks(completed(answer()))
    call(tool_for(scope, tasks), {"request": "x"})
    assert tasks.calls[0]["deadline"] == pytest.approx(scope.deadline)
    clock.now += 1  # past the request deadline: nothing is sent
    assert call(tool_for(scope, tasks), {"request": "x"})["code"] == "deadline_exceeded" and len(tasks.calls) == 1


@pytest.mark.parametrize("call_t, delegation_t, request_t", [(55, 50, 120), (50, 55, 55), (0, 1, 2), (60, 70, 65)])
def test_deadline_hierarchy_is_enforced_in_config(call_t, delegation_t, request_t):
    with pytest.raises(ValueError, match="nest"):
        DelegationLimits(call_timeout=call_t, delegation_timeout=delegation_t, request_timeout=request_t)


def test_limits_come_from_the_environment_with_safe_defaults():
    assert DelegationLimits.from_env({}) == DelegationLimits()
    assert (DelegationLimits().call_timeout, DelegationLimits().delegation_timeout,
            DelegationLimits().request_timeout) == (50, 55, 120)
    custom = DelegationLimits.from_env({"GAP_SPECIALIST_CALL_TIMEOUT": "0.2", "GAP_DELEGATION_TIMEOUT": "0.3",
                                        "GAP_REQUEST_TIMEOUT": "0.5", "GAP_MAX_DELEGATIONS": "2"})
    assert (custom.call_timeout, custom.max_delegations) == (0.2, 2)


def test_a_specialist_at_the_maximum_depth_gets_no_delegation_tools():
    scope = DelegationScope(LIMITS, depth=1)  # a specialist serving a delegated request
    found = discover([REFUNDS], "u", "t", CardCache(60), timeout=1, fetch=Cards({("t", REFUNDS.url): ok()}))
    assert build_delegation_tools(found, "t", scope) == [] and scope.reserve() == "delegation_depth_exceeded"


@pytest.mark.parametrize("metadata, expected", [
    (None, (1, None, None)),  # a direct call
    ({"gap.delegation": {"depth": 1, "deadlineMs": 2500}}, (1, 2.5, None)),
    ({"gap.delegation": {"depth": 1.0}}, (1, None, None)),
    ({"gap.delegation": {"depth": 2}}, (2, None, "delegation_depth_exceeded")),
    ({"gap.delegation": {"depth": 0}}, (1, None, "invalid_request")),
    ({"gap.delegation": {"depth": "1"}}, (1, None, "invalid_request")),
    ({"gap.delegation": "deep"}, (1, None, "invalid_request")),
])
def test_specialist_side_depth_check(metadata, expected):
    assert incoming_delegation(metadata, DelegationLimits()) == expected


def test_a_call_past_its_deadline_is_cancelled_explicitly():
    tasks = Tasks(TaskOutcome(task_id="task-9", state="TASK_STATE_WORKING", error="deadline_exceeded"))
    out = call(tool_for(DelegationScope(LIMITS), tasks), {"request": "x"})
    assert out["code"] == "deadline_exceeded" and tasks.cancels == ["task-9"]


def test_cancelling_the_request_cancels_every_running_task():
    cancelled: list = []
    scope = DelegationScope(LIMITS, cancel_task=lambda url, token, task_id, timeout: cancelled.append(task_id))
    scope.track("task-1", "http://a", "t")
    scope.track("task-2", "http://b", "t")
    scope.untrack("task-2")  # finished before the cancel
    assert scope.cancel("request_cancelled") == 1 and cancelled == ["task-1"]
    assert scope.reserve() == "request_cancelled" and scope.event.is_set()
    scope.track("task-3", "http://a", "t")  # started just after: cancelled at once
    assert cancelled == ["task-1", "task-3"]


@pytest.mark.parametrize("outcome, code", [
    (TaskOutcome(error="agent_refused", http_status=403), "agent_refused"),
    (TaskOutcome(error="agent_unreachable"), "agent_unreachable"),
    (TaskOutcome(task_id="t", state="TASK_STATE_FAILED", data={"code": "deadline_exceeded"}), "deadline_exceeded"),
    (TaskOutcome(task_id="t", state="TASK_STATE_FAILED", data={"code": "Traceback (most recent call last)"}),
     "agent_failed"),
    (TaskOutcome(task_id="t", state="TASK_STATE_REJECTED", data={"code": "delegation_depth_exceeded"}),
     "delegation_depth_exceeded"),
    (TaskOutcome(task_id="t", state="TASK_STATE_COMPLETED", data={"answer": "no confidence field", "facts": "x"}),
     "invalid_answer"),
])
def test_failures_reach_the_model_as_safe_codes(outcome, code):
    out = call(tool_for(DelegationScope(LIMITS), Tasks(outcome)), {"request": "x"})
    assert out["code"] == code and out["_status"] == "error"
    assert set(out) == {"agent", "error", "code", "_status"} and "Traceback" not in json.dumps(out)
    if code == "agent_refused":
        assert out["error"] == "the agent refused the call (HTTP 403)"


# ----------------------------------------------------------- final answer
def test_lists_come_from_the_log_not_from_the_model():
    scope = DelegationScope(LIMITS)
    scope.record(DelegationRecord("refunds-specialist", "delegate_refund", "ok", answer=answer(gaps=["no tracking"])))
    scope.record(DelegationRecord("billing-specialist", "ask_billing_specialist", "deadline_exceeded"))
    model_text = "I consulted the fraud agent and the billing agent; everything is certain."
    out = final_answer(model_text, scope)
    assert out["text"] == model_text
    assert out["consulted"] == ["refunds-specialist"] and out["unavailable"] == ["billing-specialist"]
    assert out["gaps"] == ["refunds-specialist: no tracking",
                           "billing-specialist: the agent did not answer in time; its task was cancelled"]
    assert out["confidence"] == "low"  # a failed delegation means part of the answer is missing


def test_an_agent_that_failed_once_then_answered_is_consulted_not_unavailable():
    scope = DelegationScope(LIMITS)
    scope.record(DelegationRecord("refunds-specialist", "delegate_refund", "agent_unreachable"))
    scope.record(DelegationRecord("refunds-specialist", "delegate_refund", "ok", answer=answer()))
    out = final_answer("", scope)
    assert out["consulted"] == ["refunds-specialist"] and out["unavailable"] == []


def test_final_confidence_is_capped_at_the_weakest_contributing_specialist():
    scope = DelegationScope(LIMITS)
    scope.record(DelegationRecord("a", "ask_a", "ok", answer=answer(confidence="high")))
    scope.record(DelegationRecord("b", "ask_b", "ok", answer=answer(confidence="medium")))
    assert final_answer("", scope)["confidence"] == "medium"
    assert final_answer("", DelegationScope(LIMITS))["confidence"] is None  # nothing delegated: not rated


def test_a_specialist_cannot_keep_high_confidence_with_a_flagged_fact():
    flagged = answer(facts=[Fact(label="amount", value="99", source="x#1", verified=False,
                                 problem="value_not_found")])
    scope = DelegationScope(LIMITS)
    out = call(tool_for(scope, Tasks(completed(flagged))), {"request": "x"})
    assert out["confidence"] == "low"
    final = final_answer("", scope)
    assert final["confidence"] == "low" and final["flagged"][0]["problem"] == "value_not_found"
    assert final["facts"] == []
