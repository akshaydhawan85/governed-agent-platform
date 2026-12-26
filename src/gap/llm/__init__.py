"""Model-call resilience: a circuit breaker per model, gated failover, a daily token budget per tenant.

Failover to an agent's secondary model happens only when ``gap.evalgate.parity.fallback_allowed``
is true for that agent version. See ``docs/guardrails.md`` (model resilience section).
"""

from gap.llm.breaker import BreakerConfig, CircuitBreaker, State
from gap.llm.budget import Alert, BudgetExceeded, TokenBudget
from gap.llm.resilient import ModelUnavailable, Price, ResilientModel, for_agent, wrap

__all__ = ["Alert", "BreakerConfig", "BudgetExceeded", "CircuitBreaker", "ModelUnavailable", "Price",
           "ResilientModel", "State", "TokenBudget", "for_agent", "wrap"]
