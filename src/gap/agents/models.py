"""Choose the model behind the agents. The scripted model is the default so that
tests, evals and CI run offline and give the same answer every time."""

from __future__ import annotations

import os

from strands.models.model import Model

from gap.agents.mock_model import ScriptedModel

DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"


def build_model(provider: str | None = None) -> Model:
    provider = (provider or os.environ.get("GAP_MODEL", "scripted")).lower()
    model_id = os.environ.get("GAP_MODEL_ID")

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
