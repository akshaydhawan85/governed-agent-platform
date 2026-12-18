"""Talk to the local concierge as one of the demo users.

    python scripts/chat.py alice "Refund $50 on ORD-1001, it arrived damaged"

Signs in at the development IdP, sends one message, and prints the reply and
the tools the agent called. Needs `python -m gap.devstack up` running.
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
    args = parser.parse_args()

    login = httpx.post(f"{IDP}/token", data={"grant_type": "password", "client_id": "support-console",
                                             "username": args.user, "password": f"{args.user}-demo"})
    login.raise_for_status()
    token = login.json()["access_token"]

    resp = httpx.post(f"{CONCIERGE}/chat", json={"message": args.message},
                      headers={"Authorization": f"Bearer {token}"}, timeout=120)
    if resp.status_code != 200:
        print(f"HTTP {resp.status_code}: {resp.text}", file=sys.stderr)
        return 1
    out = resp.json()
    print(out["reply"])
    for step in out["trace"]:
        print(f"  - {step['tool']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
