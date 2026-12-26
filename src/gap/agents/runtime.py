"""Run one Strands agent turn against the tools the gateway exposes to this caller."""

from __future__ import annotations

import json
import threading
from typing import Any

from strands import Agent
from strands.models.model import Model
from strands.tools.mcp import MCPClient

from gap.agents.grounding import Budget, GroundedRun, run_grounded
from gap.agents.models import build_model
from gap.guardrails.wiring import guard_tools
from gap.settings import settings


def _payload(result: dict) -> Any:
    for item in result.get("content", []):
        if "json" in item:
            return item["json"]
    for item in result.get("content", []):
        if "text" in item:
            try:
                return json.loads(item["text"])
            except ValueError:
                return item["text"]
    return None


def tool_trace(messages: list[dict]) -> list[dict]:
    """Pair every tool call in the conversation with its result, in order."""
    calls: dict[str, dict] = {}
    for message in messages:
        for block in message.get("content", []):
            if "toolUse" in block:
                use = block["toolUse"]
                calls[use["toolUseId"]] = {"tool": use["name"], "input": use["input"]}
            elif "toolResult" in block:
                res = block["toolResult"]
                if res["toolUseId"] in calls:
                    calls[res["toolUseId"]].update(status=res.get("status"), result=_payload(res))
    return list(calls.values())


def _gateway(gateway_token: str) -> MCPClient:
    return MCPClient(url=settings.mcp_url, headers={"Authorization": f"Bearer {gateway_token}"})


def run_turn(prompt: str, gateway_token: str, *, system_prompt: str, extra_tools: list | None = None,
             model: Model | None = None) -> dict:
    """Connect to the gateway's MCP endpoint as the user, run the agent, return reply and trace.

    The agent only ever sees the tools the gateway lists for this token; the gateway
    filters the list with the same rules it uses to authorize calls.
    """
    with _gateway(gateway_token) as gateway:
        mcp_tools = gateway.list_tools_sync()
        agent = Agent(model=model or build_model(), tools=guard_tools([*mcp_tools, *(extra_tools or [])]),
                      system_prompt=system_prompt, callback_handler=None)
        result = agent(prompt)
        return {"reply": str(result).strip(),
                "tools": sorted(t.tool_name for t in mcp_tools),
                "trace": tool_trace(agent.messages)}


def run_grounded_turn(prompt: str, gateway_token: str, *, system_prompt: str, cancel: threading.Event | None = None,
                      deadline: float | None = None, budget: Budget | None = None,
                      agent: str | None = None) -> GroundedRun:
    """A specialist's turn: the gateway's tools for this token, under a budget, with a checked answer."""
    with _gateway(gateway_token) as gateway:
        return run_grounded(prompt, guard_tools(gateway.list_tools_sync()), model=build_model(agent=agent),
                            system_prompt=system_prompt,
                            budget=budget or Budget.from_env(), cancel=cancel, deadline=deadline)
