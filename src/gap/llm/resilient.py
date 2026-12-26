"""A Strands model that keeps an agent's model calls inside a breaker and a budget.

* Each model has a circuit breaker (shared by every turn in the process).
* When the primary's breaker is open, or the primary fails before its first event, the
  call goes to the secondary model **only if** ``gap.evalgate.parity.fallback_allowed``
  says the secondary passed the release gate for this exact agent version. Otherwise the
  call fails with :class:`ModelUnavailable`: an agent never silently runs on a model that
  was not evaluated for it.
* A failure after the first event is not retried on the other model: part of the answer
  has already been streamed, and a second model would start a different one.
* Every call is charged to the tenant's daily token budget. With the budget spent, the
  turn ends with a fixed reply instead of a model call.
* Metrics: tokens, cost (for models with a price), requests, failovers, breaker state.
  Span attributes on the current span carry the same facts. Never message content.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import AsyncIterable, Callable
from dataclasses import dataclass
from typing import Any

from opentelemetry import metrics, trace
from strands.models.model import Model
from strands.types.exceptions import ContextWindowOverflowException, MaxTokensReachedException

from gap.evalgate import parity
from gap.llm.breaker import BreakerConfig, CircuitBreaker, State
from gap.llm.budget import BudgetExceeded, TokenBudget

BUDGET_REPLY = ("This service has reached its usage limit for today, so I can't answer right now. "
                "A member of the support team can help in the meantime.")
# The caller's problem, not the model's: these neither trip the breaker nor fail over.
NOT_MODEL_FAULTS = (ContextWindowOverflowException, MaxTokensReachedException)

_meter = metrics.get_meter("gap.llm")
TOKENS = _meter.create_counter("gap.llm.tokens", unit="{token}", description="Model tokens, by model and direction")
COST = _meter.create_counter("gap.llm.cost", unit="USD", description="Model cost, for models with a configured price")
REQUESTS = _meter.create_counter("gap.llm.requests", description="Model calls, by model and outcome")
FAILOVERS = _meter.create_counter("gap.llm.failovers", description="Calls sent to the secondary model")
BREAKER_STATE = _meter.create_gauge("gap.llm.breaker.state", description="0 closed, 1 half-open, 2 open")
BUDGET_USED = _meter.create_gauge("gap.llm.budget.used", unit="{token}", description="Tokens used today, by tenant")


class ModelUnavailable(RuntimeError):
    """The primary model is unavailable and the secondary may not be used for this agent version."""


@dataclass(frozen=True)
class Price:
    input_per_mtok: float
    output_per_mtok: float

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_per_mtok + output_tokens * self.output_per_mtok) / 1_000_000


def prices_from_env() -> dict[str, Price]:
    """``GAP_LLM_PRICES='{"model-id": {"input": 3.0, "output": 15.0}}'`` (USD per million tokens).

    No prices are built in: list prices change, so cost is reported only for models given one.
    """
    try:
        raw = json.loads(os.environ.get("GAP_LLM_PRICES", "{}"))
        return {m: Price(float(p["input"]), float(p["output"])) for m, p in raw.items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        return {}


# ------------------------------------------------------- shared per process
_breakers: dict[str, CircuitBreaker] = {}
_breakers_lock = threading.Lock()
_budget: list[TokenBudget] = []


def _breaker_changed(name: str, old: State, new: State, why: str) -> None:
    BREAKER_STATE.set(new.code, {"model": name})


def breaker_for(model_id: str, config: BreakerConfig | None = None) -> CircuitBreaker:
    with _breakers_lock:
        if model_id not in _breakers:
            _breakers[model_id] = CircuitBreaker(model_id, config, on_change=_breaker_changed)
            BREAKER_STATE.set(0, {"model": model_id})
        return _breakers[model_id]


def shared_budget() -> TokenBudget:
    with _breakers_lock:
        if not _budget:
            _budget.append(TokenBudget())
        return _budget[0]


# ---------------------------------------------------------------- the model
@dataclass
class Leg:
    model: Model | Callable[[], Model]  # a factory is called on first use (a secondary may never be needed)
    model_id: str
    breaker: CircuitBreaker

    def get(self) -> Model:
        if not isinstance(self.model, Model):
            self.model = self.model()
        return self.model


class ResilientModel(Model):
    def __init__(self, primary: Model, secondary: Model | Callable[[], Model] | None, *, agent: str, version: str,
                 primary_id: str,
                 secondary_id: str | None = None, tenant: str = "default", budget: TokenBudget | None = None,
                 breakers: tuple[CircuitBreaker, CircuitBreaker | None] | None = None,
                 fallback_allowed: Callable[[str, str], bool] = parity.fallback_allowed,
                 prices: dict[str, Price] | None = None, clock: Callable[[], float] = time.monotonic):
        b_primary, b_secondary = breakers or (breaker_for(primary_id),
                                              breaker_for(secondary_id) if secondary_id else None)
        self.primary = Leg(primary, primary_id, b_primary)
        self.secondary = Leg(secondary, secondary_id or "secondary", b_secondary or breaker_for(
            secondary_id or "secondary")) if secondary is not None else None
        self.agent, self.version, self.tenant = agent, version, tenant
        self.budget = budget or shared_budget()
        self.fallback_allowed = fallback_allowed
        self.prices = prices if prices is not None else prices_from_env()
        self.clock = clock
        self.config = getattr(primary, "config", {})
        self.last: dict[str, Any] = {}  # what the last call did: model, failover, tokens, outcome

    # -- Model interface
    def update_config(self, **model_config: Any) -> None:
        self.primary.model.update_config(**model_config)

    def get_config(self) -> Any:
        return self.primary.model.get_config()

    def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        return self.primary.model.structured_output(output_model, prompt, system_prompt=system_prompt, **kwargs)

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs) -> AsyncIterable[dict]:
        span = trace.get_current_span()
        span.set_attribute("gap.llm.agent", self.agent)
        span.set_attribute("gap.llm.tenant", self.tenant)
        try:
            self.budget.check(self.tenant)
        except BudgetExceeded:
            self.last = {"outcome": "budget_exhausted", "model": None, "failover": False}
            span.set_attribute("gap.llm.outcome", "budget_exhausted")
            REQUESTS.add(1, {"model": "none", "outcome": "budget_exhausted", "agent": self.agent})
            async for event in _fixed_reply(BUDGET_REPLY):
                yield event
            return

        leg, cause = self.primary, None
        if self.primary.breaker.allow():
            started, first = self.clock(), True
            try:
                async for event in self._metered(leg, self.primary.model.stream(messages, tool_specs, system_prompt,
                                                                                **kwargs), span, failover=False):
                    first = False
                    yield event
                self.primary.breaker.record(True, self.clock() - started)
                return
            except NOT_MODEL_FAULTS:
                raise
            except Exception as err:  # noqa: BLE001 - any provider failure counts against the breaker
                self.primary.breaker.record(False, self.clock() - started)
                REQUESTS.add(1, {"model": leg.model_id, "outcome": "error", "agent": self.agent})
                if not first:
                    raise
                cause = err
        _state(span, self.primary, "primary")

        allowed = self.secondary is not None and self.fallback_allowed(self.agent, self.version)
        span.set_attribute("gap.llm.fallback_allowed", allowed)
        if not allowed or not self.secondary.breaker.allow():
            why = ("no passing parity record for this agent version" if not allowed
                   else "the secondary model's circuit is open too")
            self.last = {"outcome": "unavailable", "model": None, "failover": False}
            span.set_attribute("gap.llm.outcome", "unavailable")
            raise ModelUnavailable(f"{self.agent} {self.version}: primary model unavailable "
                                   f"({self.primary.breaker.state.value}); {why}") from cause
        leg = self.secondary
        FAILOVERS.add(1, {"agent": self.agent, "from": self.primary.model_id, "to": leg.model_id})
        started = self.clock()
        try:
            async for event in self._metered(leg, leg.get().stream(messages, tool_specs, system_prompt, **kwargs),
                                             span, failover=True):
                yield event
            leg.breaker.record(True, self.clock() - started)
        except NOT_MODEL_FAULTS:
            raise
        except Exception:
            leg.breaker.record(False, self.clock() - started)
            REQUESTS.add(1, {"model": leg.model_id, "outcome": "error", "agent": self.agent})
            raise

    async def _metered(self, leg: Leg, events: AsyncIterable[dict], span, *, failover: bool) -> AsyncIterable[dict]:
        span.set_attribute("gap.llm.model", leg.model_id)
        span.set_attribute("gap.llm.failover", failover)
        _state(span, leg, "secondary" if failover else "primary")
        usage: dict = {}
        async for event in events:
            if isinstance(event, dict) and isinstance(event.get("metadata"), dict):
                usage = event["metadata"].get("usage") or usage
            yield event
        input_tokens, output_tokens = int(usage.get("inputTokens", 0)), int(usage.get("outputTokens", 0))
        total = int(usage.get("totalTokens", input_tokens + output_tokens))
        attrs = {"model": leg.model_id, "agent": self.agent, "tenant": self.tenant}
        TOKENS.add(input_tokens, {**attrs, "direction": "input"})
        TOKENS.add(output_tokens, {**attrs, "direction": "output"})
        REQUESTS.add(1, {"model": leg.model_id, "outcome": "ok", "agent": self.agent})
        span.set_attribute("gap.llm.tokens.input", input_tokens)
        span.set_attribute("gap.llm.tokens.output", output_tokens)
        if price := self.prices.get(leg.model_id):
            cost = price.cost(input_tokens, output_tokens)
            COST.add(cost, attrs)
            span.set_attribute("gap.llm.cost_usd", round(cost, 6))
        self.budget.charge(self.tenant, total)
        BUDGET_USED.set(self.budget.used(self.tenant), {"tenant": self.tenant})
        span.set_attribute("gap.llm.outcome", "ok")
        self.last = {"outcome": "ok", "model": leg.model_id, "failover": failover, "tokens": total}


def _state(span, leg: Leg, role: str) -> None:
    span.set_attribute(f"gap.llm.breaker.{role}", leg.breaker.state.value)


async def _fixed_reply(text: str) -> AsyncIterable[dict]:
    yield {"messageStart": {"role": "assistant"}}
    yield {"contentBlockStart": {"start": {}}}
    yield {"contentBlockDelta": {"delta": {"text": text}}}
    yield {"contentBlockStop": {}}
    yield {"messageStop": {"stopReason": "end_turn"}}
    yield {"metadata": {"usage": {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}, "metrics": {"latencyMs": 0}}}


def for_agent(agent: str, primary: Model, secondary: Model | None = None, *, tenant: str = "default",
              **kwargs: Any) -> ResilientModel:
    """A resilient model for an agent listed in ``evals/agents.yaml`` (its version and model ids)."""
    config = parity.agent_configs().get(agent)
    if config is None:
        raise ValueError(f"{agent!r} is not listed in {parity.agents_file()}")
    return ResilientModel(primary, secondary, agent=agent, version=str(config["version"]),
                          primary_id=config["primary_model"], secondary_id=config.get("secondary_model"),
                          tenant=tenant, **kwargs)


def wrap(agent: str, primary: Model, *, primary_id: str, secondary: Model | Callable[[], Model] | None = None,
         secondary_id: str | None = None, tenant: str | None = None) -> Model:
    """What ``gap.agents.models.build_model(agent=...)`` returns: the agent's model, resilient.

    The version comes from ``evals/agents.yaml``; an agent not listed there has no version a
    parity record could match, so it never fails over. ``GAP_LLM_RESILIENCE=off`` returns
    the model unwrapped. The tenant is ``GAP_TENANT`` (default ``default``): one budget per
    deployment unless a caller passes its own.
    """
    if os.environ.get("GAP_LLM_RESILIENCE", "on").lower() == "off":
        return primary
    config = parity.agent_configs().get(agent) or {}
    return ResilientModel(primary, secondary, agent=agent, version=str(config.get("version", "unlisted")),
                          primary_id=primary_id, secondary_id=secondary_id if secondary is not None else None,
                          tenant=tenant or os.environ.get("GAP_TENANT", "default"))
