"""Refunds specialist: an A2A agent that the concierge delegates refunds to.

It accepts only tokens minted for its own audience, exchanges them again before
calling tools, and so adds itself to the token's ``act`` chain. The gateway
lets only this agent call the refund tool.

Run: python -m gap.agents.refunds_specialist   (listens on :9300)
"""

from __future__ import annotations

import asyncio
import os

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.apps import A2AStarletteApplication
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentSkill,
    DataPart,
    HTTPAuthSecurityScheme,
    Part,
    SecurityScheme,
    TextPart,
)
from a2a.utils import new_agent_text_message
from opentelemetry import trace
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from gap import telemetry
from gap.agents.runtime import run_turn
from gap.identity.tokens import InvalidToken, TokenVerifier, bearer_token, exchange_token_sync
from gap.settings import AUD_GATEWAY, AUD_REFUNDS_AGENT, read_secret, settings

CLIENT_ID = "refunds-specialist"
PORT = int(os.environ.get("REFUNDS_AGENT_PORT", "9300"))
PUBLIC_URL = os.environ.get("REFUNDS_AGENT_PUBLIC_URL", settings.refunds_agent_url)
SYSTEM_PROMPT = (
    "You process refund requests. Call request_refund once with the order id, amount and reason, "
    "then report the decision exactly as the tool returned it."
)
PUBLIC_PATHS = ("/.well-known/agent-card.json", "/.well-known/agent.json", "/healthz")


def agent_card() -> AgentCard:
    return AgentCard(
        name="refunds-specialist",
        description="Decides and issues refunds within the caller's limits.",
        url=PUBLIC_URL,
        version="0.1.0",
        protocol_version="0.3.0",
        preferred_transport="JSONRPC",
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=[AgentSkill(id="request-refund", name="Request a refund", tags=["refunds"],
                           description="Refund part or all of an order, subject to role limits.",
                           examples=["Refund ORD-1001 $25.00. Reason: damaged on arrival"])],
        security_schemes={"bearer": SecurityScheme(root=HTTPAuthSecurityScheme(
            scheme="bearer", bearer_format="JWT", description=f"Token with audience '{AUD_REFUNDS_AGENT}'"))},
        security=[{"bearer": []}],
    )


class RefundsExecutor(AgentExecutor):
    def __init__(self) -> None:
        self.verifier = TokenVerifier(AUD_REFUNDS_AGENT)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        if context.current_task is None:
            await updater.submit()
        headers = context.call_context.state.get("headers", {}) if context.call_context else {}
        token = bearer_token(headers)
        try:
            who = self.verifier.verify(token)
        except InvalidToken:
            await updater.requires_auth(new_agent_text_message("A valid token for this agent is required."), final=True)
            return

        telemetry.set_identity(trace.get_current_span(), who)
        await updater.start_work()
        try:
            gateway_token = await asyncio.to_thread(
                exchange_token_sync, token, AUD_GATEWAY, CLIENT_ID, read_secret(CLIENT_ID))
            out = await asyncio.to_thread(run_turn, context.get_user_input(), gateway_token,
                                          system_prompt=SYSTEM_PROMPT)
        except Exception as exc:  # report the failure on the task rather than dropping the connection
            await updater.failed(new_agent_text_message(f"refund failed: {exc.__class__.__name__}"))
            return

        decisions = [step["result"] for step in out["trace"] if step["tool"].endswith("request_refund")]
        decision = decisions[-1] if decisions and isinstance(decisions[-1], dict) else {"approved": False,
                                                                                       "reason": out["reply"]}
        await updater.add_artifact([Part(root=TextPart(text=out["reply"])), Part(root=DataPart(data=decision))],
                                   name="refund-decision")
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


class RequireBearer(BaseHTTPMiddleware):
    """Reject unauthenticated calls before they reach the JSON-RPC handler."""

    def __init__(self, app, verifier: TokenVerifier):
        super().__init__(app)
        self.verifier = verifier

    async def dispatch(self, request, call_next):
        if request.url.path in PUBLIC_PATHS:
            return await call_next(request)
        try:
            self.verifier.verify(bearer_token(request.headers))
        except InvalidToken as exc:
            return JSONResponse({"error": "invalid_token", "detail": str(exc)}, status_code=401,
                                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
        return await call_next(request)


def create_app():
    telemetry.setup("refunds-agent", start_traces=False)
    handler = DefaultRequestHandler(agent_executor=RefundsExecutor(), task_store=InMemoryTaskStore())
    app = A2AStarletteApplication(agent_card=agent_card(), http_handler=handler).build()
    app.add_middleware(RequireBearer, verifier=TokenVerifier(AUD_REFUNDS_AGENT))
    app.add_middleware(telemetry.TraceMiddleware)  # outermost, so refused calls are traced too
    app.add_route("/healthz", lambda request: JSONResponse({"ok": True}), methods=["GET"])
    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(), host=settings.bind_host, port=PORT)
