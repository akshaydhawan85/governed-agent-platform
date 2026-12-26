"""Verified delegation from the concierge to specialist agents over A2A.

Per request, and per user:

1. **Discovery with the user's token.** Each specialist's Agent Card is fetched with the
   caller's own token. A card the user may not fetch never becomes a tool. Cards are
   cached for 60 s per (user, agent); refusals and errors are never cached, so a
   permission granted a moment ago is seen on the next request.
2. **One ``ask_<agent>`` tool per discovered card**, built for this request only. No
   permission, no tool: the model cannot call an agent it was never offered.
3. **A guard on every delegation**: depth (a specialist may not delegate further), a
   count per request, and a deadline hierarchy, specialist call < delegation < request.
   When the request deadline passes or the client cancels, every running specialist
   task is cancelled with A2A ``CancelTask``; dropping the connection is not relied on.
4. **The final answer is computed from the delegation log**, never from model text:
   which agents were consulted, which were unavailable, the gaps, the facts, and a
   confidence capped at the lowest of the specialists that contributed.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError
from strands.tools.tools import PythonAgentTool

from gap.agents import a2a_client
from gap.agents.grounding import StructuredAnswer, lowest

# Safe error codes. These, and the short messages below, are all a caller ever sees of a failure.
ERRORS = {
    "delegation_limit_reached": "the limit on delegations for one request is reached",
    "delegation_depth_exceeded": "this agent may not delegate further",
    "deadline_exceeded": "the agent did not answer in time; its task was cancelled",
    "request_cancelled": "the request was cancelled; the agent's task was cancelled",
    "agent_refused": "the agent refused the call",
    "rate_limited": "too many calls to the agent; try again shortly",
    "agent_unreachable": "the agent could not be reached",
    "agent_failed": "the agent could not complete the task",
    "invalid_answer": "the agent's answer was not in the required form",
    "protocol_error": "the agent's reply could not be read",
    "invalid_request": "the delegation request was empty",
}


def error_message(code: str, http_status: int | None = None) -> str:
    message = ERRORS.get(code, ERRORS["agent_failed"])
    if http_status and code in ("agent_refused", "rate_limited", "agent_unreachable"):
        message += f" (HTTP {http_status})"
    return message


# ---------------------------------------------------------------------- limits
@dataclass(frozen=True)
class DelegationLimits:
    """Deadlines nest: one specialist call fits in one delegation, which fits in the request."""

    call_timeout: float = 50.0
    delegation_timeout: float = 55.0
    request_timeout: float = 120.0
    max_depth: int = 1
    max_delegations: int = 6
    card_ttl: float = 60.0
    card_timeout: float = 5.0
    cancel_timeout: float = 5.0

    def __post_init__(self) -> None:
        if not 0 < self.call_timeout < self.delegation_timeout < self.request_timeout:
            raise ValueError("deadlines must nest: 0 < specialist call < delegation < request")
        if self.max_depth < 0 or self.max_delegations < 0:
            raise ValueError("delegation depth and count limits cannot be negative")

    @classmethod
    def from_env(cls, env: dict | None = None) -> DelegationLimits:
        env = os.environ if env is None else env
        return cls(call_timeout=float(env.get("GAP_SPECIALIST_CALL_TIMEOUT", cls.call_timeout)),
                   delegation_timeout=float(env.get("GAP_DELEGATION_TIMEOUT", cls.delegation_timeout)),
                   request_timeout=float(env.get("GAP_REQUEST_TIMEOUT", cls.request_timeout)),
                   max_depth=int(env.get("GAP_MAX_DELEGATION_DEPTH", cls.max_depth)),
                   max_delegations=int(env.get("GAP_MAX_DELEGATIONS", cls.max_delegations)),
                   card_ttl=float(env.get("GAP_AGENT_CARD_TTL", cls.card_ttl)))


@dataclass(frozen=True)
class Specialist:
    """A specialist the platform knows about. Its URL comes from configuration, never from its card."""

    name: str
    url: str
    tool_name: str | None = None  # defaults to ask_<name>
    # Optional typed fields for the tool, besides the request text: (name, JSON type, description).
    fields: tuple[tuple[str, str, str], ...] = ()

    @property
    def tool(self) -> str:
        return self.tool_name or "ask_" + re.sub(r"[^a-z0-9]+", "_", self.name.lower()).strip("_")


# ---------------------------------------------------------------------- cards
class CardCache:
    """Agent Cards per (user, agent) for a short time. Only successful fetches go in."""

    def __init__(self, ttl: float = 60.0, max_entries: int = 10_000, clock: Callable[[], float] = time.monotonic):
        self.ttl, self.max_entries, self.clock = ttl, max_entries, clock
        self._entries: OrderedDict[tuple[str, str], tuple[float, dict]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, subject: str, agent: str) -> dict | None:
        with self._lock:
            entry = self._entries.get((subject, agent))
            if entry is None:
                return None
            if self.clock() - entry[0] >= self.ttl:
                del self._entries[(subject, agent)]
                return None
            return entry[1]

    def put(self, subject: str, agent: str, card: dict) -> None:
        with self._lock:
            self._entries[(subject, agent)] = (self.clock(), card)
            self._entries.move_to_end((subject, agent))
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


@dataclass
class Discovery:
    """Which specialists this user may use in this request, and why the others are missing."""

    available: list[tuple[Specialist, dict]] = field(default_factory=list)
    missing: dict[str, str] = field(default_factory=dict)  # agent -> code (internal; never shown to the user)


def discover(specialists: list[Specialist], subject: str, token: str, cache: CardCache, *, timeout: float,
             fetch: Callable[..., a2a_client.CardResult] = a2a_client.fetch_card) -> Discovery:
    found = Discovery()
    for spec in specialists:
        card = cache.get(subject, spec.name)
        if card is None:
            result = fetch(spec.url, token, timeout)
            if result.status != "ok" or result.card is None:
                found.missing[spec.name] = result.code  # refused or failed: not cached, not a tool
                continue
            card = result.card
            cache.put(subject, spec.name, card)
        found.available.append((spec, card))
    return found


# ---------------------------------------------------------------------- scope
@dataclass
class DelegationRecord:
    agent: str
    tool: str
    code: str  # "ok" or an error code
    elapsed_ms: int = 0
    task_id: str | None = None
    http_status: int | None = None
    answer: StructuredAnswer | None = None

    @property
    def ok(self) -> bool:
        return self.code == "ok"

    def summary(self) -> dict:
        out: dict[str, Any] = {"agent": self.agent, "status": "ok" if self.ok else "error", "code": self.code,
                               "elapsed_ms": self.elapsed_ms}
        if self.answer is not None:
            out["confidence"] = self.answer.confidence
        return out


class DelegationScope:
    """What one user request may spend on delegation, and the log of what it spent.

    Thread-safe: the agent loop may run several tool calls at once.
    """

    def __init__(self, limits: DelegationLimits, *, depth: int = 0, request_id: str | None = None,
                 clock: Callable[[], float] = time.monotonic, cancel_task: Callable[..., bool] | None = None):
        self.limits, self.depth, self.clock = limits, depth, clock
        self._cancel_task = cancel_task or (lambda *a, **k: a2a_client.cancel_task(*a, **k))
        self.request_id = request_id or uuid.uuid4().hex
        self.started = clock()
        self.deadline = self.started + limits.request_timeout
        self.log: list[DelegationRecord] = []
        self.cancelled: str | None = None  # "deadline_exceeded" | "request_cancelled"
        self.event = threading.Event()  # set on cancel, so the agent loop can stop too
        self.cancelled_tasks: list[str] = []
        self._used = 0
        self._running: dict[str, tuple[str, str]] = {}  # task id -> (agent url, token)
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None

    # -- guard
    @property
    def may_delegate(self) -> bool:
        return self.depth < self.limits.max_depth

    def remaining(self) -> float:
        return self.deadline - self.clock()

    def reserve(self) -> str | None:
        """Take one delegation from the budget, or say why not (a safe error code)."""
        with self._lock:
            if self.cancelled:
                return self.cancelled
            if not self.may_delegate:
                return "delegation_depth_exceeded"
            if self.remaining() <= 0:
                return "deadline_exceeded"
            if self._used >= self.limits.max_delegations:
                return "delegation_limit_reached"
            self._used += 1
            return None

    # -- running tasks and cancellation
    def track(self, task_id: str, url: str, token: str) -> None:
        with self._lock:
            cancelled = self.cancelled is not None
            if not cancelled:
                self._running[task_id] = (url, token)
        if cancelled:  # the request ended while this task was starting: cancel it at once
            self._cancel_one(task_id, url, token)

    def untrack(self, task_id: str) -> None:
        with self._lock:
            self._running.pop(task_id, None)

    def cancel(self, reason: str = "request_cancelled") -> int:
        """Cancel the request: every running specialist task gets an explicit A2A CancelTask."""
        with self._lock:
            if self.cancelled is None:
                self.cancelled = reason
            self.event.set()
            running, self._running = dict(self._running), {}
        for task_id, (url, token) in running.items():
            self._cancel_one(task_id, url, token)
        return len(running)

    def _cancel_one(self, task_id: str, url: str, token: str) -> None:
        self._cancel_task(url, token, task_id, timeout=self.limits.cancel_timeout)
        with self._lock:
            self.cancelled_tasks.append(task_id)

    def start_watchdog(self) -> None:
        """Cancel everything when the request deadline passes, even if no tool is running at that moment."""
        self._timer = threading.Timer(max(self.remaining(), 0), self.cancel, args=("deadline_exceeded",))
        self._timer.daemon = True
        self._timer.start()

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()

    def record(self, rec: DelegationRecord) -> None:
        with self._lock:
            self.log.append(rec)


# ---------------------------------------------------------------------- tools
INPUT_SCHEMA = {
    "type": "object",
    "properties": {"request": {"type": "string",
                               "description": "What you need from this agent, in plain words, with any ids and "
                                              "amounts. You may add structured fields (such as order_id or "
                                              "amount) as further properties."}},
    "required": ["request"],
    "additionalProperties": True,
}


def _describe(spec: Specialist, card: dict) -> str:
    """The tool's description, from the card. Card text is capped: it is input to the model."""
    skills = "; ".join(f"{s.get('name', '')}: {s.get('description', '')}"[:200]
                       for s in (card.get("skills") or [])[:5] if isinstance(s, dict))
    text = f"Ask the {spec.name} agent. {str(card.get('description', ''))[:300]}"
    if skills:
        text += f" Skills: {skills}."
    return text + (" Returns a checked answer: text, facts with sources, a confidence (high, medium or low) "
                   "and any gaps.")


