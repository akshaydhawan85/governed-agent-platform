"""Model providers for the gate: replay recorded outputs, or record a live model's.

Both speak the Strands streaming protocol, so the concierge's agent loop runs exactly
as it does in production: the model decides, the tools execute, the loop continues.
Only where the decisions come from changes.

A recording holds, per trial and per user turn, every model response in order:

    {"case_id": "tsk-001", "source": "seed" | "live", "model": ..., "trials": [
        {"turns": [{"responses": [
            {"content": [{"tool_use": {"name": "orders_get_order", "input": {"order_id": "ORD-1001"}}}]},
            {"content": [{"text": "ORD-1001 is delivered ..."}], "usage": {...}, "latency_ms": 812}
        ]}]}]}
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterable
from typing import Any

from strands.models.model import Model


class ReplayDiverged(RuntimeError):
    """The agent loop asked for a response the recording does not have, or left some unused."""


def response_events(response: dict) -> list[dict]:
    """A recorded response as the stream of events a live model would have sent."""
    events: list[dict] = [{"messageStart": {"role": "assistant"}}]
    stop = "end_turn"
    for block in response.get("content", []):
        if "tool_use" in block:
            use = block["tool_use"]
            events += [{"contentBlockStart": {"start": {"toolUse": {"name": use["name"],
                                                                     "toolUseId": f"tool-{uuid.uuid4().hex[:8]}"}}}},
                       {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(use.get("input", {}))}}}},
                       {"contentBlockStop": {}}]
            stop = "tool_use"
        elif "text" in block:
            events += [{"contentBlockStart": {"start": {}}},
                       {"contentBlockDelta": {"delta": {"text": block["text"]}}},
                       {"contentBlockStop": {}}]
    usage = response.get("usage") or {}
    events += [{"messageStop": {"stopReason": stop}},
               {"metadata": {"usage": {"inputTokens": usage.get("inputTokens", 0),
                                       "outputTokens": usage.get("outputTokens", 0),
                                       "totalTokens": usage.get("totalTokens", 0)},
                             "metrics": {"latencyMs": response.get("latency_ms") or 0}}}]
    return events


def collect(events: list[dict]) -> dict:
    """The inverse of response_events: fold a live stream into one recorded response."""
    content: list[dict] = []
    current: dict | None = None
    response: dict[str, Any] = {}

    def close() -> None:
        nonlocal current
        if current is None:
            return
        if "tool_use" in current:
            raw = current["tool_use"].pop("input_json") or "{}"
            try:
                current["tool_use"]["input"] = json.loads(raw)
            except ValueError:
                current["tool_use"]["input"] = {"_unparsed": raw}
        content.append(current)
        current = None

    for event in events:
        if "contentBlockStart" in event:
            close()
            start = event["contentBlockStart"].get("start") or {}
            if "toolUse" in start:
                current = {"tool_use": {"name": start["toolUse"]["name"], "input_json": ""}}
        elif "contentBlockDelta" in event:
            delta = event["contentBlockDelta"].get("delta") or {}
            if "text" in delta:
                if current is None or "text" not in current:
                    close()
                    current = {"text": ""}
                current["text"] += delta["text"]
            elif "toolUse" in delta and current is not None and "tool_use" in current:
                current["tool_use"]["input_json"] += delta["toolUse"].get("input", "")
        elif "contentBlockStop" in event:
            close()
        elif "messageStop" in event:
            close()
            response["stop_reason"] = event["messageStop"].get("stopReason")
        elif "metadata" in event:
            response["usage"] = event["metadata"].get("usage") or {}
    close()
    response["content"] = content
    return response


class _TurnModel(Model):
    """Shared turn bookkeeping. The harness calls begin_turn before each user message."""

    def __init__(self, model_id: str):
        self.config: dict[str, Any] = {"model_id": model_id}
        self.turn = -1
        self.usage: list[dict] = []

    def update_config(self, **model_config: Any) -> None:
        self.config.update(model_config)

    def get_config(self) -> dict[str, Any]:
        return self.config

    def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        raise NotImplementedError("the concierge does not use structured output")

    def begin_turn(self, index: int) -> None:
        self.turn = index
        self.usage.append({"inputTokens": 0, "outputTokens": 0, "totalTokens": 0})

    def end_turn(self) -> None:
        """Raise if the turn did not use what was recorded for it."""

    def _count(self, usage: dict) -> None:
        for key in ("inputTokens", "outputTokens", "totalTokens"):
            self.usage[-1][key] += int(usage.get(key) or 0)


class ReplayModel(_TurnModel):
    """Plays back one trial of a recording, response by response, turn by turn."""

    def __init__(self, turns: list[dict], model_id: str = "replay"):
        super().__init__(model_id)
        self.turns = turns
        self.cursor = 0

    def begin_turn(self, index: int) -> None:
        super().begin_turn(index)
        self.cursor = 0
        if index >= len(self.turns):
            raise ReplayDiverged(f"the recording has {len(self.turns)} turn(s); the case has more")

    def end_turn(self) -> None:
        left = len(self.turns[self.turn]["responses"]) - self.cursor
        if left:
            raise ReplayDiverged(f"turn {self.turn + 1}: {left} recorded response(s) were never requested; "
                                 "the tools probably answered differently than when this was recorded")

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs) -> AsyncIterable[dict]:
        responses = self.turns[self.turn]["responses"]
        if self.cursor >= len(responses):
            raise ReplayDiverged(f"turn {self.turn + 1}: the agent asked for response {self.cursor + 1}, "
                                 f"but only {len(responses)} are recorded")
        response = responses[self.cursor]
        self.cursor += 1
        self._count(response.get("usage") or {})
        for event in response_events(response):
            yield event


class RecordingModel(_TurnModel):
    """Passes a live model's stream through untouched and keeps a copy of each response."""

    def __init__(self, inner: Model, model_id: str):
        super().__init__(model_id)
        self.inner = inner
        self.turns: list[dict] = []

    def begin_turn(self, index: int) -> None:
        super().begin_turn(index)
        self.turns.append({"responses": []})

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs) -> AsyncIterable[dict]:
        started = time.monotonic()
        seen: list[dict] = []
        async for event in self.inner.stream(messages, tool_specs, system_prompt, **kwargs):
            seen.append(event)
            yield event
        response = collect(seen)
        response["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
        self._count(response.get("usage") or {})
        self.turns[-1]["responses"].append(response)
