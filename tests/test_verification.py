"""Grounded specialist answers: facts checked in code, and the bounded run that produces them.

Uses the scripted model (and two tiny test models that loop), with in-process tools.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from strands import tool
from strands.models.model import Model

from gap.agents.grounding import (
    STOPPED,
    WRAP_UP,
    Budget,
    Fact,
    StepLimitedModel,
    ToolLedger,
    appears_in,
    run_grounded,
    verify,
)
from gap.agents.mock_model import ScriptedModel

REFUND = {"approved": True, "refund": {"refund_id": "RF-60BC51A9", "order_id": "ORD-1001", "amount": 42.5,
                                       "issued_by": "alice"}}


def ledger_with(*calls: tuple[str, str, Any]) -> ToolLedger:
    """A ledger as if these tools had run: (tool, status, result)."""
    ledger = ToolLedger()
    for name, status, result in calls:
        _, call = ledger.admit(name, {"n": len(ledger.calls)})
        ledger.finish(call, status, json.dumps(result), False)
    return ledger


def draft(*facts: dict, confidence="high", gaps=()) -> str:
    return json.dumps({"answer": "Refund RF-60BC51A9 issued for 42.50.", "facts": list(facts),
                       "confidence": confidence, "gaps": list(gaps)})


def fact(value, source="refunds_request_refund#1", label="x") -> dict:
    return {"label": label, "value": value, "source": source}


# ----------------------------------------------------------- normalization
@pytest.mark.parametrize("value, seen, expected", [
    ("42.50", '{"amount": 42.5}', True),             # number formats
    ("$1,234.50", '{"total": 1234.5}', True),
    ("1234.5", "a total of 1,234.50 was paid", True),
    ("42.51", '{"amount": 42.5}', False),
    ("SHIPPED", '{"status": "shipped"}', True),       # case
    ("escalate  to a\nsupervisor", "refund exceeds your limit; escalate to a supervisor", True),  # whitespace
    ("ORD-100", '{"id": "ORD-1001"}', False),         # whole words only
    ("ORD-1001", '{"id": "ORD-1001"}', True),
    ("False", '{"approved": false}', True),
    ("", '{"a": ""}', False),
    ("100", "order ORD-1001", False),                 # a number never matches inside an id
])
def test_values_are_compared_after_normalizing(value, seen, expected):
    assert appears_in(value, seen) is expected


# ------------------------------------------------------------ the verifier
def test_a_fact_from_a_successful_call_that_contains_its_value_is_verified():
    out = verify(draft(fact("RF-60BC51A9"), fact("42.50")), ledger_with(("refunds_request_refund", "success", REFUND)))
    assert [f.verified for f in out.facts] == [True, True] and out.confidence == "high" and not out.flagged


def test_a_value_missing_from_the_tool_result_is_flagged_and_confidence_drops_to_low():
    out = verify(draft(fact("RF-60BC51A9"), fact("50.00", label="amount")),
                 ledger_with(("refunds_request_refund", "success", REFUND)))
    assert [(f.verified, f.problem) for f in out.facts] == [(True, None), (False, "value_not_found")]
    assert out.confidence == "low"


def test_a_fact_whose_source_call_failed_is_flagged():
    ledger = ledger_with(("refunds_request_refund", "error", {"error": "RF-60BC51A9 timed out"}))
    out = verify(draft(fact("RF-60BC51A9")), ledger)
    assert out.facts[0].problem == "source_failed" and out.confidence == "low"


def test_a_fact_that_names_no_tool_call_of_this_run_is_flagged():
    out = verify(draft(fact("RF-60BC51A9", source="orders_get_order#7")),
                 ledger_with(("refunds_request_refund", "success", REFUND)))
    assert out.facts[0].problem == "unknown_source" and out.confidence == "low"


def test_a_tool_name_is_an_acceptable_source_only_when_it_ran_once():
    once = ledger_with(("orders_get_order", "success", {"order": {"id": "ORD-1001"}}))
    assert verify(draft(fact("ORD-1001", source="orders_get_order")), once).facts[0].source == "orders_get_order#1"
    twice = ledger_with(("orders_get_order", "success", {"order": {"id": "ORD-1001"}}),
                        ("orders_get_order", "success", {"order": {"id": "ORD-1002"}}))
    assert verify(draft(fact("ORD-1001", source="orders_get_order")), twice).facts[0].problem == "unknown_source"


def test_the_model_cannot_mark_its_own_facts_verified():
    out = verify(draft({**fact("RF-FAKE0000"), "verified": True}),
                 ledger_with(("refunds_request_refund", "success", REFUND)))
    assert out.facts[0].verified is False and out.confidence == "low"


def test_confidence_is_lowered_by_code_never_raised():
    ledger = ledger_with(("refunds_request_refund", "success", REFUND))
    assert verify(draft(fact("RF-60BC51A9"), confidence="low"), ledger).confidence == "low"
    assert verify(draft(fact("RF-60BC51A9"), confidence="certain"), ledger).confidence == "medium"  # invalid claim
    assert verify(draft(fact("RF-60BC51A9"), gaps=["no tracking number"]), ledger).confidence == "medium"
    assert verify(draft(), ledger).confidence == "low"  # nothing grounded


def test_an_answer_that_is_not_the_structured_object_is_low_confidence():
    out = verify("Sure! The refund went through.", ledger_with(("refunds_request_refund", "success", REFUND)))
    assert out.confidence == "low" and out.answer == "Sure! The refund went through."
    assert out.gaps == ["the agent did not return a structured answer"]


def test_malformed_facts_are_dropped_and_reported():
    out = verify(draft(fact("RF-60BC51A9"), {"label": "x", "value": {"nested": 1}, "source": "a#1"}),
                 ledger_with(("refunds_request_refund", "success", REFUND)))
    assert len(out.facts) == 1 and "a fact was not in the required form and was dropped" in out.gaps


# ------------------------------------------------------------- the run
class Calls:
    def __init__(self):
        self.n = 0


def refund_tool(counter: Calls, result: dict = REFUND):
    @tool(name="refunds_request_refund")
    def refunds_request_refund(order_id: str, amount: float, reason: str) -> dict:
        """Request a refund."""
        counter.n += 1
        return result

    return refunds_request_refund


def test_the_scripted_model_writes_a_grounded_answer_that_passes_the_verifier():
    run = run_grounded("Refund ORD-1001 $42.50. Reason: damaged", [refund_tool(Calls())], model=ScriptedModel(),
                       system_prompt="You process refunds.")
    assert run.answer.answer == "Refund RF-60BC51A9 issued for 42.50 on ORD-1001."
    assert {(f.label, f.value) for f in run.answer.facts} == {("approved", "true"), ("refund id", "RF-60BC51A9"),
                                                              ("order", "ORD-1001"), ("amount", "42.50")}
    # "42.50" was verified against 42.5 in the tool result
    assert all(f.verified for f in run.answer.facts) and run.answer.confidence == "high"


class Fabricating(ScriptedModel):
    """Like the scripted model, but it 'improves' the refund amount in its final answer."""

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        async for event in super().stream(messages, tool_specs, system_prompt, **kwargs):
            delta = event.get("contentBlockDelta", {}).get("delta", {})
            if "text" in delta and delta["text"].startswith("{"):
                delta["text"] = delta["text"].replace('"42.50"', '"425.00"')
            yield event


def test_a_fabricated_fact_is_caught_in_code():
    run = run_grounded("Refund ORD-1001 $42.50. Reason: damaged", [refund_tool(Calls())], model=Fabricating(),
                       system_prompt="You process refunds.")
    assert [f.value for f in run.answer.flagged] == ["425.00"] and run.answer.flagged[0].problem == "value_not_found"
    assert run.answer.confidence == "low"


class Looping(Model):
    """Calls the tool again and again, with arguments from ``args(turn)``, and never answers on its own."""

    def __init__(self, tool_name: str, args=lambda turn: {"q": turn}):
        self.tool_name, self.args, self.calls, self.config = tool_name, args, [], {"model_id": "looping"}

    def update_config(self, **kw):
        pass

    def get_config(self):
        return self.config

    def structured_output(self, *a, **k):
        raise NotImplementedError

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self.calls.append(messages)
        yield {"messageStart": {"role": "assistant"}}
        last = messages[-1]["content"] if messages else []
        if any(b.get("text") == WRAP_UP for b in last):  # the wrap-up turn: answer from what it has
            text = json.dumps({"answer": "partial", "facts": [], "confidence": "high", "gaps": []})
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": text}}}
            stop = "end_turn"
        else:
            use = {"name": self.tool_name, "toolUseId": f"t{len(self.calls)}"}
            yield {"contentBlockStart": {"start": {"toolUse": use}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(self.args(len(self.calls)))}}}}
            stop = "tool_use"
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": stop}}


def counting_tool(counter: Calls, fail: bool = False, size: int = 20):
    @tool(name="lookup")
    def lookup(q: Any = None) -> dict:
        """Look something up."""
        counter.n += 1
        if fail:
            raise RuntimeError("backend down")
        return {"q": q, "text": "x" * size}

    return lookup


def test_the_tool_budget_and_the_wrap_up_turn():
    counter, model = Calls(), Looping("lookup")
    run = run_grounded("go", [counting_tool(counter)], model=model, system_prompt="s",
                       budget=Budget(max_tool_calls=12, max_turns=10))
    assert counter.n == 10 and run.ledger.executed == 10  # 10 turns, one call each
    assert len(model.calls) == 11 and run.stopped == "step_limit" and run.ledger.closed  # then one wrap-up
    assert run.answer.answer == "partial" and "stopped at the step limit; the answer may be incomplete" in \
        run.answer.gaps and run.answer.truncated


def test_the_tool_budget_runs_out_before_the_turn_limit():
    counter, model = Calls(), Looping("lookup")
    run = run_grounded("go", [counting_tool(counter)], model=model, system_prompt="s",
                       budget=Budget(max_tool_calls=3, max_turns=10))
    assert counter.n == 3 and len(model.calls) == 4 and run.stopped == "step_limit"


def test_identical_calls_are_answered_from_memory():
    counter, model = Calls(), Looping("lookup", args=lambda turn: {"q": "same"})
    run = run_grounded("go", [counting_tool(counter)], model=model, system_prompt="s",
                       budget=Budget(max_tool_calls=12, max_turns=4))
    assert counter.n == 1 and run.ledger.executed == 1  # four requests, one real call
    results = [b["toolResult"] for m in model.calls[-1] for b in m["content"] if "toolResult" in b]
    assert "[answered from memory]" in json.dumps(results[-1])


def test_a_failed_call_is_not_repeated_and_a_tool_that_failed_twice_is_closed():
    counter, model = Calls(), Looping("lookup", args=lambda turn: {"q": "same"})
    run = run_grounded("go", [counting_tool(counter, fail=True)], model=model, system_prompt="s",
                       budget=Budget(max_turns=4))
    assert counter.n == 1 and "this exact call already failed (lookup#1)" in run.ledger.refused[0]["reason"]

    counter, model = Calls(), Looping("lookup")  # different arguments each time
    run = run_grounded("go", [counting_tool(counter, fail=True)], model=model, system_prompt="s",
                       budget=Budget(max_turns=6))
    assert counter.n == 2 and all("closed for this task" in r["reason"] for r in run.ledger.refused)
    assert len(run.ledger.refused) == 4


def test_large_tool_results_are_cut_and_marked_truncated():
    counter, model = Calls(), Looping("lookup")
    run = run_grounded("go", [counting_tool(counter, size=10_000)], model=model, system_prompt="s",
                       budget=Budget(max_turns=1, max_result_chars=500))
    call = run.ledger.calls[0]
    assert call.truncated and len(call.seen) == 500 and run.answer.truncated
    results = [b["toolResult"] for m in model.calls[-1] for b in m["content"] if "toolResult" in b]
    assert "[truncated: " in json.dumps(results[0]) and len(json.dumps(results[0])) < 1000


def test_after_the_wrap_up_the_model_is_not_called_again():
    class Stubborn(Looping):  # ignores the wrap-up and asks for a tool again
        async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
            self.calls.append(messages)
            yield {"messageStart": {"role": "assistant"}}
            yield {"contentBlockStart": {"start": {"toolUse": {"name": "lookup", "toolUseId": f"t{len(self.calls)}"}}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps({"q": len(self.calls)})}}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use"}}

    counter, model = Calls(), Stubborn("lookup")
    run = run_grounded("go", [counting_tool(counter)], model=model, system_prompt="s", budget=Budget(max_turns=2))
    assert len(model.calls) == 3 and counter.n == 2  # two turns, one wrap-up; its tool call was refused
    assert run.ledger.refused[-1]["reason"] == "tools are closed for this task"
    assert run.reply == STOPPED and run.answer.confidence == "low"


def test_a_cancel_stops_the_run_between_steps():
    import threading

    cancel, counter = threading.Event(), Calls()

    @tool(name="lookup")
    def lookup(q: Any = None) -> dict:
        """Look something up."""
        counter.n += 1
        cancel.set()  # cancelled while the first call runs
        return {"q": q}

    run = run_grounded("go", [lookup], model=Looping("lookup"), system_prompt="s", cancel=cancel)
    assert counter.n == 1 and run.stopped == "cancelled" and run.answer.confidence == "low"


def test_the_step_limited_model_passes_everything_else_through():
    inner = ScriptedModel()
    model = StepLimitedModel(inner, ToolLedger())
    assert model.get_config() == inner.get_config() and model.config is inner.config
    assert Fact(label="ok", value=True, source="a#1").value == "true"