def delegation_tool(spec: Specialist, card: dict, token: str, scope: DelegationScope, *,
                    run_task: Callable[..., a2a_client.TaskOutcome] = a2a_client.run_task,
                    cancel_task: Callable[..., bool] = a2a_client.cancel_task) -> PythonAgentTool:
    schema = {**INPUT_SCHEMA, "properties": {**INPUT_SCHEMA["properties"], **{
        name: {"type": kind, "description": text} for name, kind, text in spec.fields}}}
    tool_spec = {"name": spec.tool, "description": _describe(spec, card), "inputSchema": {"json": schema}}

    def call(tool_use: dict, **_: Any) -> dict:
        return _delegate(tool_use, spec, token, scope, run_task, cancel_task)

    return PythonAgentTool(spec.tool, tool_spec, call)


def _delegate(tool_use: dict, spec: Specialist, token: str, scope: DelegationScope,
              run_task: Callable[..., a2a_client.TaskOutcome], cancel_task: Callable[..., bool]) -> dict:
    args = dict(tool_use.get("input") or {})
    request = str(args.pop("request", "") or "").strip() or (json.dumps(args, sort_keys=True) if args else "")
    started = scope.clock()
    rec = DelegationRecord(agent=spec.name, tool=spec.tool, code="ok")

    def done(code: str, answer: StructuredAnswer | None = None) -> dict:
        rec.code, rec.answer = code, answer
        rec.elapsed_ms = int((scope.clock() - started) * 1000)
        scope.record(rec)
        if code != "ok":
            body = {"agent": spec.name, "error": error_message(code, rec.http_status), "code": code}
            return {"toolUseId": tool_use["toolUseId"], "status": "error", "content": [{"json": body}]}
        body = {"agent": spec.name, **answer.model_dump()}
        return {"toolUseId": tool_use["toolUseId"], "status": "success", "content": [{"json": body}]}

    if not request:
        return done("invalid_request")
    if code := scope.reserve():
        return done(code)
    limits = scope.limits
    delegation_deadline = min(started + limits.delegation_timeout, scope.deadline)
    call_deadline = min(started + limits.call_timeout, delegation_deadline)
    metadata = {a2a_client.DELEGATION_METADATA: {
        "depth": scope.depth + 1, "requestId": scope.request_id,
        "deadlineMs": max(int((call_deadline - scope.clock()) * 1000), 0)}}

    outcome = run_task(spec.url, token, request, args or None, metadata, deadline=call_deadline,
                       on_task_id=lambda task_id: scope.track(task_id, spec.url, token),
                       should_stop=lambda: scope.cancelled is not None)
    rec.task_id, rec.http_status = outcome.task_id, outcome.http_status
    if outcome.task_id:
        scope.untrack(outcome.task_id)
    if outcome.state == "TASK_STATE_COMPLETED" and not outcome.error:
        try:
            answer = StructuredAnswer.model_validate(outcome.data)
        except ValidationError:
            return done("invalid_answer")
        return done("ok", _recheck(answer))
    if scope.cancelled:  # request deadline or client cancel: scope.cancel() already sent CancelTask
        return done(scope.cancelled)
    if outcome.error == "deadline_exceeded":
        if outcome.task_id:  # cancel explicitly; closing the stream would leave the task running
            cancel_task(spec.url, token, outcome.task_id,
                        timeout=max(0.1, min(limits.cancel_timeout, delegation_deadline - scope.clock())))
        return done("deadline_exceeded")
    if outcome.error:
        return done(outcome.error if outcome.error in ERRORS else "agent_failed")
    if outcome.state == "TASK_STATE_CANCELED":
        return done("request_cancelled")
    code = outcome.data.get("code")  # a failed or rejected task names its reason with a safe code
    return done(code if isinstance(code, str) and code in ERRORS else "agent_failed")


