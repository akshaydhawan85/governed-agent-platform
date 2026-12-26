"""Grounded specialist answers: a tool budget around the model, and facts checked in code.

A specialist answers with a structured object::

    {"answer": str, "facts": [{"label", "value", "source"}], "confidence": "high|medium|low",
     "gaps": [str], "truncated": bool}

The model writes the draft. Code decides what it is worth:

* A fact is verified only if its ``source`` names a tool call that succeeded in this run
  and its ``value`` appears in what that call returned (case, whitespace and number
  formats normalized, so ``42.50`` matches ``42.5``). Anything else is flagged, and one
  flagged fact drops the confidence to ``low``.
* The model's own confidence is only a ceiling it proposes; code lowers it, never raises it.

The run itself is bounded: a tool-call budget and a turn limit, identical calls answered
from memory, a refused repeat of a failed call, a breaker that closes a tool after two
failures, a size cap on every tool result, and one final wrap-up turn with tools closed.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import AsyncIterable, Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator
from strands.models.model import Model
from strands.tools.tools import PythonAgentTool
from strands.types.tools import AgentTool

Confidence = Literal["high", "medium", "low"]
RANK = {"low": 0, "medium": 1, "high": 2}

# The specialist's system prompt ends with this. The scripted model looks for it too.
ANSWER_INSTRUCTION = (
    "Finish with your final answer as one JSON object and nothing else: "
    '{"answer": "<what you found or did>", "facts": [{"label": "<what>", "value": "<exact value>", '
    '"source": "<call id of the tool result it came from>"}], "confidence": "high|medium|low", '
    '"gaps": ["<what you could not find out>"]}. Every tool result ends with its call id, '
    "for example [source: orders_get_order#1]. State only facts you read in a tool result."
)
WRAP_UP = ("Tools are now closed: the step limit for this task is reached. Write your final answer "
           "from what you already have.")
STOPPED = "Stopped before finishing: the step limit was reached."
CANCELLED = "Stopped: the task was cancelled."
SOURCE_TAG = re.compile(r"\[source: ([A-Za-z0-9_.:-]+#\d+)\]")


def lowest(*levels: str) -> str:
    return min(levels, key=lambda level: RANK.get(level, 0))


# ------------------------------------------------------------------ the answer
class Fact(BaseModel):
    label: str = Field(max_length=200)
    value: str = Field(max_length=2000)
    source: str = Field(max_length=200)
    verified: bool = False
    problem: str | None = None  # why a fact is flagged: unknown_source, source_failed, value_not_found

    @field_validator("value", mode="before")
    @classmethod
    def _scalar(cls, value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int | float | Decimal):
            return str(value)
        if isinstance(value, str):
            return value
        raise ValueError("a fact's value must be a string, number or boolean")


class StructuredAnswer(BaseModel):
    answer: str = Field(max_length=8000)
    facts: list[Fact] = Field(default_factory=list, max_length=50)
    confidence: Confidence = "low"
    gaps: list[str] = Field(default_factory=list, max_length=50)
    truncated: bool = False

    @property
    def flagged(self) -> list[Fact]:
        return [f for f in self.facts if not f.verified]


# --------------------------------------------------------------------- budget
@dataclass(frozen=True)
class Budget:
    max_tool_calls: int = 12
    max_turns: int = 10
    max_result_chars: int = 4000
    breaker_failures: int = 2

    @classmethod
    def from_env(cls, env: dict | None = None) -> Budget:
        env = os.environ if env is None else env
        return cls(max_tool_calls=int(env.get("GAP_SPECIALIST_MAX_TOOL_CALLS", cls.max_tool_calls)),
                   max_turns=int(env.get("GAP_SPECIALIST_MAX_TURNS", cls.max_turns)),
                   max_result_chars=int(env.get("GAP_TOOL_RESULT_MAX_CHARS", cls.max_result_chars)))


@dataclass
class ToolCall:
    call_id: str
    tool: str
    input: dict
    status: str  # "success" | "error"
    seen: str  # the result text exactly as the model received it (after the size cap)
    truncated: bool = False


@dataclass
class ToolLedger:
    """Every tool call of one run, and the rules for the next one."""

    budget: Budget = field(default_factory=Budget)
    calls: list[ToolCall] = field(default_factory=list)
    refused: list[dict] = field(default_factory=list)
    closed: bool = False  # set for the wrap-up turn
    _memo: dict[tuple[str, str], ToolCall] = field(default_factory=dict)
    _failures: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def executed(self) -> int:
        return len(self.calls)

    @property
    def exhausted(self) -> bool:
        return self.executed >= self.budget.max_tool_calls

    @property
    def truncated(self) -> bool:
        return any(c.truncated for c in self.calls)

    def admit(self, tool: str, args: dict) -> tuple[str, Any]:
        """Decide what happens to a call: ("run", call_id), ("memory", ToolCall) or ("refuse", reason)."""
        key = (tool, _canonical(args))
        with self._lock:
            if self.closed:
                return self._refuse(tool, args, "tools are closed for this task")
            previous = self._memo.get(key)
            if previous and previous.status == "success":
                return "memory", previous
            if previous:  # the same call already failed; it would fail again
                return self._refuse(tool, args, f"this exact call already failed ({previous.call_id})")
            if self._failures.get(tool, 0) >= self.budget.breaker_failures:
                return self._refuse(tool, args, f"{tool} failed {self.budget.breaker_failures} times "
                                                "and is closed for this task")
            if self.exhausted:
                return self._refuse(tool, args, f"the tool budget of {self.budget.max_tool_calls} calls is used up")
            n = sum(1 for c in self.calls if c.tool == tool) + 1
            call = ToolCall(f"{tool}#{n}", tool, args, "pending", "")
            self.calls.append(call)
            self._memo[key] = call
            return "run", call

    def finish(self, call: ToolCall, status: str, seen: str, truncated: bool) -> None:
        with self._lock:
            call.status, call.seen, call.truncated = status, seen, truncated
            if status != "success":
                self._failures[call.tool] = self._failures.get(call.tool, 0) + 1

    def lookup(self, source: str) -> ToolCall | None:
        """The call a fact names: its call id, or a tool name that ran exactly once."""
        source = source.strip().strip("[]").removeprefix("source:").strip()
        for call in self.calls:
            if call.call_id == source:
                return call
        named = [c for c in self.calls if c.tool == source]
        return named[0] if len(named) == 1 else None

    def _refuse(self, tool: str, args: dict, reason: str) -> tuple[str, str]:
        self.refused.append({"tool": tool, "input": args, "reason": reason})
        return "refuse", reason


def _canonical(args: Any) -> str:
    return json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)


def _tool_result_of(event: Any) -> dict | None:
    """The final event of a Strands tool stream carries the result; its shape varies by version."""
    if isinstance(event, dict):
        if isinstance(event.get("tool_result"), dict):
            return event["tool_result"]
        if "toolUseId" in event and "content" in event:
            return event
    result = getattr(event, "tool_result", None)
    return result if isinstance(result, dict) else None


def result_text(result: dict) -> str:
    """The tool result as the model reads it: its content blocks, as text."""
    chunks = []
    for item in result.get("content", []):
        if "text" in item:
            chunks.append(str(item["text"]))
        elif "json" in item:
            chunks.append(json.dumps(item["json"], ensure_ascii=False, sort_keys=True))
    return "\n".join(chunks)


def cap_result(result: dict, max_chars: int) -> tuple[list[dict], str, bool]:
    """Cut a tool result at the size cap. Returns the new content, the text seen, and whether it was cut."""
    text = result_text(result)
    if len(text) <= max_chars:
        return list(result.get("content", [])), text, False
    seen = text[:max_chars]
    return [{"text": seen + f"\n[truncated: {len(text) - max_chars} more characters not shown]"}], seen, True


def budgeted(tool: AgentTool, ledger: ToolLedger, cancel: threading.Event | None = None) -> AgentTool:
    """Wrap a tool so every call goes through the ledger's rules and is tagged with its call id."""

    async def call(tool_use: dict, **invocation_state: Any) -> dict:
        tool_use_id, args = tool_use["toolUseId"], tool_use.get("input") or {}
        if cancel is not None and cancel.is_set():
            return _refusal(tool_use_id, "the task was cancelled")
        verdict, detail = ledger.admit(tool.tool_name, args)
        if verdict == "refuse":
            return _refusal(tool_use_id, detail)
        if verdict == "memory":
            content, _, _ = cap_result({"content": [{"text": detail.seen}]}, ledger.budget.max_result_chars)
            return {"toolUseId": tool_use_id, "status": "success",
                    "content": [*content, {"text": f"[answered from memory] [source: {detail.call_id}]"}]}
        last = None
        try:
            async for event in tool.stream(tool_use, invocation_state):
                last = event
            result = _tool_result_of(last) or {"status": "error", "content": [{"text": "no result"}]}
        except Exception:  # the tool's own failure is a failed call, not a crash of the run
            result = {"status": "error", "content": [{"text": "the tool call failed"}]}
        status = "success" if result.get("status") == "success" else "error"
        content, seen, truncated = cap_result(result, ledger.budget.max_result_chars)
        ledger.finish(detail, status, seen, truncated)
        return {"toolUseId": tool_use_id, "status": status,
                "content": [*content, {"text": f"[source: {detail.call_id}]"}]}

    return PythonAgentTool(tool.tool_name, tool.tool_spec, call)


