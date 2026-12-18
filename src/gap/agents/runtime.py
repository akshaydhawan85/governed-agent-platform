"""Run one Strands agent turn against the tools the gateway exposes to this caller."""

from __future__ import annotations

import json
from typing import Any

from strands import Agent
from strands.tools.mcp import MCPClient

from gap.agents.models import build_model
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


def run_turn(prompt: str, gateway_token: str, *, system_prompt: str, extra_tools: list | None = None) -> dict:
    """Connect to the gateway's MCP endpoint as the user, run the agent, return reply and trace.

    The agent only ever sees the tools the gateway lists for this token; the gateway
    filters the list with the same rules it uses to authorize calls.
    """
    gateway = MCPClient(url=f"{settings.gateway_url}/mcp",
                        headers={"Authorization": f"Bearer {gateway_token}"})
    with gateway:
        mcp_tools = gateway.list_tools_sync()
        agent = Agent(model=build_model(), tools=[*mcp_tools, *(extra_tools or [])],
                      system_prompt=system_prompt, callback_handler=None)
        result = agent(prompt)
        return {"reply": str(result).strip(),
                "tools": sorted(t.tool_name for t in mcp_tools),
                "trace": tool_trace(agent.messages)}
