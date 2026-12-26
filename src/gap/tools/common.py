"""Shared plumbing for the MCP tool servers: authentication, data and audit."""

from __future__ import annotations

import json
import sys
import time
from importlib import resources
from pathlib import Path

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl

from gap import telemetry
from gap.identity.tokens import Identity, InvalidToken, TokenVerifier, identity_from_claims
from gap.settings import settings


class JwtVerifier:
    """MCP ``TokenVerifier`` that accepts only tokens minted for this server's audience."""

    def __init__(self, audience: str):
        self._verifier = TokenVerifier(audience)
        self.audience = audience

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            ident = self._verifier.verify(token)
        except InvalidToken:
            return None  # the SDK answers 401 with WWW-Authenticate
        return AccessToken(token=token, client_id=str(ident.claims.get("client_id", "")),
                           scopes=sorted(ident.scopes), expires_at=int(ident.claims["exp"]),
                           resource=self.audience, subject=ident.user, claims=dict(ident.claims))


def auth_settings(audience: str, port: int) -> AuthSettings:
    return AuthSettings(issuer_url=AnyHttpUrl(settings.issuer),
                        resource_server_url=AnyHttpUrl(f"http://127.0.0.1:{port}/mcp"),
                        required_scopes=[])


def current_identity() -> Identity:
    token = get_access_token()
    if token is None or not token.claims:
        raise PermissionError("unauthenticated")  # unreachable behind the SDK's bearer middleware
    return identity_from_claims(token.claims)


def load_orders() -> dict[str, dict]:
    raw = resources.files("gap.tools").joinpath("orders.json").read_text()
    return {o["id"]: o for o in json.loads(raw)}


def audit(event: str, identity: Identity, **fields) -> None:
    """Append one JSON line per decision. Who, via which services, what, and the outcome."""
    record = {"ts": round(time.time(), 3), "event": event, "user": identity.user,
              "via": list(identity.actors), **fields}
    if trace_id := telemetry.current_trace_id():
        record["trace_id"] = trace_id  # find the whole request in the tracing backend
    if "allowed" in fields:
        telemetry.note_decision(event, bool(fields["allowed"]), fields.get("reason"))
    line = json.dumps(record)
    if settings.audit_log == "-":
        print(line, file=sys.stdout, flush=True)
        return
    path = Path(settings.audit_log)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(line + "\n")
