"""Shared fixtures. Service tests start real processes on the default ports."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("SECRETS_DIR", str(ROOT / ".local" / "secrets"))

from gap import devstack  # noqa: E402  (env must be set before gap.settings is imported)
from gap.settings import read_secret, settings  # noqa: E402

devstack.ensure_secrets()


@pytest.fixture(scope="session")
def stack():
    """IdP, policy service, both MCP servers, the refunds agent and the concierge."""
    with devstack.running(with_gateway=False) as ports:
        yield ports


@pytest.fixture(scope="session")
def full_stack():
    """Everything above plus agentgateway. Skips when the binary is not installed."""
    if devstack.agentgateway_binary() is None:
        pytest.skip("agentgateway binary not found (set AGENTGATEWAY_BIN or run scripts/get_agentgateway.sh)")
    with devstack.running(with_gateway=True) as ports:
        yield ports


def login(user: str) -> str:
    import httpx

    resp = httpx.post(settings.token_url, data={"grant_type": "password", "client_id": "support-console",
                                                 "username": user, "password": f"{user}-demo"})
    resp.raise_for_status()
    return resp.json()["access_token"]


def exchange(token: str, audience: str, client: str) -> str:
    from gap.identity.tokens import exchange_token_sync

    return exchange_token_sync(token, audience, client, read_secret(client))