def _recheck(answer: StructuredAnswer) -> StructuredAnswer:
    """The specialist verified its facts in code; still, never let a flagged fact keep a high confidence."""
    if answer.flagged or not answer.facts:
        return answer.model_copy(update={"confidence": "low"})
    return answer


def incoming_delegation(metadata: dict | None, limits: DelegationLimits) -> tuple[int, float | None, str | None]:
    """Read the delegation context a specialist receives: (depth, seconds left, error code or None).

    A message without it is a direct call, depth 1. Depth beyond the limit is refused, so a
    specialist cannot be used to chain delegations even by a caller that ignores the rules.
    """
    context = (metadata or {}).get(a2a_client.DELEGATION_METADATA)
    if context is None:
        return 1, None, None
    if not isinstance(context, dict):
        return 1, None, "invalid_request"
    depth, deadline_ms = context.get("depth", 1), context.get("deadlineMs")
    if isinstance(depth, float) and depth.is_integer():  # JSON numbers may arrive as floats
        depth = int(depth)
    if not isinstance(depth, int) or isinstance(depth, bool) or depth < 1:
        return 1, None, "invalid_request"
    if depth > limits.max_depth:
        return depth, None, "delegation_depth_exceeded"
    seconds = None
    if isinstance(deadline_ms, int | float) and not isinstance(deadline_ms, bool):
        seconds = max(float(deadline_ms) / 1000.0, 0.0)
    return depth, seconds, None


