"""Minimal A2A JSON-RPC client (protocol 0.3): send one message, read the task back.

Kept to plain HTTP so the wire format is visible: this is exactly what crosses the
gateway between the concierge and the refunds specialist.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from gap import telemetry


def send_message(url: str, token: str, text: str, data: dict | None = None, timeout: float = 60.0) -> dict[str, Any]:
    parts: list[dict] = [{"kind": "text", "text": text}]
    if data:
        parts.append({"kind": "data", "data": data})
    request = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "message/send",
        "params": {"message": {"kind": "message", "role": "user", "messageId": str(uuid.uuid4()), "parts": parts}},
    }
    try:
        resp = httpx.post(url, json=request, headers=telemetry.inject({"Authorization": f"Bearer {token}"}),
                          timeout=timeout)
    except httpx.HTTPError as exc:
        return {"error": f"agent unreachable: {exc.__class__.__name__}"}
    if resp.status_code != 200:
        return {"error": f"agent call refused with HTTP {resp.status_code}", "http_status": resp.status_code}
    body = resp.json()
    if "error" in body:
        return {"error": body["error"].get("message", "A2A error")}
    return read_task(body["result"])


def read_task(task: dict) -> dict[str, Any]:
    """Flatten a Task (or a direct Message reply) into text plus any data parts."""
    parts = []
    if task.get("kind") == "message":
        parts = task.get("parts", [])
    else:
        for artifact in task.get("artifacts") or []:
            parts.extend(artifact.get("parts", []))
        status_msg = (task.get("status") or {}).get("message") or {}
        parts.extend(status_msg.get("parts", []))
    out: dict[str, Any] = {"task_id": task.get("id"), "state": (task.get("status") or {}).get("state")}
    texts = [p["text"] for p in parts if p.get("kind") == "text"]
    for p in parts:
        if p.get("kind") == "data":
            out.update(p["data"])
    out["reply"] = " ".join(texts)
    return out
