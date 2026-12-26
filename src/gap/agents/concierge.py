"""Support concierge: the user-facing agent.

It never holds a service credential that works on its own. For each request it
takes the user's token, exchanges it for a gateway token on the user's behalf
(RFC 8693), and reaches tools and other agents only through the gateway.

Run: uvicorn gap.agents.concierge:app --port 8080
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Header, HTTPException
from opentelemetry import trace
from pydantic import BaseModel, Field
from strands import tool
from strands.types.exceptions import MCPClientInitializationError

from gap import telemetry
from gap.agents.a2a_client import send_message
from gap.agents.runtime import run_turn
from gap.identity.tokens import InvalidToken, TokenVerifier, bearer_token, exchange_token_sync
from gap.settings import AUD_CONCIERGE, AUD_GATEWAY, read_secret, settings

CLIENT_ID = "support-concierge"
SYSTEM_PROMPT = (
    "You help support staff with customer orders. Use the order tools to answer questions. "
    "For refunds, call delegate_refund; the refunds specialist decides. For policies and procedures, "
    "call search_docs and cite the document id. Never invent order data or policy."
)

telemetry.setup("concierge")
# The entry point: each chat turn starts a trace here, and every other service continues it.
app = FastAPI(title="support-concierge", telemetry=telemetry.fastapi_options())
_verifier: TokenVerifier | None = None
FEEDBACK_LOG = Path(os.environ.get("GAP_FEEDBACK_LOG", ".local/feedback.jsonl"))
# Recent turns, so feedback can be checked against what really happened. A deployment would
# keep these in a store shared by every replica; one process is enough for this reference.
MAX_TURNS = 1000
_turns: OrderedDict[str, dict] = OrderedDict()
_turns_lock = threading.Lock()


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


class FeedbackRequest(BaseModel):
    turn_id: str = Field(min_length=8, max_length=64)
    rating: Literal["up", "down"]
    comment: str = Field(default="", max_length=1000)
    expected: str = Field(default="", max_length=1000, description="What the agent should have done")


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


def _authenticate(authorization: str | None):
    user_token = bearer_token({"authorization": authorization or ""})
    try:
        who = verifier().verify(user_token)
    except InvalidToken as exc:
        raise HTTPException(401, f"invalid token: {exc}",
                            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}) from exc
    telemetry.set_identity(trace.get_current_span(), who)
    return user_token, who


@app.post("/chat")
def chat(body: ChatRequest, authorization: str | None = Header(default=None)) -> dict:
    # A plain `def` endpoint runs in a worker thread, which suits the blocking agent loop.
    user_token, who = _authenticate(authorization)

    try:
        gateway_token = exchange_token_sync(user_token, AUD_GATEWAY, CLIENT_ID, read_secret(CLIENT_ID))
    except InvalidToken as exc:
        raise HTTPException(403, str(exc)) from exc

    try:
        out = handle(body.message, user_token, gateway_token)
    except MCPClientInitializationError as exc:  # gateway refused or unreachable (e.g. rate limited)
        raise HTTPException(503, f"tools unavailable: {exc.__cause__ or exc}") from exc
    turn_id = uuid.uuid4().hex
    span = trace.get_current_span().get_span_context()
    trace_id = telemetry.current_trace_id()
    _remember(turn_id, {"user": who.user, "message": body.message, "reply": out["reply"],
                        "tools_called": [t["tool"] for t in out["trace"]], "trace_id": trace_id,
                        "span_id": f"{span.span_id:016x}" if span.is_valid else None})
    return {"user": who.user, "roles": list(who.roles), "region": who.region, "turn_id": turn_id,
            "trace_id": trace_id, **out}


@app.post("/feedback")
def feedback(body: FeedbackRequest, authorization: str | None = Header(default=None)) -> dict:
    """Thumbs up or down on one turn. Only the user who had the conversation may rate it."""
    _, who = _authenticate(authorization)
    with _turns_lock:
        turn = _turns.get(body.turn_id)
    if turn is None:
        raise HTTPException(404, "unknown or expired turn")
    if turn["user"] != who.user:
        raise HTTPException(403, "you can only rate your own conversations")
    record = {"ts": round(time.time(), 3), "turn_id": body.turn_id, "trace_id": turn["trace_id"],
              "user": who.user, "rating": body.rating, "comment": body.comment, "expected": body.expected,
              "message": turn["message"], "reply": turn["reply"], "tools_called": turn["tools_called"]}
    _append_feedback(record)
    telemetry.record_feedback(turn["trace_id"], turn["span_id"], body.rating, who.user)
    return {"recorded": True, "turn_id": body.turn_id, "trace_id": turn["trace_id"]}


def _remember(turn_id: str, turn: dict) -> None:
    with _turns_lock:
        _turns[turn_id] = turn
        while len(_turns) > MAX_TURNS:
            _turns.popitem(last=False)


def _append_feedback(record: dict) -> None:
    """Feedback holds conversation text, so it is kept like the audit log: local and private."""
    FEEDBACK_LOG.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(FEEDBACK_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(record) + "\n").encode())
    finally:
        os.close(fd)


def handle(message: str, user_token: str, gateway_token: str) -> dict:
    """One concierge turn. Shared by the FastAPI app and the AgentCore entrypoint."""
    agent_token = gateway_token
    if settings.refunds_agent_audience != AUD_GATEWAY:
        agent_token = exchange_token_sync(user_token, settings.refunds_agent_audience, CLIENT_ID,
                                          read_secret(CLIENT_ID))
    return run_turn(message, gateway_token, system_prompt=SYSTEM_PROMPT,
                    extra_tools=[delegate_refund_tool(agent_token)])
