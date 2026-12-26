"""Talk to the local concierge as one of the demo users, and optionally rate the answer.

    python scripts/chat.py alice "Refund $50 on ORD-1001, it arrived damaged"
    python scripts/chat.py alice "Refund $500 on ORD-1001" --rate down \\
        --comment "should have offered to escalate" --expected "escalate to a supervisor"

Signs in at the development IdP, sends one message, and prints the reply, the tools
the agent called and the trace id (see it with scripts/show_trace.py). A rating is
stored in .local/feedback.jsonl; evals/feedback_to_eval.py turns the thumbs-down ones
into draft eval scenarios. Needs `python -m gap.devstack up` running.
"""

from __future__ import annotations

import argparse
import os
import sys

import httpx

IDP = os.environ.get("IDP_URL", "http://127.0.0.1:9000")
CONCIERGE = os.environ.get("CONCIERGE_URL", "http://127.0.0.1:8080")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("user", choices=["alice", "bob", "carol"])
    parser.add_argument("message")
    parser.add_argument("--rate", choices=["up", "down"], help="rate the reply")
    parser.add_argument("--comment", default="", help="what was wrong or right")
    parser.add_argument("--expected", default="", help="what the agent should have done")
    args = parser.parse_args()

    login = httpx.post(f"{IDP}/token", data={"grant_type": "password", "client_id": "support-console",
                                             "username": args.user, "password": f"{args.user}-demo"})
    login.raise_for_status()
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    resp = httpx.post(f"{CONCIERGE}/chat", json={"message": args.message}, headers=headers, timeout=120)
    if resp.status_code != 200:
        print(f"HTTP {resp.status_code}: {resp.text}", file=sys.stderr)
        return 1
    out = resp.json()
    print(out["reply"])
    for step in out["trace"]:
        print(f"  - {step['tool']}", file=sys.stderr)
    print(f"  turn {out['turn_id']}  trace {out.get('trace_id') or '(tracing off)'}", file=sys.stderr)

    if args.rate:
        fb = httpx.post(f"{CONCIERGE}/feedback", headers=headers, timeout=10, json={
            "turn_id": out["turn_id"], "rating": args.rate, "comment": args.comment, "expected": args.expected})
        if fb.status_code != 200:
            print(f"feedback refused: HTTP {fb.status_code}: {fb.text}", file=sys.stderr)
            return 1
        print(f"  feedback recorded ({args.rate})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