def _refusal(tool_use_id: str, reason: str) -> dict:
    return {"toolUseId": tool_use_id, "status": "error", "content": [{"text": f"Refused: {reason}."}]}


# ---------------------------------------------------------------------- turns
class GuardedModel(Model):
    """Wraps any Strands model: after a cancel or past the deadline, the loop ends without calling it."""

    def __init__(self, inner: Model, *, cancel: threading.Event | None = None, deadline: float | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.inner, self.cancel, self.deadline, self.clock = inner, cancel, deadline, clock
        self.turns = 0
        self.stopped: str | None = None  # "step_limit" | "cancelled" | "deadline_exceeded"
        self.config = getattr(inner, "config", {})

    def update_config(self, **model_config: Any) -> None:
        self.inner.update_config(**model_config)

    def get_config(self) -> Any:
        return self.inner.get_config()

    def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        return self.inner.structured_output(output_model, prompt, system_prompt=system_prompt, **kwargs)

    def _halt(self) -> str | None:
        if self.cancel is not None and self.cancel.is_set():
            return "cancelled"
        if self.deadline is not None and self.clock() >= self.deadline:
            return "deadline_exceeded"
        return None

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs) -> AsyncIterable[dict]:
        self.turns += 1
        if halt := self._halt():
            self.stopped = halt
            async for event in _fixed_reply(CANCELLED):
                yield event
            return
        async for event in self.inner.stream(messages, tool_specs, system_prompt, **kwargs):
            yield event


