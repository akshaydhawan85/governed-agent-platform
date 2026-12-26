"""Choose the model behind the agents. The scripted model is the default so that
tests, evals and CI run offline and give the same answer every time."""

from __future__ import annotations

import os

from strands.models.model import Model

from gap.agents.mock_model import ScriptedModel

DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"


def build_model(provider: str | None = None, *, agent: str | None = None) -> Model:
    """The model for ``provider`` (``GAP_MODEL``). With ``agent``, wrapped in ``gap.llm`` resilience:
    a circuit breaker, failover only where the agent's parity record allows it, and the
    tenant's daily token budget, with metrics (docs/guardrails.md)."""
    provider = (provider or os.environ.get("GAP_MODEL", "scripted")).lower()
    model_id = os.environ.get("GAP_MODEL_ID")
    model = _build(provider, model_id)
    if agent is None:
        return model
    from gap.llm import wrap

    secondary_id = _secondary_id(provider, agent)
    secondary = (lambda: _build(provider, secondary_id)) if secondary_id else None
    return wrap(agent, model, primary_id=_primary_id(provider, model_id), secondary=secondary,
                secondary_id=secondary_id)


def _primary_id(provider: str, model_id: str | None) -> str:
    if provider in {"scripted", "mock"}:
        return "scripted"
    if provider == "anthropic":
        return model_id or DEFAULT_ANTHROPIC_MODEL
    return model_id or f"{provider}-default"


def _secondary_id(provider: str, agent: str) -> str | None:
    """``GAP_SECONDARY_MODEL_ID``, else the agent's ``secondary_model`` for the Claude API.

    Bedrock needs an inference profile, so it has a secondary only when one is set. The
    scripted model has none: there is nothing to fail over to.
    """
    if provider in {"scripted", "mock"}:
        return None
    if explicit := os.environ.get("GAP_SECONDARY_MODEL_ID"):
        return explicit
    if provider == "anthropic":
        from gap.evalgate.parity import agent_configs

        return (agent_configs().get(agent) or {}).get("secondary_model")
    return None


def _build(provider: str, model_id: str | None) -> Model:
    if provider in {"scripted", "mock"}:
        return ScriptedModel()

    if provider == "bedrock":
        # Claude through Amazon Bedrock (the managed path on AgentCore). Set GAP_MODEL_ID to an
        # inference profile your account can invoke; Strands' own default is used if unset.
        from strands.models.bedrock import BedrockModel

        kwargs = {"model_id": model_id} if model_id else {}
        return BedrockModel(region_name=os.environ.get("AWS_REGION", "us-west-2"), **kwargs)

    if provider == "anthropic":
        # Claude API directly. Needs `pip install anthropic` and credentials
        # (`ant auth login`, or ANTHROPIC_API_KEY).
        from strands.models.anthropic import AnthropicModel

        return AnthropicModel(model_id=model_id or DEFAULT_ANTHROPIC_MODEL, max_tokens=16000)

    raise ValueError(f"unknown GAP_MODEL {provider!r}; use scripted, bedrock or anthropic")
