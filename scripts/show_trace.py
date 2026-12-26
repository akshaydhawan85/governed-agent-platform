"""Print one trace from the local trace file as a tree.

    python scripts/show_trace.py              # the most recent chat turn
    python scripts/show_trace.py 3d868270     # a trace id, or its first characters

Reads .local/traces.jsonl (or $GAP_TRACE_FILE), which `python -m gap.devstack up`
writes. For a UI, send the same spans to Jaeger, Phoenix or Langfuse with
OTEL_EXPORTER_OTLP_ENDPOINT instead.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Shown next to the span name when present: who, what was decided, which model and tool.
SHOWN = ("user.id", "gap.actors", "gen_ai.request.model", "gen_ai.tool.name", "gen_ai.usage.input_tokens",
         "gen_ai.usage.output_tokens", "gap.policy.action", "gap.decision.allowed", "gap.decision.reason",
         "http.response.status_code")


def load(path: Path) -> list[dict]:
    if not path.exists():
        sys.exit(f"{path} not found: start the stack with `python -m gap.devstack up` and send a message")
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def pick(spans: list[dict], prefix: str | None) -> list[dict]:
    if prefix:
        chosen = [s for s in spans if s["trace_id"].startswith(prefix)]
    else:
        roots = [s for s in spans if s["parent_id"] is None and s["name"] == "POST /chat"]
        chosen = [s for s in spans if roots and s["trace_id"] == max(roots, key=lambda r: r["start_ns"])["trace_id"]]
    if not chosen:
        sys.exit("no matching trace")
    return chosen


def _end(s: dict) -> float:
    return s["start_ns"] + s["duration_ms"] * 1e6


def render(spans: list[dict]) -> str:
    ids = {s["span_id"] for s in spans}
    children: dict[str | None, list[dict]] = {}
    for s in spans:
        parent = s["parent_id"] if s["parent_id"] in ids else None
        if s["parent_id"] and parent is None:
            # The parent is a span this file doesn't have: agentgateway keeps the trace id but
            # inserts its own span on the A2A hop. Hang it under the span that encloses it in time.
            around = [o for o in spans if o is not s and o["start_ns"] <= s["start_ns"] and _end(o) >= _end(s)
                      and o["service"] != s["service"]]
            if around:
                host = max(around, key=lambda o: o["start_ns"])
                gateway = {"span_id": f"gw-{s['parent_id']}", "service": "agentgateway", "start_ns": s["start_ns"],
                           "duration_ms": s["duration_ms"], "name": "(gateway span, not exported)",
                           "attributes": {}}
                children.setdefault(host["span_id"], []).append(gateway)
                parent = gateway["span_id"]
        children.setdefault(parent, []).append(s)
    first = min(s["start_ns"] for s in spans)
    lines = [f"trace {spans[0]['trace_id']}  ({len(spans)} spans, "
             f"{len({s['service'] for s in spans})} services)"]

    def walk(parent: str | None, depth: int) -> None:
        for s in sorted(children.get(parent, []), key=lambda x: x["start_ns"]):
            shown = {k: s["attributes"][k] for k in SHOWN if k in s["attributes"]}
            extra = "  " + " ".join(f"{k}={v}" for k, v in shown.items()) if shown else ""
            offset = (s["start_ns"] - first) / 1e6
            lines.append(f"{offset:8.1f} ms {s['duration_ms']:8.1f} ms  {s['service']:<14} "
                         f"{'  ' * depth}{s['name']}{extra}")
            walk(s["span_id"], depth + 1)

    walk(None, 0)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trace_id", nargs="?", help="trace id or prefix (default: the latest chat turn)")
    args = parser.parse_args()
    path = Path(os.environ.get("GAP_TRACE_FILE", ROOT / ".local" / "traces.jsonl"))
    print(render(pick(load(path), args.trace_id)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