class StepLimitedModel(GuardedModel):
    """Also counts turns: at the limit the model gets one wrap-up turn with tools closed.

    A call after the wrap-up never reaches the model: it ends the loop with a fixed
    message, so a run always terminates.
    """

    def __init__(self, inner: Model, ledger: ToolLedger, **kwargs: Any):
        super().__init__(inner, **kwargs)
        self.ledger = ledger
        self.wrapped_up = False

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs) -> AsyncIterable[dict]:
        if self.wrapped_up and not self._halt():
            self.turns += 1
            async for event in _fixed_reply(STOPPED):
                yield event
            return
        if not self._halt() and (self.turns + 1 > self.ledger.budget.max_turns or self.ledger.exhausted):
            self.wrapped_up, self.stopped, self.ledger.closed = True, "step_limit", True
            messages = with_wrap_up(messages)
        async for event in super().stream(messages, tool_specs, system_prompt, **kwargs):
            yield event


def with_wrap_up(messages: list[dict]) -> list[dict]:
    """Add the wrap-up instruction to the last user message (a new message would break turn order)."""
    if messages and messages[-1].get("role") == "user":
        last = messages[-1]
        return [*messages[:-1], {**last, "content": [*last.get("content", []), {"text": WRAP_UP}]}]
    return [*messages, {"role": "user", "content": [{"text": WRAP_UP}]}]


async def _fixed_reply(text: str) -> AsyncIterable[dict]:
    yield {"messageStart": {"role": "assistant"}}
    yield {"contentBlockStart": {"start": {}}}
    yield {"contentBlockDelta": {"delta": {"text": text}}}
    yield {"contentBlockStop": {}}
    yield {"messageStop": {"stopReason": "end_turn"}}
    yield {"metadata": {"usage": {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}, "metrics": {"latencyMs": 0}}}


