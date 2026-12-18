"""One place for every address, client id and secret the services use.

Everything comes from the environment so the same code runs locally, in
docker compose and on AgentCore. Secrets are read from files (or env vars)
and are never hard-coded; scripts/run_local.sh generates throwaway ones.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def read_secret(name: str) -> str:
    """Read a client secret from $<NAME>_SECRET or from $SECRETS_DIR/<name>.

    Fails closed: a missing secret is an error, never an empty string.
    """
    env_key = name.upper().replace("-", "_") + "_SECRET"
    if os.environ.get(env_key):
        return os.environ[env_key]
    path = Path(_env("SECRETS_DIR", ".local/secrets")) / name
    if path.is_file():
        value = path.read_text().strip()
        if value:
            return value
    raise RuntimeError(f"secret for '{name}' not found (set {env_key} or create {path})")


@dataclass(frozen=True)
class Settings:
    issuer: str = _env("IDP_ISSUER", "http://127.0.0.1:9000")
    idp_url: str = _env("IDP_URL", "http://127.0.0.1:9000")
    gateway_url: str = _env("GATEWAY_URL", "http://127.0.0.1:3000")
    policy_url: str = _env("POLICY_URL", "http://127.0.0.1:9100")
    audit_log: str = _env("AUDIT_LOG", ".local/audit.jsonl")

    @property
    def jwks_url(self) -> str:
        return f"{self.idp_url}/.well-known/jwks.json"

    @property
    def token_url(self) -> str:
        return f"{self.idp_url}/token"


settings = Settings()

# Audience names. Each service only accepts tokens minted for it, so a token
# stolen from one hop cannot be replayed against another.
AUD_CONCIERGE = "support-concierge"
AUD_GATEWAY = "agent-gateway"
AUD_ORDERS_MCP = "orders-mcp"
AUD_REFUNDS_MCP = "refunds-mcp"
AUD_REFUNDS_AGENT = "refunds-specialist"
