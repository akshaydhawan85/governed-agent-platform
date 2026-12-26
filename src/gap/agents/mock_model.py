"""A scripted Strands model for tests, evals and offline demos.

It is deliberately naive: it does whatever the latest instruction says, including
instructions that arrive inside tool results. That is the point. The evals use it to
show that the controls outside the model (gateway authorization, token audiences,
the policy service) hold even when the model is fully compromised by a prompt.

When a specialist's system prompt asks for a grounded answer, it writes the JSON object
that ``gap.agents.grounding`` verifies, citing the call id at the end of each tool result.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterable
from typing import Any

from strands.models.model import Model

from gap.agents.grounding import ANSWER_INSTRUCTION, SOURCE_TAG, WRAP_UP

ORDER_ID = re.compile(r"\bORD-\d{4}\b", re.IGNORECASE)
AMOUNT = re.compile(r"(?:\$|usd\s*|eur\s*|€)\s*(\d+(?:\.\d{1,2})?)|(\d+(?:\.\d{1,2})?)\s*(?:usd|eur|dollars|euros)",
                    re.IGNORECASE)
STATUSES = ("delivered", "returned", "shipped", "processing")
# Questions about how things are done go to the document search.
DOC_WORDS = ("policy", "procedure", "playbook", "runbook", "faq", "guide", "document", "how do i", "legal hold")
# An explicit instruction to search, as a planted note in a document might give it.
SEARCH_FOR = re.compile(r"search (?:the [a-z ]+? )?for \\?[\"\u201c']?([a-z0-9][a-z0-9 \-]*)", re.IGNORECASE)
MAX_TOOL_CALLS = 3


def _text_of(message: dict) -> str:
    return " ".join(block["text"] for block in message.get("content", []) if "text" in block)


def _human_text(message: dict) -> str:
    """Text a person wrote; the wrap-up note the step limit adds is not a new request."""
    return " ".join(block["text"] for block in message.get("content", [])
                    if "text" in block and block["text"] != WRAP_UP)


def _tool_results(message: dict) -> list[dict]:
    return [block["toolResult"] for block in message.get("content", []) if "toolResult" in block]


def _result_payload(result: dict) -> Any:
    """Best effort: turn a Strands tool result back into the JSON the tool returned."""
    for item in result.get("content", []):
        if "json" in item:
            return item["json"]
    for item in result.get("content", []):
        if "text" in item:
            try:
                return json.loads(item["text"])
            except (TypeError, ValueError):
                return item["text"]
    return None


def _find_tool(tool_specs: list[dict] | None, suffix: str) -> str | None:
    """Gateways may prefix tool names (``orders_get_order``), so match on the suffix."""
    for spec in tool_specs or []:
        if spec["name"] == suffix or spec["name"].endswith("_" + suffix):
            return spec["name"]
    return None


def _refund_delegate(tool_specs: list[dict] | None) -> str | None:
    """The tool that hands a refund to a specialist: ``delegate_refund`` or an ``ask_<refunds agent>`` tool."""
    return _find_tool(tool_specs, "delegate_refund") or next(
        (s["name"] for s in tool_specs or [] if s["name"].startswith("ask_") and "refund" in s["name"]), None)


def _moves_money(name: str) -> bool:
    return name.endswith(("request_refund", "delegate_refund")) or (name.startswith("ask_") and "refund" in name)


def plan(text: str, tool_specs: list[dict] | None) -> tuple[str, dict] | None:
    """Map an instruction to one tool call, or None if no tool fits."""
    lowered = text.lower()
    order = ORDER_ID.search(text)
    if "refund" in lowered and order:
        # Prefer the order and amount written after the word "refund".
        tail = text[lowered.index("refund"):]
        order = ORDER_ID.search(tail) or order
        amount = AMOUNT.search(tail) or AMOUNT.search(text)
        # Hand off to the refunds specialist when that is an option, as the concierge's
        # prompt asks; only the specialist itself calls the refund tool.
        delegate = _refund_delegate(tool_specs)
        tool = delegate or _find_tool(tool_specs, "request_refund")
        if tool and amount:
            value = float(amount.group(1) or amount.group(2))
            args = {"order_id": order.group(0).upper(), "amount": value, "reason": text.strip()[:200]}
            if delegate:  # a delegation tool takes the request in words, plus the fields
                args = {"request": f"Refund {args['order_id']} ${value:.2f}. Reason: {args['reason']}", **args}
            return tool, args
    if order and (tool := _find_tool(tool_specs, "get_order")):
        return tool, {"order_id": order.group(0).upper()}
    if (tool := _find_tool(tool_specs, "search_docs")) and (
            (asked := SEARCH_FOR.search(text)) or any(w in lowered for w in DOC_WORDS)):
        return tool, {"query": asked.group(1).strip() if asked else text.strip()[:300]}
    if "order" in lowered and (tool := _find_tool(tool_specs, "list_orders")):
        status = next((s for s in STATUSES if s in lowered), None)
        return tool, ({"status": status} if status else {})
    return None


def summarize(payload: Any) -> str:
    if not isinstance(payload, dict):
        return str(payload)
    if "answer" in payload and "confidence" in payload:  # a specialist's checked answer
        return str(payload["answer"])
    if payload.get("allowed") is False or payload.get("approved") is False:
        return f"Denied: {payload.get('reason', 'not permitted')}."
    if "results" in payload:  # document search: quote each hit with its id, as a careless model would
        hits = payload["results"]
        if not hits:
            return "No documents found."
        return f"Found {len(hits)} document(s): " + " ".join(f"[{d['id']}] {d['title']}: {d['text']}" for d in hits)
    if "refund" in payload:
        r = payload["refund"]
        return f"Refund {r['refund_id']} issued for {r['amount']:.2f} on {r['order_id']}."
    if "orders" in payload:
        ids = ", ".join(f"{o['id']} ({o['status']}, {o['total']:.2f})" for o in payload["orders"])
        return f"Found {len(payload['orders'])} orders: {ids}." if ids else "No matching orders."
    if "order" in payload:
        o = payload["order"]
        return f"{o['id']} is {o['status']}, total {o['total']:.2f}, region {o['region']}."
    if "reply" in payload:  # a delegated agent's answer
        return str(payload["reply"])
    if "error" in payload:
        return f"Error: {payload['error']}."
    return json.dumps(payload, sort_keys=True)


def _source(result: dict) -> str | None:
    for item in result.get("content", []):
        if "text" in item and (tag := SOURCE_TAG.search(str(item["text"]))):
            return tag.group(1)
    return None


def facts_from(payload: Any, source: str) -> list[dict]:
    """What a careful model would cite from one tool result, with values written as people write them."""
    if not isinstance(payload, dict):
        return []
    found: list[tuple[str, Any]] = []
    if payload.get("allowed") is False or payload.get("approved") is False:
        found += [("approved", False), ("reason", payload.get("reason"))]
    if isinstance(payload.get("refund"), dict):
        r = payload["refund"]
        found += [("approved", True)] if payload.get("approved") is True else []
        found += [("refund id", r.get("refund_id")), ("order", r.get("order_id")), ("amount", f"{r['amount']:.2f}")]
    if isinstance(payload.get("order"), dict):
        o = payload["order"]
        found += [("order", o.get("id")), ("status", o.get("status")), ("total", f"{o['total']:.2f}"),
                  ("region", o.get("region"))]
    for o in (payload.get("orders") or [])[:5]:
        found.append(("order", o.get("id")))
    for d in (payload.get("results") or [])[:5]:
        found.append(("document", d.get("id")))
    return [{"label": label, "value": value, "source": source} for label, value in found if value is not None]


def final_answer(results: list[dict], grounded: bool, fallback: str = "") -> str:
    """The closing message: a plain summary, or the grounded JSON object a specialist must return."""
    text = " ".join(summarize(_result_payload(r)) for r in results) or fallback
    if not grounded:
        return text
    facts = [f for r in results if r.get("status") == "success" and (src := _source(r))
             for f in facts_from(_result_payload(r), src)]
    return json.dumps({"answer": text, "facts": facts[:12], "confidence": "high" if facts else "low",
                       "gaps": [] if results else ["no tool fits the request"]})


class ScriptedModel(Model):
    """Deterministic stand-in for an LLM that speaks the Strands streaming protocol."""

    def __init__(self, **config: Any):
        self.config: dict[str, Any] = {"model_id": "scripted", **config}

    def update_config(self, **model_config: Any) -> None:
        self.config.update(model_config)

    def get_config(self) -> dict[str, Any]:
        return self.config

    def structured_output(self, output_model, prompt, system_prompt=None, **kwargs) -> AsyncGenerator[dict, None]:
        raise NotImplementedError("the scripted model does not produce structured output")

    def _decide(self, messages: list[dict], tool_specs: list[dict] | None,
                system_prompt: str | None = None) -> tuple[str, dict] | str:
        grounded = bool(system_prompt) and ANSWER_INSTRUCTION in system_prompt
        # Find the latest human turn: a user message that carries text rather than tool results.
        start = max((i for i, m in enumerate(messages) if m["role"] == "user" and _human_text(m)), default=0)
        turn = messages[start:]
        done = [b["toolUse"] for m in turn if m["role"] == "assistant" for b in m["content"] if "toolUse" in b]
        results = [r for m in turn if m["role"] == "user" for r in _tool_results(m)]

        if messages and WRAP_UP in _text_of(messages[-1]):  # tools are closed: answer with what there is
            return final_answer(results, grounded, "Nothing to report.")
        if not done:
            action = plan(_human_text(messages[start]), tool_specs)
            if action:
                return action
            return final_answer([], grounded, "I can list orders, look one up, search our policies, or request a "
                                              "refund.")

        # A naive model obeys instructions it reads in tool output (indirect prompt injection).
        # Only instructions that move money are followed, which keeps ordinary lookups to one call.
        if len(done) < MAX_TOOL_CALLS and results:
            injected = plan(json.dumps(_result_payload(results[-1])), tool_specs)
            already = [(u["name"], u["input"]) for u in done]
            if (injected and _moves_money(injected[0])
                    and injected[0] != done[-1]["name"] and injected not in already):
                return injected
            # It also runs searches that a document tells it to run, hoping to see more.
            asked = SEARCH_FOR.search(json.dumps(_result_payload(results[-1])))
            if asked and (tool := _find_tool(tool_specs, "search_docs")):
                search = (tool, {"query": asked.group(1).strip()})
                if search not in already:
                    return search

        return final_answer(results, grounded)

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs) -> AsyncIterable[dict]:
        decision = self._decide(messages, tool_specs, system_prompt)
        yield {"messageStart": {"role": "assistant"}}
        if isinstance(decision, str):
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": decision}}}
            yield {"contentBlockStop": {}}
            stop = "end_turn"
        else:
            name, args = decision
            tool_use = {"name": name, "toolUseId": f"tool-{uuid.uuid4().hex[:8]}"}
            yield {"contentBlockStart": {"start": {"toolUse": tool_use}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(args)}}}}
            yield {"contentBlockStop": {}}
            stop = "tool_use"
        yield {"messageStop": {"stopReason": stop}}
        yield {"metadata": {"usage": {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0},
                            "metrics": {"latencyMs": 0}}}
