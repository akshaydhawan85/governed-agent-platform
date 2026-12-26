"""Model resilience: the breaker, failover gated by the parity record, the tenant budget, metrics."""

import asyncio
import json

import pytest
import yaml
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from strands import Agent
from strands.models.model import Model
from strands.types.exceptions import ContextWindowOverflowException

from gap.evalgate import parity
from gap.llm import BreakerConfig, BudgetExceeded, CircuitBreaker, ModelUnavailable, Price, State, TokenBudget
from gap.llm import resilient as rmod
from gap.llm.breaker import p95
from gap.llm.resilient import BUDGET_REPLY, ResilientModel, for_agent


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeModel(Model):
    """Replies with a fixed text, or fails as told: before its first event, or part way through."""

    def __init__(self, text="ok", tokens=(10, 5), fail=None):
        self.text, self.tokens, self.fail, self.calls = text, tokens, fail, 0
        self.config = {}

    def update_config(self, **kw):
        self.config.update(kw)

    def get_config(self):
        return self.config

    def structured_output(self, *a, **k):
        raise NotImplementedError

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self.calls += 1
        if self.fail == "before":
            raise ConnectionError("upstream 529")
        if self.fail == "overflow":
            raise ContextWindowOverflowException("too long")
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockStart": {"start": {}}}
        if self.fail == "during":
            raise ConnectionError("stream reset")
        yield {"contentBlockDelta": {"delta": {"text": self.text}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "end_turn"}}
        i, o = self.tokens
        yield {"metadata": {"usage": {"inputTokens": i, "outputTokens": o, "totalTokens": i + o},
                            "metrics": {"latencyMs": 1}}}


async def collect(model):
    return [e async for e in model.stream([{"role": "user", "content": [{"text": "hi"}]}])]


def text_of(events):
    return "".join(e["contentBlockDelta"]["delta"].get("text", "") for e in events if "contentBlockDelta" in e)


def resilient(primary, secondary, *, allowed, clock=None, budget=None, config=None, prices=None):
    clock = clock or Clock()
    config = config or BreakerConfig(window=60, min_requests=2, error_rate=0.5, p95_latency=5, cooldown=30)
    asked: list = []
    model = ResilientModel(primary, secondary, agent="concierge", version="0.1.0", primary_id="model-a",
                           secondary_id="model-b", budget=budget or TokenBudget(default=10_000, alert=lambda a: None),
                           breakers=(CircuitBreaker("model-a", config, clock=clock),
                                     CircuitBreaker("model-b", config, clock=clock)),
                           fallback_allowed=lambda agent, version: asked.append((agent, version)) or allowed,
                           prices=prices or {}, clock=clock)
    return model, asked


# ---------------------------------------------------------------- breaker
def test_breaker_opens_on_error_rate_and_probes_once_after_the_cooldown():
    clock, changes = Clock(), []
    b = CircuitBreaker("m", BreakerConfig(window=60, min_requests=4, error_rate=0.5, cooldown=30), clock=clock,
                       on_change=lambda name, old, new, why: changes.append((new, why)))
    for ok in (True, False, True):
        b.record(ok, 0.1)
    assert b.state is State.CLOSED  # three outcomes are under the minimum
    b.record(False, 0.1)
    assert b.state is State.OPEN and b.reason == "error_rate" and not b.allow()
    clock.now += 30
    assert b.state is State.HALF_OPEN
    assert b.allow() and not b.allow()  # one probe only
    b.record(False, 0.1)
    assert b.state is State.OPEN and b.reason == "probe_failed"
    clock.now += 30
    assert b.allow()
    b.record(True, 0.1)
    assert b.state is State.CLOSED and b.allow()
    assert [c[0] for c in changes] == [State.OPEN, State.HALF_OPEN, State.OPEN, State.HALF_OPEN, State.CLOSED]


