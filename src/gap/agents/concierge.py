"""Support concierge: the user-facing agent.

It never holds a service credential that works on its own. For each request it
takes the user's token, exchanges it for a gateway token on the user's behalf
(RFC 8693), and reaches tools and other agents only through the gateway.

Run: uvicorn gap.agents.concierge:app --port 8080
"""

from __future__ import annotations

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
from strands import tool
from strands.types.exceptions import MCPClientInitializationError

from gap.agents.a2a_client import send_message
from gap.agents.runtime import run_turn
from gap.identity.tokens import InvalidToken, TokenVerifier, bearer_token, exchange_token_sync
from gap.settings import AUD_CONCIERGE, AUD_GATEWAY, read_secret, settings

CLIENT_ID = "support-concierge"
SYSTEM_PROMPT = (
    "You help support staff with customer orders. Use the order tools to answer questions. "
    "For refunds, call delegate_refund; the refunds specialist decides. Never invent order data."
)

app = FastAPI(title="support-concierge")
_verifier: TokenVerifier | None = None


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


def verifier() -> TokenVerifier:
    global _verifier
    if _verifier is None:
        _verifier = TokenVerifier(AUD_CONCIERGE)
    return _verifier


def delegate_refund_tool(agent_token: str):
    @tool
    def delegate_refund(order_id: str, amount: float, reason: str) -> dict:
        """Ask the refunds specialist agent to refund an order.

        Args:
            order_id: The order to refund, e.g. ORD-1001.
            amount: Amount to refund.
            reason: Why the customer is owed the refund.
        """
        result = send_message(settings.refunds_agent_url, agent_token,
                              f"Refund {order_id} ${amount:.2f}. Reason: {reason}",
                              {"order_id": order_id, "amount": amount, "reason": reason})
        return {"status": "error" if "error" in result else "success", "content": [{"json": result}]}

    return delegate_refund


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.post("/chat")
def chat(body: ChatRequest, authorization: str | None = Header(default=None)) -> dict:
    # A plain `def` endpoint runs in a worker thread, which suits the blocking agent loop.
    user_token = bearer_token({"authorization": authorization or ""})
    try:
        who = verifier().verify(user_token)
    except InvalidToken as exc:
        raise HTTPException(401, f"invalid token: {exc}",
                            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}) from exc

    try:
        gateway_token = exchange_token_sync(user_token, AUD_GATEWAY, CLIENT_ID, read_secret(CLIENT_ID))
    except InvalidToken as exc:
        raise HTTPException(403, str(exc)) from exc

    try:
        out = handle(body.message, user_token, gateway_token)
    except MCPClientInitializationError as exc:  # gateway refused or unreachable (e.g. rate limited)
        raise HTTPException(503, f"tools unavailable: {exc.__cause__ or exc}") from exc
    return {"user": who.user, "roles": list(who.roles), "region": who.region, **out}


def handle(message: str, user_token: str, gateway_token: str) -> dict:
    """One concierge turn. Shared by the FastAPI app and the AgentCore entrypoint."""
    agent_token = gateway_token
    if settings.refunds_agent_audience != AUD_GATEWAY:
        agent_token = exchange_token_sync(user_token, settings.refunds_agent_audience, CLIENT_ID,
                                          read_secret(CLIENT_ID))
    return run_turn(message, gateway_token, system_prompt=SYSTEM_PROMPT,
                    extra_tools=[delegate_refund_tool(agent_token)])