# ------------------------------------------------------------------ verifying
_SPACE = re.compile(r"\s+")
_NUMBER = re.compile(r"[-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[-+]?\d+(?:\.\d+)?")
_NUMERIC_VALUE = re.compile(r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


def normalize(text: str) -> str:
    return _SPACE.sub(" ", str(text)).strip().casefold()


def as_number(value: str) -> Decimal | None:
    """``"$1,234.50"`` and ``"1234.5"`` are the same number; ``"ORD-1001"`` is not a number."""
    stripped = normalize(value).strip("$€£ ").removesuffix(" usd").removesuffix(" eur").strip()
    if not _NUMERIC_VALUE.fullmatch(stripped):
        return None
    try:
        return Decimal(stripped.replace(",", "")).normalize()
    except InvalidOperation:
        return None


def appears_in(value: str, seen: str) -> bool:
    """Does the value appear in the tool result? Numbers compare by value, text as whole words."""
    value = normalize(value)
    if not value:
        return False
    number = as_number(value)
    if number is not None:
        for token in _NUMBER.findall(seen):
            try:
                if Decimal(token.replace(",", "")).normalize() == number:
                    return True
            except InvalidOperation:
                continue
        return False
    pattern = r"(?<![0-9a-z])" + re.escape(value) + r"(?![0-9a-z])"
    return re.search(pattern, normalize(seen)) is not None


def check_fact(fact: Fact, ledger: ToolLedger) -> Fact:
    call = ledger.lookup(fact.source)
    if call is None:
        problem = "unknown_source"
    elif call.status != "success":
        problem = "source_failed"
    elif not appears_in(fact.value, call.seen):
        problem = "value_not_found"
    else:
        return fact.model_copy(update={"verified": True, "problem": None,
                                       "source": call.call_id})
    return fact.model_copy(update={"verified": False, "problem": problem})


def parse_draft(text: str) -> dict | None:
    """The model's final JSON object, if it wrote one (it may be wrapped in prose or a code fence)."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        draft = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return draft if isinstance(draft, dict) else None


def verify(text: str, ledger: ToolLedger, *, stopped: str | None = None) -> StructuredAnswer:
    """Turn the model's final text into a structured answer whose facts and confidence code has checked."""
    draft = parse_draft(text)
    gaps: list[str] = []
    if stopped == "step_limit":
        gaps.append("stopped at the step limit; the answer may be incomplete")
    elif stopped in ("cancelled", "deadline_exceeded"):
        gaps.append("the task was stopped before it finished")
    if draft is None:
        return StructuredAnswer(answer=(text.strip() or "No answer.")[:8000], confidence="low",
                                gaps=[*gaps, "the agent did not return a structured answer"],
                                truncated=ledger.truncated or stopped is not None)
    facts: list[Fact] = []
    for raw in draft.get("facts") or []:
        try:
            fact = Fact.model_validate({**raw, "verified": False, "problem": None})  # the model can't vouch
        except (ValidationError, TypeError):
            gaps.append("a fact was not in the required form and was dropped")
            continue
        facts.append(check_fact(fact, ledger))
    gaps += [str(g)[:500] for g in (draft.get("gaps") or []) if str(g).strip()][:20]
    claimed = draft.get("confidence") if draft.get("confidence") in RANK else "medium"
    ceilings = [claimed]
    if not any(f.verified for f in facts) or any(not f.verified for f in facts):
        ceilings.append("low")  # an answer is only as good as its weakest fact, and needs one
    if ledger.truncated or stopped is not None or gaps:
        ceilings.append("medium")
    return StructuredAnswer(answer=str(draft.get("answer") or "").strip()[:8000] or "No answer.", facts=facts,
                            confidence=lowest(*ceilings), gaps=gaps,
                            truncated=ledger.truncated or stopped is not None)


# ------------------------------------------------------------------------ run
@dataclass
class GroundedRun:
    answer: StructuredAnswer
    reply: str
    ledger: ToolLedger
    turns: int
    stopped: str | None


def run_grounded(prompt: str, tools: list[AgentTool], *, model: Model, system_prompt: str,
                 budget: Budget | None = None, cancel: threading.Event | None = None,
                 deadline: float | None = None) -> GroundedRun:
    """One bounded specialist run: budgeted tools, a turn limit, then the answer checked in code."""
    from strands import Agent

    ledger = ToolLedger(budget or Budget())
    limited = StepLimitedModel(model, ledger, cancel=cancel, deadline=deadline)
    agent = Agent(model=limited, tools=[budgeted(t, ledger, cancel) for t in tools],
                  system_prompt=f"{system_prompt}\n\n{ANSWER_INSTRUCTION}", callback_handler=None)
    reply = str(agent(prompt)).strip()
    return GroundedRun(verify(reply, ledger, stopped=limited.stopped), reply, ledger, limited.turns, limited.stopped)