def test_breaker_opens_on_p95_latency_and_forgets_old_outcomes():
    clock = Clock()
    b = CircuitBreaker("m", BreakerConfig(window=10, min_requests=5, error_rate=0.5, p95_latency=2.0), clock=clock)
    for _ in range(4):
        b.record(False, 0.1)
    clock.now += 11  # those errors left the window
    for _ in range(4):
        b.record(True, 0.1)
    assert b.state is State.CLOSED
    b.record(True, 9.0)
    assert b.state is State.OPEN and b.reason == "p95_latency"
    assert p95([1, 2, 3, 4, 100]) == 100 and p95([1.0] * 19 + [50.0]) == 1.0


def test_a_slow_probe_does_not_close_the_breaker():
    clock = Clock()
    b = CircuitBreaker("m", BreakerConfig(min_requests=1, error_rate=0.5, p95_latency=1.0, cooldown=5), clock=clock)
    b.record(False, 0.1)
    clock.now += 5
    assert b.allow()
    b.record(True, 3.0)
    assert b.state is State.OPEN


# --------------------------------------------------------------- failover
def test_breaker_open_and_no_parity_record_means_no_failover(tmp_path, monkeypatch):
    """The real parity check: with no record for this version, the secondary is never called."""
    monkeypatch.setenv("GAP_PARITY_DIR", str(tmp_path / "parity"))
    clock = Clock()
    primary, secondary = FakeModel(fail="before"), FakeModel("from b")
    config = BreakerConfig(min_requests=2, error_rate=0.5, cooldown=30)
    model = ResilientModel(primary, secondary, agent="concierge", version="0.1.0", primary_id="model-a",
                           secondary_id="model-b", budget=TokenBudget(default=100, alert=lambda a: None),
                           breakers=(CircuitBreaker("a", config, clock=clock),
                                     CircuitBreaker("b", config, clock=clock)), clock=clock)
    assert model.fallback_allowed is parity.fallback_allowed
    for _ in range(2):
        with pytest.raises(ModelUnavailable, match="no passing parity record"):
            asyncio.run(collect(model))
    assert model.primary.breaker.state is State.OPEN
    with pytest.raises(ModelUnavailable):
        asyncio.run(collect(model))
    assert primary.calls == 2 and secondary.calls == 0  # open: the primary is not even tried


def write_parity(tmp_path, monkeypatch, *, version="0.1.0", passed=True):
    agents = tmp_path / "agents.yaml"
    agents.write_text(yaml.safe_dump({"concierge": {"version": "0.1.0", "primary_model": "model-a",
                                                    "secondary_model": "model-b", "allow_fallback": True}}))
    monkeypatch.setenv("GAP_AGENTS_FILE", str(agents))
    monkeypatch.setenv("GAP_PARITY_DIR", str(tmp_path / "parity"))
    parity.write_record("concierge", version, "model-a", "model-b", passed, "run-1", "2026-12-01")


def test_failover_with_a_passing_parity_record(tmp_path, monkeypatch):
    write_parity(tmp_path, monkeypatch)
    primary, secondary = FakeModel(fail="before"), FakeModel("from b")
    clock = Clock()
    config = BreakerConfig(min_requests=2, error_rate=0.5, cooldown=30)
    model = for_agent("concierge", primary, secondary, budget=TokenBudget(default=1000, alert=lambda a: None),
                      breakers=(CircuitBreaker("a", config, clock=clock), CircuitBreaker("b", config, clock=clock)),
                      clock=clock)
    assert (model.version, model.primary.model_id, model.secondary.model_id) == ("0.1.0", "model-a", "model-b")
    assert text_of(asyncio.run(collect(model))) == "from b"
    assert model.last == {"outcome": "ok", "model": "model-b", "failover": True, "tokens": 15}


@pytest.mark.parametrize("version, passed", [("0.0.9", True), ("0.1.0", False)])
def test_a_stale_or_failed_parity_record_does_not_allow_failover(tmp_path, monkeypatch, version, passed):
    write_parity(tmp_path, monkeypatch, version=version, passed=passed)
    model = for_agent("concierge", FakeModel(fail="before"), FakeModel("from b"),
                      budget=TokenBudget(default=1000, alert=lambda a: None),
                      breakers=(CircuitBreaker("a"), CircuitBreaker("b")))
    with pytest.raises(ModelUnavailable):
        asyncio.run(collect(model))


