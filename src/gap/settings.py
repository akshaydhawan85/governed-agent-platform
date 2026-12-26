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
    """Read a client secret from $<NAME>_SECRET, $<NAME>_SECRET_ARN or $SECRETS_DIR/<name>.

    Fails closed: a missing secret is an error, never an empty string.
    """
    env_key = name.upper().replace("-", "_") + "_SECRET"
    if os.environ.get(env_key):
        return os.environ[env_key]
    if arn := os.environ.get(env_key + "_ARN"):  # AWS Secrets Manager, used on AgentCore
        import boto3

        return boto3.client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"]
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
    # "embedded" evaluates policy in-process (used on AgentCore); otherwise a URL.
    policy_url: str = _env("POLICY_URL", "http://127.0.0.1:9100")
    # A file path, or "-" for stdout (CloudWatch on AgentCore).
    audit_log: str = _env("AUDIT_LOG", ".local/audit.jsonl")
    # Interface the services bind to. AgentCore needs 0.0.0.0 inside the container.
    bind_host: str = _env("BIND_HOST", "127.0.0.1")
    _jwks_url: str = _env("JWKS_URL", "")
    _token_url: str = _env("TOKEN_URL", "")
    _mcp_url: str = _env("TOOLS_MCP_URL", "")
    _refunds_agent_url: str = _env("REFUNDS_AGENT_URL", "")
    # Audience of the token the concierge presents to the refunds agent endpoint.
    # Locally that endpoint is the gateway, which exchanges onward; on AgentCore it is
    # the specialist's own runtime, which checks for its audience directly.
    refunds_agent_audience: str = _env("REFUNDS_AGENT_AUDIENCE", "agent-gateway")

    @property
    def jwks_url(self) -> str:
        return self._jwks_url or f"{self.idp_url}/.well-known/jwks.json"

    @property
    def token_url(self) -> str:
        return self._token_url or f"{self.idp_url}/token"

    @property
    def mcp_url(self) -> str:
        """Where agents reach tools: agentgateway locally, AgentCore Gateway when managed."""
        return self._mcp_url or f"{self.gateway_url}/mcp"

    @property
    def refunds_agent_url(self) -> str:
        return self._refunds_agent_url or f"{self.gateway_url}/a2a/refunds"


settings = Settings()

# Audience names. Each service only accepts tokens minted for it, so a token
# stolen from one hop cannot be replayed against another.
AUD_CONCIERGE = "support-concierge"
AUD_GATEWAY = "agent-gateway"
AUD_ORDERS_MCP = "orders-mcp"
AUD_REFUNDS_MCP = "refunds-mcp"
AUD_KNOWLEDGE_MCP = "knowledge-mcp"
AUD_REFUNDS_AGENT = "refunds-specialist"