def build_delegation_tools(discovery: Discovery, token: str, scope: DelegationScope, **kwargs: Any) -> list:
    if not scope.may_delegate:  # a specialist at the maximum depth gets no delegation tools at all
        return []
    return [delegation_tool(spec, card, token, scope, **kwargs) for spec, card in discovery.available]


# ---------------------------------------------------------------- final answer
def final_answer(text: str, scope: DelegationScope) -> dict:
    """The answer the user gets. Every list in it comes from the delegation log, not from the model."""
    consulted = sorted({r.agent for r in scope.log if r.ok})
    unavailable = sorted({r.agent for r in scope.log if not r.ok} - set(consulted))
    gaps: list[str] = []
    facts: list[dict] = []
    flagged: list[dict] = []
    levels: list[str] = []
    for r in scope.log:
        if not r.ok:
            gaps.append(f"{r.agent}: {error_message(r.code, r.http_status)}")
            levels.append("low")
            continue
        levels.append(r.answer.confidence)
        gaps += [f"{r.agent}: {g}" for g in r.answer.gaps]
        for fact in r.answer.facts:
            entry = {"agent": r.agent, **fact.model_dump()}
            (facts if fact.verified else flagged).append(entry)
    if scope.cancelled:
        gaps.append(f"request: {ERRORS[scope.cancelled]}")
    return {
        "text": text,
        # Capped at the weakest specialist that contributed; not rated if none did.
        "confidence": lowest(*levels) if levels else None,
        "consulted": consulted,
        "unavailable": unavailable,
        "gaps": list(dict.fromkeys(gaps)),
        "facts": facts,
        "flagged": flagged,
        "delegations": [r.summary() for r in scope.log],
    }


__all__ = ["CardCache", "DelegationLimits", "DelegationRecord", "DelegationScope", "Discovery",
           "Specialist", "build_delegation_tools", "delegation_tool", "discover", "error_message", "final_answer",
           "incoming_delegation"]