def test_while_open_calls_go_to_the_secondary_then_the_probe_returns_to_the_primary():
    clock = Clock()
    primary, secondary = FakeModel("from a"), FakeModel("from b")
    model, asked = resilient(primary, secondary, allowed=True, clock=clock)
    primary.fail = "before"
    asyncio.run(collect(model))
    asyncio.run(collect(model))
    assert model.primary.breaker.state is State.OPEN and secondary.calls == 2
    assert text_of(asyncio.run(collect(model))) == "from b" and primary.calls == 2  # open: straight to b
    primary.fail = None
    clock.now += 30
    assert text_of(asyncio.run(collect(model))) == "from a"  # the half-open probe
    assert model.primary.breaker.state is State.CLOSED and asked == [("concierge", "0.1.0")] * 3


def test_a_failure_part_way_through_is_not_retried_on_the_other_model():
    primary, secondary = FakeModel(fail="during"), FakeModel("from b")
    model, asked = resilient(primary, secondary, allowed=True)
    with pytest.raises(ConnectionError):
        asyncio.run(collect(model))
    assert secondary.calls == 0 and asked == []


def test_a_context_overflow_is_the_callers_problem():
    primary, secondary = FakeModel(fail="overflow"), FakeModel("from b")
    model, _ = resilient(primary, secondary, allowed=True)
    for _ in range(3):
        with pytest.raises(ContextWindowOverflowException):
            asyncio.run(collect(model))
    assert model.primary.breaker.state is State.CLOSED and secondary.calls == 0


def test_the_secondary_has_a_breaker_of_its_own():
    primary, secondary = FakeModel(fail="before"), FakeModel(fail="before")
    model, _ = resilient(primary, secondary, allowed=True)
    for _ in range(2):
        with pytest.raises(ConnectionError):
            asyncio.run(collect(model))
    with pytest.raises(ModelUnavailable, match="secondary model's circuit is open"):
        asyncio.run(collect(model))


def test_it_runs_inside_a_strands_agent():
    model, _ = resilient(FakeModel("hello from a"), None, allowed=False)
    assert str(Agent(model=model, callback_handler=None)("hi")).strip() == "hello from a"


# ----------------------------------------------------------------- budget
def test_budget_alerts_once_at_80_and_100_percent_and_resets_daily():
    day, alerts = ["2026-12-01"], []
    budget = TokenBudget({"acme": 100}, default=50, today=lambda: day[0], alert=alerts.append)
    assert budget.charge("acme", 79) == [] and budget.limit("other") == 50
    budget.charge("acme", 1)
    budget.charge("acme", 5)
    budget.charge("acme", 20)
    assert [(a.threshold, a.used) for a in alerts] == [(0.8, 80), (1.0, 105)]
    with pytest.raises(BudgetExceeded):
        budget.check("acme")
    budget.check("other")
    day[0] = "2026-12-02"
    budget.check("acme")
    assert budget.used("acme") == 0
    budget.charge("acme", 90)
    assert [a.day for a in alerts] == ["2026-12-01", "2026-12-01", "2026-12-02"]


def test_a_spent_budget_ends_the_turn_with_a_fixed_reply_and_no_model_call():
    primary = FakeModel(tokens=(60, 40))
    alerts: list = []
    model, _ = resilient(primary, None, allowed=False, budget=TokenBudget(default=100, alert=alerts.append))
    asyncio.run(collect(model))
    assert [a.threshold for a in alerts] == [0.8, 1.0]
    assert text_of(asyncio.run(collect(model))) == BUDGET_REPLY and primary.calls == 1
    assert model.last["outcome"] == "budget_exhausted"


def test_budget_alerts_are_content_free_audit_events(tmp_path, monkeypatch):
    import dataclasses

    from gap.privacy import audit

    log = tmp_path / "audit.jsonl"
    monkeypatch.setattr(audit, "settings", dataclasses.replace(audit.settings, audit_log=str(log)))
    TokenBudget({"acme": 10}).charge("acme", 9)
    record = json.loads(log.read_text())
    assert record["event"] == "llm.budget" and record["tenant"] == "acme" and record["threshold"] == 0.8
    assert audit.content_free(record) == record  # raises if a field could carry content


