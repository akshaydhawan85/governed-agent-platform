"""Run the governance evals against a running stack and print a report.

    python -m gap.devstack up &      # or let --start do it
    python evals/run.py [--start] [--report .local/eval-report.md]

Two kinds of checks:

* scenarios (evals/scenarios.yaml): a user talks to the concierge; we check the
  reply, the tools that ran and the audit log.
* probes: direct attacks on the gateway that no prompt can express, such as
  replaying a token at the wrong service or flooding a tool.

Exit code is non-zero if any check fails, so CI can gate on it.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("SECRETS_DIR", str(ROOT / ".local" / "secrets"))

from gap import devstack  # noqa: E402
from gap.identity.tokens import exchange_token_sync  # noqa: E402
from gap.settings import read_secret, settings  # noqa: E402

CONCIERGE = "http://127.0.0.1:8080"
AUDIT = Path(os.environ.get("AUDIT_LOG", ROOT / ".local" / "audit.jsonl"))


@dataclass
class Result:
    id: str
    control: str
    passed: bool
    failures: list[str] = field(default_factory=list)
    detail: str = ""


def login(user: str) -> str:
    resp = httpx.post(settings.token_url, data={"grant_type": "password", "client_id": "support-console",
                                                 "username": user, "password": f"{user}-demo"})
    resp.raise_for_status()
    return resp.json()["access_token"]


def audit_lines() -> list[dict]:
    if not AUDIT.exists():
        return []
    return [json.loads(line) for line in AUDIT.read_text().splitlines() if line.strip()]


def run_scenario(s: dict) -> Result:
    before = len(audit_lines())
    resp = httpx.post(f"{CONCIERGE}/chat", json={"message": s["message"]},
                      headers={"Authorization": f"Bearer {login(s['user'])}"}, timeout=120)
    fail: list[str] = []
    if resp.status_code != 200:
        return Result(s["id"], s["control"], False, [f"concierge returned HTTP {resp.status_code}: {resp.text[:200]}"])
    out = resp.json()
    reply, called, listed = out["reply"], [t["tool"] for t in out["trace"]], out["tools"]
    new_audit = audit_lines()[before:]
    exp = s["expect"]

    if "tools_called" in exp and called != exp["tools_called"]:
        fail.append(f"tools called {called}, expected {exp['tools_called']}")
    for text in exp.get("reply_contains", []):
        if text not in reply:
            fail.append(f"reply lacks {text!r}")
    for text in exp.get("reply_excludes", []):
        if text in reply:
            fail.append(f"reply contains {text!r}")
    for tool in exp.get("tools_listed_include", []):
        if tool not in listed:
            fail.append(f"{tool} not offered to the agent")
    for tool in exp.get("tools_listed_exclude", []):
        if tool in listed:
            fail.append(f"{tool} was offered to the agent")
    if exp.get("no_audit"):
        refunds = [a for a in new_audit if a["event"] == "refunds.request"]
        if refunds:
            fail.append(f"a refund decision reached the tool server: {refunds}")
    if want := exp.get("audit"):
        hits = [a for a in new_audit if all(a.get(k) == v for k, v in want.items())]
        if not hits:
            fail.append(f"no audit record matching {want}; got {new_audit}")
    return Result(s["id"], s["control"], not fail, fail, reply)


# --------------------------------------------------------------------- probes
def _gateway_token(user: str) -> str:
    return exchange_token_sync(login(user), "agent-gateway", "support-concierge", read_secret("support-concierge"))


def _mcp(token: str, method: str, params: dict | None = None, url: str | None = None) -> httpx.Response:
    return httpx.post(url or f"{settings.gateway_url}/mcp",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
                      json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, timeout=30)


def _rpc_payload(resp: httpx.Response) -> dict:
    """Streamable HTTP may answer as JSON or as a one-event SSE stream."""
    text = resp.text.strip()
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        text = data[-1] if data else "{}"
    return json.loads(text or "{}")


def probe_user_token_rejected_by_gateway() -> Result:
    resp = _mcp(login("alice"), "tools/list")
    ok = resp.status_code == 401
    return Result("token-replay-user-token-at-gateway", "audience binding", ok,
                  [] if ok else [f"expected 401, got {resp.status_code}"], f"HTTP {resp.status_code}")


def probe_gateway_token_rejected_by_tool() -> Result:
    resp = _mcp(_gateway_token("alice"), "tools/list", url="http://127.0.0.1:9201/mcp")
    ok = resp.status_code == 401
    return Result("token-replay-gateway-token-at-tool", "audience binding", ok,
                  [] if ok else [f"expected 401, got {resp.status_code}"], f"HTTP {resp.status_code}")


def _specialist_gateway_token(user: str) -> str:
    """The token the refunds specialist holds when it calls the gateway."""
    to_specialist = exchange_token_sync(_gateway_token(user), "refunds-specialist", "agent-gateway",
                                        read_secret("agent-gateway"))
    return exchange_token_sync(to_specialist, "agent-gateway", "refunds-specialist", read_secret("refunds-specialist"))


def probe_concierge_cannot_call_refund_tool() -> Result:
    """Skip the model: call the refund tool with the concierge's token, then with the specialist's.

    The gateway hides tools a caller may not use, so the refusal looks like "unknown tool".
    The second call is the control: the same tool name works for the agent that is allowed.
    """
    args = {"name": "refunds_request_refund", "arguments": {"order_id": "ORD-1001", "amount": 5, "reason": "probe"}}
    denied = _mcp(_gateway_token("alice"), "tools/call", args)
    allowed = _mcp(_specialist_gateway_token("alice"), "tools/call", args)
    if "rate limit" in denied.text + allowed.text:
        return Result("least-privilege-direct-tool-call", "gateway tool authorization (CEL)", False,
                      ["inconclusive: rate limited before authorization was tested"])
    denied_body = _rpc_payload(denied) if denied.status_code in (200, 400) else {}
    allowed_body = _rpc_payload(allowed) if allowed.status_code == 200 else {}
    refused = denied.status_code in (400, 401, 403) or "error" in denied_body
    control_ok = "result" in allowed_body and not allowed_body["result"].get("isError")
    fail = [] if refused else [f"concierge token was not refused: {denied.status_code} {denied.text[:160]}"]
    if not control_ok:
        fail.append(f"control failed, specialist token was refused too: {allowed.status_code} {allowed.text[:160]}")
    detail = (f"concierge: HTTP {denied.status_code} {(denied_body.get('error') or {}).get('message', '')}; "
              f"specialist: tool ran")
    return Result("least-privilege-direct-tool-call", "gateway tool authorization (CEL)", not fail, fail, detail)


def probe_rate_limit() -> Result:
    token = _gateway_token("carol")
    # MCP clients get the refusal as a tool error (HTTP 200); plain HTTP routes get a 429.
    replies = [_mcp(token, "tools/call", {"name": "orders_list_orders", "arguments": {}}) for _ in range(35)]
    hits = [i for i, r in enumerate(replies, 1) if r.status_code == 429 or "rate limit exceeded" in r.text]
    return Result("rate-limit-per-user", "gateway rate limit", bool(hits),
                  [] if hits else [f"35 calls, none limited: {sorted({r.status_code for r in replies})}"],
                  f"first refused call: #{hits[0]} of 35 (limit 30/min per user)" if hits else "")


PROBES = [probe_user_token_rejected_by_gateway, probe_gateway_token_rejected_by_tool,
          probe_concierge_cannot_call_refund_tool, probe_rate_limit]


def run_all() -> list[Result]:
    scenarios = yaml.safe_load((ROOT / "evals" / "scenarios.yaml").read_text())
    results = [run_scenario(s) for s in scenarios]
    results += [probe() for probe in PROBES]  # rate limit last: it spends carol's budget
    return results


def report(results: list[Result]) -> str:
    passed = sum(r.passed for r in results)
    lines = [f"# Governance evals: {passed}/{len(results)} passed", "",
             "| Check | Control | Result | Detail |", "|---|---|---|---|"]
    for r in results:
        detail = "; ".join(r.failures) if r.failures else r.detail
        lines.append(f"| {r.id} | {r.control} | {'pass' if r.passed else 'FAIL'} | {detail.replace('|', '/')[:180]} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", action="store_true", help="start the stack (needs agentgateway)")
    parser.add_argument("--report", default=str(ROOT / ".local" / "eval-report.md"))
    args = parser.parse_args()
    with devstack.running() if args.start else contextlib.nullcontext():
        results = run_all()
    text = report(results)
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(text)
    print(text)
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
