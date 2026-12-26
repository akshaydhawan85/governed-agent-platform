"""Refunds specialist: an A2A 1.0 agent that the concierge delegates refunds to.

It accepts only tokens minted for its own audience, its Agent Card included, exchanges
them again before calling tools, and so adds itself to the token's ``act`` chain. The
gateway lets only this agent call the refund tool. Its answer is structured and its
facts are checked against its own tool calls (``gap.agents.grounding``).

Run: python -m gap.agents.refunds_specialist   (listens on :9300)
"""

from __future__ import annotations

import os
import threading

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)

from gap import telemetry
from gap.agents.grounding import StructuredAnswer
from gap.agents.runtime import run_grounded_turn
from gap.agents.specialist import SpecialistExecutor, create_specialist_app
from gap.identity.tokens import TokenVerifier, exchange_token_sync
from gap.settings import AUD_GATEWAY, AUD_REFUNDS_AGENT, read_secret, settings

CLIENT_ID = "refunds-specialist"
PORT = int(os.environ.get("REFUNDS_AGENT_PORT", "9300"))
PUBLIC_URL = os.environ.get("REFUNDS_AGENT_PUBLIC_URL", settings.refunds_agent_url)
SYSTEM_PROMPT = (
    "You process refund requests. Call request_refund once with the order id, amount and reason, "
    "then report the decision exactly as the tool returned it."
)


def agent_card() -> AgentCard:
    return AgentCard(
        name="refunds-specialist",
        description="Decides and issues refunds within the caller's limits.",
        supported_interfaces=[AgentInterface(url=PUBLIC_URL, protocol_binding="JSONRPC", protocol_version="1.0")],
        version="0.2.0",
        # Streaming hands the caller the task id at once, so it can cancel the task while it runs.
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=[AgentSkill(id="request-refund", name="Request a refund", tags=["refunds"],
                           description="Refund part or all of an order, subject to role limits.",
                           examples=["Refund ORD-1001 $25.00. Reason: damaged on arrival"])],
        security_schemes={"bearer": SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(
            scheme="bearer", bearer_format="JWT", description=f"Token with audience '{AUD_REFUNDS_AGENT}'"))},
        security_requirements=[SecurityRequirement(schemes={"bearer": StringList(list=[])})],
    )


def run_refund(prompt: str, token: str, cancel: threading.Event, deadline: float) -> StructuredAnswer:
    gateway_token = exchange_token_sync(token, AUD_GATEWAY, CLIENT_ID, read_secret(CLIENT_ID))
    return run_grounded_turn(prompt, gateway_token, system_prompt=SYSTEM_PROMPT, cancel=cancel,
                             deadline=deadline, agent=AUD_REFUNDS_AGENT).answer


def create_app():
    telemetry.setup("refunds-agent", start_traces=False)
    verifier = TokenVerifier(AUD_REFUNDS_AGENT)
    return create_specialist_app(agent_card(), SpecialistExecutor(run_refund, verifier), verifier)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(), host=settings.bind_host, port=PORT)
