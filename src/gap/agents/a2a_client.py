"""Minimal A2A client for protocol 1.0 (JSON-RPC binding): fetch a card, run a task, cancel it.

Kept to plain HTTP so the wire format is visible: this is exactly what crosses the gateway
between the concierge and a specialist. It is also the only module that knows the wire
format. The delegation layer above it deals in plain dicts and the outcome types below,
so a protocol change stays in this file (see docs/adr/0005-a2a-version.md).

Wire names used here (A2A 1.0): methods ``SendStreamingMessage`` and ``CancelTask``, the
``A2A-Version: 1.0`` header, roles ``ROLE_USER``, task states ``TASK_STATE_*``, parts as
``{"text": ...}`` or ``{"data": ...}``, and the card's ``supportedInterfaces``.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from gap import telemetry

PROTOCOL_VERSION = "1.0"
VERSION_HEADER = "A2A-Version"
CARD_PATH = "/.well-known/agent-card.json"
# Key in the message metadata that carries the delegation context (depth, deadline).
DELEGATION_METADATA = "gap.delegation"

TERMINAL_STATES = frozenset({"TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED",
                             "TASK_STATE_REJECTED"})
# The task stops and waits for the caller. A delegation cannot answer, so it ends there.
INTERRUPTED_STATES = frozenset({"TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED"})


def card_url(agent_url: str) -> str:
    return agent_url.rstrip("/") + CARD_PATH


def _headers(token: str, *, version: bool = True) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if version:
        headers[VERSION_HEADER] = PROTOCOL_VERSION
    return telemetry.inject(headers)


# --------------------------------------------------------------------- discovery
@dataclass(frozen=True)
class CardResult:
    """What a card fetch gave: a usable card, a refusal, or an error. Only ``ok`` may be cached."""

    status: str  # "ok" | "refused" | "error"
    code: str  # "ok", "card_refused", "agent_unreachable", "invalid_card", "incompatible_card"
    card: dict | None = None
    http_status: int | None = None


def fetch_card(agent_url: str, token: str, timeout: float, client: httpx.Client | None = None) -> CardResult:
    """Fetch an agent's card with the caller's own token, so the answer is about this user."""
    try:
        resp = (client or httpx).get(card_url(agent_url), headers=_headers(token, version=False), timeout=timeout)
    except httpx.HTTPError:
        return CardResult("error", "agent_unreachable")
    if resp.status_code in (401, 403):
        return CardResult("refused", "card_refused", http_status=resp.status_code)
    if resp.status_code != 200:
        return CardResult("error", "agent_unreachable", http_status=resp.status_code)
    try:
        card = resp.json()
    except ValueError:
        return CardResult("error", "invalid_card", http_status=200)
    if not isinstance(card, dict) or not isinstance(card.get("name"), str):
        return CardResult("error", "invalid_card", http_status=200)
    if not speaks_1_0(card) or not (card.get("capabilities") or {}).get("streaming"):
        return CardResult("error", "incompatible_card", http_status=200)
    return CardResult("ok", "ok", card=card, http_status=200)


def speaks_1_0(card: dict) -> bool:
    """The card offers the JSON-RPC binding at protocol 1.x."""
    for iface in card.get("supportedInterfaces") or []:
        if (isinstance(iface, dict) and iface.get("protocolBinding") == "JSONRPC"
                and str(iface.get("protocolVersion", "")).split(".")[0] == "1"):
            return True
    return False


# ------------------------------------------------------------------------- tasks
def build_message(text: str, data: dict | None = None, metadata: dict | None = None) -> dict:
    parts: list[dict] = [{"text": text}]
    if data:
        parts.append({"data": data})
    message: dict[str, Any] = {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": parts}
    if metadata:
        message["metadata"] = metadata
    return message


@dataclass
class TaskOutcome:
    """The end of one task as the caller saw it. ``error`` is a safe code, never a stack trace."""

    task_id: str | None = None
    state: str | None = None
    text: str = ""
    data: dict = field(default_factory=dict)
    error: str | None = None
    http_status: int | None = None


def _collect(parts: list[dict], outcome: TaskOutcome) -> None:
    texts = []
    for part in parts or []:
        if "text" in part:
            texts.append(str(part["text"]))
        elif isinstance(part.get("data"), dict):
            outcome.data.update(part["data"])
    if texts:
        outcome.text = " ".join(t for t in [outcome.text, *texts] if t)


def apply_event(result: dict, outcome: TaskOutcome) -> None:
    """Fold one streamed result (a task, a status update, an artifact update or a message) into the outcome."""
    if "task" in result:
        task = result["task"]
        outcome.task_id = task.get("id") or outcome.task_id
        outcome.state = (task.get("status") or {}).get("state") or outcome.state
        for artifact in task.get("artifacts") or []:
            _collect(artifact.get("parts", []), outcome)
        _collect(((task.get("status") or {}).get("message") or {}).get("parts", []), outcome)
    elif "statusUpdate" in result:
        update = result["statusUpdate"]
        outcome.task_id = update.get("taskId") or outcome.task_id
        status = update.get("status") or {}
        outcome.state = status.get("state") or outcome.state
        _collect((status.get("message") or {}).get("parts", []), outcome)
    elif "artifactUpdate" in result:
        update = result["artifactUpdate"]
        outcome.task_id = update.get("taskId") or outcome.task_id
        _collect((update.get("artifact") or {}).get("parts", []), outcome)
    elif "message" in result:  # a direct reply, no task
        outcome.state = "TASK_STATE_COMPLETED"
        _collect(result["message"].get("parts", []), outcome)


def _sse_payloads(lines):
    """Yield the JSON payload of each server-sent event."""
    data: list[str] = []
    for line in lines:
        if line.startswith("data:"):
            data.append(line[5:].strip())
        elif not line.strip() and data:
            yield "\n".join(data)
            data = []
    if data:
        yield "\n".join(data)


def run_task(url: str, token: str, text: str, data: dict | None, metadata: dict | None, *, deadline: float,
             on_task_id: Callable[[str], None] | None = None, should_stop: Callable[[], bool] | None = None,
             client: httpx.Client | None = None, clock: Callable[[], float] = time.monotonic) -> TaskOutcome:
    """Send one message with ``SendStreamingMessage`` and read the task to its end or the deadline.

    Streaming hands back the task id in the first event, so the caller can cancel the task
    explicitly while it runs; closing the connection alone would leave it running.
    """
    outcome = TaskOutcome()
    remaining = deadline - clock()
    if remaining <= 0:
        outcome.error = "deadline_exceeded"
        return outcome
    request = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "SendStreamingMessage",
               "params": {"message": build_message(text, data, metadata)}}
    headers = {**_headers(token), "Accept": "text/event-stream"}
    timeout = httpx.Timeout(remaining, connect=min(5.0, remaining))
    try:
        with (client or httpx).stream("POST", url, json=request, headers=headers, timeout=timeout) as resp:
            outcome.http_status = resp.status_code
            if resp.status_code != 200:
                outcome.error = {401: "agent_refused", 403: "agent_refused", 429: "rate_limited"}.get(
                    resp.status_code, "agent_unreachable")
                return outcome
            if "text/event-stream" not in resp.headers.get("content-type", ""):
                _apply_body(json.loads(resp.read() or b"{}"), outcome)
                return outcome
            for payload in _sse_payloads(resp.iter_lines()):
                if not _apply_body(json.loads(payload), outcome):
                    return outcome
                if outcome.task_id and on_task_id:
                    on_task_id(outcome.task_id)
                    on_task_id = None  # once
                if outcome.state in TERMINAL_STATES or outcome.state in INTERRUPTED_STATES:
                    return outcome
                if should_stop and should_stop():
                    outcome.error = "cancelled"
                    return outcome
                if clock() >= deadline:
                    outcome.error = "deadline_exceeded"
                    return outcome
    except httpx.TimeoutException:
        outcome.error = "deadline_exceeded"
    except (httpx.HTTPError, ValueError):
        outcome.error = outcome.error or "agent_unreachable"
    if outcome.state is None and outcome.error is None:
        outcome.error = "protocol_error"  # the stream ended without saying how the task ended
    return outcome


def _apply_body(body: dict, outcome: TaskOutcome) -> bool:
    if "error" in body:
        outcome.error = "protocol_error"
        return False
    apply_event(body.get("result") or {}, outcome)
    return True


def cancel_task(url: str, token: str, task_id: str, timeout: float, client: httpx.Client | None = None) -> bool:
    """Ask the agent to cancel a task (``CancelTask``). True if the agent confirmed it."""
    request = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "CancelTask", "params": {"id": task_id}}
    try:
        resp = (client or httpx).post(url, json=request, headers=_headers(token), timeout=max(timeout, 0.1))
        body = resp.json() if resp.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return False
    return ((body.get("result") or {}).get("status") or {}).get("state") == "TASK_STATE_CANCELED"


def read_task(task: dict) -> TaskOutcome:
    """Flatten a Task (as ``GetTask`` or ``SendMessage`` return it) into text plus data parts."""
    outcome = TaskOutcome()
    apply_event({"task": task}, outcome)
    return outcome
