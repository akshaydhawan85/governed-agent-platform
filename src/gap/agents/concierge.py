"""Support concierge: the user-facing agent.

It never holds a service credential that works on its own. For each request it
takes the user's token, exchanges it for a gateway token on the user's behalf
(RFC 8693), and reaches tools and other agents only through the gateway.

Specialists are discovered per request with the user's own token: an agent whose
card the user cannot fetch is never offered to the model (``gap.agents.delegation``).

Run: uvicorn gap.agents.concierge:app --port 8080
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Header, HTTPException, Request
from opentelemetry import trace
from pydantic import BaseModel, Field
from strands.types.exceptions import MCPClientInitializationError

from gap import telemetry
from gap.agents import a2a_client
from gap.agents.delegation import (
    CardCache,
    DelegationLimits,
    DelegationScope,
    Specialist,
    build_delegation_tools,
    delegation_tool,
    discover,
    final_answer,
)
from gap.agents.grounding import GuardedModel
from gap.agents.models import build_model
from gap.agents.runtime import run_turn
from gap.guardrails.wiring import guarded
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

LIMITS = DelegationLimits.from_env()
# The specialists this concierge knows. Each user is offered only those whose card they may fetch.
# The refunds tool keeps its established name, which the evals and the eval gate assert; any other
# specialist gets ask_<name>.
REFUNDS = Specialist("refunds-specialist", settings.refunds_agent_url, tool_name="delegate_refund",
                     fields=(("order_id", "string", "The order to refund, e.g. ORD-1001."),
                             ("amount", "number", "Amount to refund."),
                             ("reason", "string", "Why the customer is owed the refund.")))
SPECIALISTS = [REFUNDS]
CARDS = CardCache(ttl=LIMITS.card_ttl)
# Requests in flight, so their owner can cancel them: request id -> (user, scope).
_active: dict[str, tuple[str, DelegationScope]] = {}
_active_lock = threading.Lock()
REQUEST_ID = r"^[A-Za-z0-9_-]{8,64}$"


def run_task(*args, **kwargs) -> a2a_client.TaskOutcome:
    """The A2A call behind every delegation tool. Looked up at call time, so tests and the eval gate can swap it."""
    return a2a_client.run_task(*args, **kwargs)


def cancel_task(*args, **kwargs) -> bool:
    return a2a_client.cancel_task(*args, **kwargs)


def _hooks() -> dict:
    return {"run_task": lambda *a, **k: run_task(*a, **k), "cancel_task": lambda *a, **k: cancel_task(*a, **k)}


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    # Optional: name the request so it can be cancelled with POST /chat/cancel while it runs.
    request_id: str | None = Field(default=None, pattern=REQUEST_ID)


class CancelRequest(BaseModel):
    request_id: str = Field(pattern=REQUEST_ID)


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


def delegate_refund_tool(agent_token: str, scope: DelegationScope | None = None, card: dict | None = None):
    """The refunds specialist as a tool, under the request's delegation guard."""
    return delegation_tool(REFUNDS, card or {}, agent_token, scope or DelegationScope(LIMITS), **_hooks())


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
async def chat(body: ChatRequest, request: Request, authorization: str | None = Header(default=None)) -> dict:
    """One turn. The blocking agent loop runs in a worker thread; this coroutine watches the client.

    If the client goes away, the request is cancelled and every running specialist task gets
    an explicit A2A CancelTask. POST /chat/cancel does the same while the client waits.
    """
    scope = DelegationScope(LIMITS, request_id=body.request_id, cancel_task=_hooks()["cancel_task"])
    work = asyncio.ensure_future(asyncio.to_thread(_chat, body, authorization, scope))
    gone = False
    while not work.done():
        await asyncio.wait({work}, timeout=0.25)
        if not gone and not work.done() and await request.is_disconnected():
            gone = True
            await asyncio.to_thread(scope.cancel, "request_cancelled")
    return await work


@app.post("/chat/cancel")
def cancel_chat(body: CancelRequest, authorization: str | None = Header(default=None)) -> dict:
    """Cancel a running request of your own; its specialist tasks are cancelled over A2A."""
    _, who = _authenticate(authorization)
    with _active_lock:
        entry = _active.get(body.request_id)
    if entry is None or entry[0] != who.user:  # someone else's request looks like no request
        raise HTTPException(404, "no running request with that id")
    return {"cancelled": True, "request_id": body.request_id, "tasks_cancelled": entry[1].cancel()}


def _chat(body: ChatRequest, authorization: str | None, scope: DelegationScope) -> dict:
    user_token, who = _authenticate(authorization)

    try:
        gateway_token = exchange_token_sync(user_token, AUD_GATEWAY, CLIENT_ID, read_secret(CLIENT_ID))
    except InvalidToken as exc:
        raise HTTPException(403, str(exc)) from exc

    with _active_lock:
        if scope.request_id in _active:
            raise HTTPException(409, "a request with that id is already running")
        _active[scope.request_id] = (who.user, scope)
    try:
        out = handle(body.message, user_token, gateway_token, subject=who.user, scope=scope)
    except MCPClientInitializationError as exc:  # gateway refused or unreachable (e.g. rate limited)
        raise HTTPException(503, f"tools unavailable: {exc.__cause__ or exc}") from exc
    finally:
        with _active_lock:
            _active.pop(scope.request_id, None)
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


@guarded(verify=lambda token: verifier().verify(token))  # input and output guards (docs/guardrails.md)
def handle(message: str, user_token: str, gateway_token: str, *, subject: str | None = None,
           scope: DelegationScope | None = None) -> dict:
    """One concierge turn. Shared by the FastAPI app and the AgentCore entrypoint.

    Discover the specialists this user may use, offer one tool per card, run the turn under
    the request's deadline, and build the final answer from the delegation log.
    """
    agent_token = gateway_token
    if settings.refunds_agent_audience != AUD_GATEWAY:
        agent_token = exchange_token_sync(user_token, settings.refunds_agent_audience, CLIENT_ID,
                                          read_secret(CLIENT_ID))
    subject = subject or verifier().verify(user_token).user
    scope = scope or DelegationScope(LIMITS, cancel_task=_hooks()["cancel_task"])
    found = discover(SPECIALISTS, subject, agent_token, CARDS,
                     timeout=max(min(LIMITS.card_timeout, scope.remaining()), 0.1))
    tools = build_delegation_tools(found, agent_token, scope, **_hooks())
    scope.start_watchdog()
    try:
        out = run_turn(message, gateway_token, system_prompt=SYSTEM_PROMPT, extra_tools=tools,
                       model=GuardedModel(build_model(agent="concierge"), cancel=scope.event,
                                          deadline=scope.deadline))
    finally:
        scope.close()
    return {**out, "request_id": scope.request_id, "answer": final_answer(out["reply"], scope)}