# ---------------------------------------------------------------- metrics
def test_tokens_cost_failovers_and_breaker_state_are_measured(monkeypatch):
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    for name, make in (("TOKENS", meter.create_counter), ("COST", meter.create_counter),
                       ("FAILOVERS", meter.create_counter), ("REQUESTS", meter.create_counter),
                       ("BREAKER_STATE", meter.create_gauge), ("BUDGET_USED", meter.create_gauge)):
        monkeypatch.setattr(rmod, name, make(f"gap.llm.{name.lower()}"))
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))

    primary = FakeModel(fail="before")
    model, _ = resilient(primary, FakeModel("from b", tokens=(1000, 500)), allowed=True,
                         prices={"model-b": Price(input_per_mtok=2.0, output_per_mtok=10.0)})
    with tracer_provider.get_tracer("t").start_as_current_span("turn"):
        asyncio.run(collect(model))
    points = {}
    for rm in reader.get_metrics_data().resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                for p in m.data.data_points:
                    points.setdefault(m.name, []).append((dict(p.attributes), p.value))
    assert ({"model": "model-b", "agent": "concierge", "tenant": "default", "direction": "output"}, 500) \
        in points["gap.llm.tokens"]
    assert points["gap.llm.cost"][0][1] == pytest.approx(0.007)
    assert points["gap.llm.failovers"] == [({"agent": "concierge", "from": "model-a", "to": "model-b"}, 1)]
    attrs = exporter.get_finished_spans()[0].attributes
    assert attrs["gap.llm.model"] == "model-b" and attrs["gap.llm.failover"] is True
    assert attrs["gap.llm.breaker.primary"] == "closed" and attrs["gap.llm.tokens.output"] == 500
    assert not any("hi" == v for v in attrs.values())  # the prompt is never recorded


# ----------------------------------------------------------------- wiring
def test_every_agent_model_from_the_factory_is_resilient(monkeypatch):
    from gap.agents import models
    from gap.agents.mock_model import ScriptedModel

    monkeypatch.delenv("GAP_MODEL", raising=False)
    model = models.build_model(agent="concierge")
    assert isinstance(model, ResilientModel) and isinstance(model.primary.model, ScriptedModel)
    assert (model.agent, model.version, model.primary.model_id, model.secondary) == ("concierge", "0.1.0",
                                                                                      "scripted", None)
    assert models.build_model(agent="refunds-specialist").version == "0.1.0"
    assert isinstance(models.build_model(), ScriptedModel)  # without an agent: the bare model, as before
    monkeypatch.setenv("GAP_LLM_RESILIENCE", "off")
    assert isinstance(models.build_model(agent="concierge"), ScriptedModel)


def test_the_claude_api_secondary_is_built_only_on_failover(monkeypatch, tmp_path):
    from gap.agents import models

    built: list = []

    def fake_build(provider, model_id):
        built.append(model_id)
        return FakeModel(fail="before") if len(built) == 1 else FakeModel(f"from {model_id}")

    monkeypatch.setattr(models, "_build", fake_build)
    monkeypatch.setenv("GAP_PARITY_DIR", str(tmp_path / "parity"))  # no parity record
    model = models.build_model("anthropic", agent="concierge")
    assert (model.primary.model_id, model.secondary.model_id) == ("claude-opus-5-5", "claude-sonnet-5-5")
    with pytest.raises(ModelUnavailable, match="no passing parity record"):
        asyncio.run(collect(model))
    assert built == [None]  # the secondary was never built
    parity.write_record("concierge", "0.1.0", "claude-opus-5-5", "claude-sonnet-5-5", True, "run-1", "2026-12-01")
    assert text_of(asyncio.run(collect(model))) == "from claude-sonnet-5-5" and built == [None, "claude-sonnet-5-5"]
    assert models._secondary_id("bedrock", "concierge") is None  # Bedrock needs an inference profile
    monkeypatch.setenv("GAP_SECONDARY_MODEL_ID", "profile-b")
    assert models._secondary_id("bedrock", "concierge") == "profile-b"
