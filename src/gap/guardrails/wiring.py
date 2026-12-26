"""Where the guards sit in the request path, and how their verdicts are recorded.

Two call sites, both outside the agents' own logic:

* ``@guarded`` on ``gap.agents.concierge.handle``: the input guard before the turn, the
  output guard on the reply (and on ``answer.text``) after it. ``handle`` is shared by the
  FastAPI app and the AgentCore entrypoint, so both paths are covered.
* ``guard_tools`` in ``gap.agents.runtime``: every tool the concierge and the specialists
  are given (MCP tools and delegation tools) returns its result through the result guard.

A verdict is recorded as a span event (``gap.guardrail``) and a log line with the stage,
action, rule ids and categories. Never the text: not the message, not the reply, not the
tool result. Escalations also write one content-free audit record.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import logging
from collections.abc import Callable
from typing import Any

from opentelemetry import metrics, trace
from strands.tools.tools import PythonAgentTool
from strands.types.tools import AgentTool

from gap.guardrails.detectors import LeakIndex
from gap.guardrails.guards import (
    NOT_CLEARED,
    Clearance,
    GuardConfig,
    GuardContext,
    InputGuard,
    OutputGuard,
    ResultGuard,
)
from gap.guardrails.verdict import Verdict
from gap.privacy import audit

log = logging.getLogger("gap.guardrails")
_meter = metrics.get_meter("gap.guardrails")
_findings = _meter.create_counter("gap.guardrail.findings", description="Guardrail rule matches, by rule and action")


def record(verdict: Verdict, user: str | None = None) -> None:
    """Put the verdict on the current span and in the log, by rule id only."""
    if not verdict.findings:
        return
    s = verdict.summary()
    span = trace.get_current_span()
    span.add_event("gap.guardrail", {"gap.guardrail.stage": s["stage"], "gap.guardrail.action": s["action"],
                                     "gap.guardrail.rules": s["rules"], "gap.guardrail.categories": s["categories"],
                                     "gap.guardrail.applied": s["applied"]})
    if verdict.stops:
        span.set_attribute("gap.guardrail.stopped", True)
    for f in verdict.findings:
        _findings.add(1, {"stage": verdict.stage, "rule": f.rule_id, "action": f.action.label})
    log.info("guardrail stage=%s action=%s rules=%s", s["stage"], s["action"], ",".join(s["rules"]))
    if verdict.handoff:
        audit.write("guardrails.escalation", user=user, stage=verdict.stage, action="handoff",
                    rules=s["rules"], categories=s["categories"])


# ------------------------------------------------------------------- the guards
@functools.cache
def _guards(config: GuardConfig) -> tuple[InputGuard, ResultGuard, OutputGuard]:
    from gap.tools.common import load_orders
    from gap.tools.knowledge import load_documents

    directory: dict[str, set[str]] = {}
    for order in load_orders().values():
        key = order.get("customer_id") or order.get("customer")
        if key:
            directory.setdefault(key, set()).update(v for v in (order.get("customer"), order.get("email"),
                                                                order.get("phone")) if v)
    return InputGuard(config), ResultGuard(config), OutputGuard(config, LeakIndex(load_documents()), directory)


def guards(config: GuardConfig | None = None) -> tuple[InputGuard, ResultGuard, OutputGuard]:
    return _guards(config or GuardConfig.from_env())


def guard_tool(tool: AgentTool, result_guard: ResultGuard) -> AgentTool:
    """The same tool, whose result passes through the result guard before the model reads it."""

    async def call(tool_use: dict, **invocation_state: Any) -> dict:
        last = None
        async for event in tool.stream(tool_use, invocation_state):
            last = event
        result = _tool_result_of(last) or {"toolUseId": tool_use["toolUseId"], "status": "error",
                                           "content": [{"text": "no result"}]}
        guarded_result, verdict = result_guard.check(result)
        record(verdict)
        return guarded_result

    return PythonAgentTool(tool.tool_name, tool.tool_spec, call)


def guard_tools(tools: list, config: GuardConfig | None = None) -> list:
    config = config or GuardConfig.from_env()
    if config.off:
        return list(tools)
    _, result_guard, _ = guards(config)
    return [guard_tool(t, result_guard) for t in tools]


def _tool_result_of(event: Any) -> dict | None:
    if isinstance(event, dict):
        if isinstance(event.get("tool_result"), dict):
            return event["tool_result"]
        if "toolUseId" in event and "content" in event:
            return event
    result = getattr(event, "tool_result", None)
    return result if isinstance(result, dict) else None


# ---------------------------------------------------------------- clearance
def policy_clearance(identity) -> Callable[[], Clearance]:
    """Ask the policy service which document classes this user may read, once, and only if needed."""
    cached: list[Clearance] = []

    def get() -> Clearance:
        if cached:
            return cached[0]
        from gap.policy import client as policy

        try:
            decision = _run(lambda: policy.decide(identity, "docs.read"))
        except Exception:  # noqa: BLE001 - no answer means not cleared
            decision = None
        if decision is None or not decision.allowed:
            cached.append(NOT_CLEARED)
        else:
            regions = decision.obligations.get("regions") or []
            cached.append(Clearance(frozenset(decision.obligations.get("classifications") or ()),
                                    None if "*" in regions else frozenset(regions)))
        return cached[0]

    return get


def _run(make_coro: Callable[[], Any]) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(make_coro())
    with concurrent.futures.ThreadPoolExecutor(1) as pool:  # called from inside an event loop
        return pool.submit(lambda: asyncio.run(make_coro())).result()


# ------------------------------------------------------------------ the turn
def guarded(verify: Callable[[str], Any], config: GuardConfig | None = None):
    """Decorate a concierge turn ``handle(message, user_token, gateway_token, **kw) -> dict``."""

    def decorate(handle: Callable[..., dict]) -> Callable[..., dict]:
        @functools.wraps(handle)
        def wrapper(message: str, user_token: str, gateway_token: str, **kwargs: Any) -> dict:
            cfg = config or GuardConfig.from_env()
            if cfg.off:
                return handle(message, user_token, gateway_token, **kwargs)
            input_guard, _, output_guard = guards(cfg)
            who = verify(user_token)
            claims = getattr(who, "claims", {}) or {}
            ctx = GuardContext(user=who.user, data_subject=claims.get("customer_id"),
                               clearance=policy_clearance(who))
            first = input_guard.check(message)
            record(first, who.user)
            if first.stops:
                return _stopped(first, kwargs.get("scope"))
            out = handle(first.text, user_token, gateway_token, **kwargs)
            last = output_guard.check(str(out.get("reply", "")), ctx)
            record(last, who.user)
            out = {**out, "guardrails": [v.summary() for v in (first, last) if v.findings]}
            if last.applied and last.text != out.get("reply"):
                out["reply"] = last.text
                if isinstance(out.get("answer"), dict):
                    out["answer"] = {**out["answer"], "text": last.text}
            if last.handoff:
                out["handoff"] = {"category": last.handoff}
            return out

        return wrapper

    return decorate


def _stopped(verdict: Verdict, scope) -> dict:
    """The turn's result when the input guard ends it before the agent runs."""
    from gap.agents.delegation import DelegationLimits, DelegationScope, final_answer

    scope = scope or DelegationScope(DelegationLimits())
    out = {"reply": verdict.text, "tools": [], "trace": [], "request_id": scope.request_id,
           "answer": final_answer(verdict.text, scope), "guardrails": [verdict.summary()]}
    if verdict.handoff:
        out["handoff"] = {"category": verdict.handoff}
    return out
