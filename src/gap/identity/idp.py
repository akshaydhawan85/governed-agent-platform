"""Development identity provider with OAuth 2.0 Token Exchange (RFC 8693).

This stands in for Keycloak, Cognito, Okta or Entra ID so the whole platform
runs on a laptop with no accounts. It does exactly what the platform needs
and no more:

* ``password`` grant for the demo console (alice, bob and carol)
* ``urn:ietf:params:oauth:grant-type:token-exchange`` for on-behalf-of calls
* JWKS and authorization server metadata so verifiers can find the keys

Token exchange rules, which are the point of the exercise:

1. Only the audience of a token may exchange it. The gateway can exchange a
   token minted for the gateway; it cannot exchange one minted for a tool.
2. Each client may only ask for the audiences listed in ``EXCHANGE_POLICY``.
3. The user's identity, roles and region are copied, never widened. A
   narrower ``scope`` may be requested; a wider one is refused.
4. Every hop is recorded in a nested ``act`` claim, so the last service in the
   chain can see the full delegation path (user -> agent -> gateway -> tool).
5. The exchanged token never outlives the token it came from.

Not for production: there is no consent, no refresh tokens, no MFA and the
demo users have fixed passwords.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from gap import telemetry
from gap.settings import (
    AUD_CONCIERGE,
    AUD_GATEWAY,
    AUD_KNOWLEDGE_MCP,
    AUD_ORDERS_MCP,
    AUD_REFUNDS_AGENT,
    AUD_REFUNDS_MCP,
    read_secret,
    settings,
)

TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"  # noqa: S105 - OAuth URN
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105 - OAuth URN
JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"  # noqa: S105 - OAuth URN

USER_TOKEN_TTL = 15 * 60
EXCHANGED_TOKEN_TTL = 5 * 60
MAX_DELEGATION_DEPTH = 5

# Demo users. Passwords are fixed on purpose: this IdP only runs locally.
DEMO_USERS = {
    "alice": {
        "password": "alice-demo",
        "name": "Alice (support agent, EU)",
        "roles": ["support_agent"],
        "region": "EU",
        "scope": "orders:read refunds:request kb:read",
    },
    "bob": {
        "password": "bob-demo",
        "name": "Bob (support supervisor, US)",
        "roles": ["supervisor"],
        "region": "US",
        "scope": "orders:read refunds:request kb:read",
    },
    "carol": {
        "password": "carol-demo",
        "name": "Carol (auditor, read only)",
        "roles": ["auditor"],
        "region": "ALL",
        "scope": "orders:read kb:read",
    },
}

# Public client used by the demo console to sign users in.
CONSOLE_CLIENT = "support-console"

# Which audiences each confidential client may request through token exchange.
EXCHANGE_POLICY: dict[str, set[str]] = {
    AUD_CONCIERGE: {AUD_GATEWAY},
    AUD_REFUNDS_AGENT: {AUD_GATEWAY},
    AUD_GATEWAY: {AUD_ORDERS_MCP, AUD_REFUNDS_MCP, AUD_KNOWLEDGE_MCP, AUD_REFUNDS_AGENT},
}

USER_CLAIMS = ("name", "roles", "region")


class OAuthError(Exception):
    def __init__(self, error: str, description: str, status: int = 400):
        self.error, self.description, self.status = error, description, status


def _load_or_create_key() -> rsa.RSAPrivateKey:
    path = os.environ.get("IDP_PRIVATE_KEY")
    if path and Path(path).is_file():
        return serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64url_uint(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _depth(act: dict | None) -> int:
    depth = 0
    while isinstance(act, dict):
        depth += 1
        act = act.get("act")
    return depth


def create_app(clients: dict[str, str] | None = None, issuer: str | None = None) -> FastAPI:
    """Build the IdP. ``clients`` maps confidential client ids to secrets."""
    issuer = issuer or settings.issuer
    if clients is None:
        clients = {cid: read_secret(cid) for cid in EXCHANGE_POLICY}
    key = _load_or_create_key()
    public = key.public_key().public_numbers()
    kid = hashlib.sha256(_b64url_uint(public.n).encode()).hexdigest()[:16]
    jwk = {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid,
           "n": _b64url_uint(public.n), "e": _b64url_uint(public.e)}

    telemetry.setup("idp", start_traces=False)
    app = FastAPI(title="Development identity provider", docs_url=None, redoc_url=None,
                  telemetry=telemetry.fastapi_options())

    def sign(claims: dict) -> str:
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})

    def verify_own(token: str) -> dict:
        try:
            return jwt.decode(token, key.public_key(), algorithms=["RS256"], issuer=issuer,
                              options={"verify_aud": False, "require": ["exp", "iat", "iss", "sub", "aud"]})
        except jwt.PyJWTError as exc:
            raise OAuthError("invalid_grant", f"subject_token rejected: {exc}") from exc

    def authenticate_client(request: Request, form: dict[str, str]) -> str:
        cid, secret = form.get("client_id"), form.get("client_secret")
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            try:
                cid, _, secret = base64.b64decode(header[6:]).decode().partition(":")
            except ValueError as exc:
                raise OAuthError("invalid_client", "malformed basic credentials", 401) from exc
        expected = clients.get(cid or "")
        if not expected or not secret or not hmac.compare_digest(secret, expected):
            raise OAuthError("invalid_client", "client authentication failed", 401)
        return cid

    def password_grant(form: dict[str, str]) -> dict:
        if form.get("client_id") != CONSOLE_CLIENT:
            raise OAuthError("unauthorized_client", "password grant is only enabled for the demo console")
        user = DEMO_USERS.get(form.get("username", ""))
        if not user or not hmac.compare_digest(form.get("password", ""), user["password"]):
            raise OAuthError("invalid_grant", "invalid username or password")
        now = int(time.time())
        claims = {"iss": issuer, "sub": form["username"], "aud": AUD_CONCIERGE, "iat": now,
                  "exp": now + USER_TOKEN_TTL, "jti": uuid.uuid4().hex, "client_id": CONSOLE_CLIENT,
                  "scope": user["scope"], **{k: user[k] for k in USER_CLAIMS}}
        return {"access_token": sign(claims), "token_type": "Bearer", "expires_in": USER_TOKEN_TTL,
                "scope": user["scope"]}

    def token_exchange(client_id: str, form: dict[str, str], params: dict[str, list[str]]) -> dict:
        subject_token = form.get("subject_token")
        if not subject_token:
            raise OAuthError("invalid_request", "subject_token is required")
        if form.get("subject_token_type", ACCESS_TOKEN_TYPE) not in (ACCESS_TOKEN_TYPE, JWT_TOKEN_TYPE):
            raise OAuthError("invalid_request", "unsupported subject_token_type")
        audiences = params.get("audience", [])
        if len(audiences) != 1:
            raise OAuthError("invalid_target", "exactly one audience is required")
        target = audiences[0]
        if target not in EXCHANGE_POLICY.get(client_id, set()):
            raise OAuthError("invalid_target", f"client '{client_id}' may not request audience '{target}'")

        subject = verify_own(subject_token)
        subject_aud = subject["aud"] if isinstance(subject["aud"], list) else [subject["aud"]]
        if client_id not in subject_aud:
            raise OAuthError("invalid_grant", "only the audience of a token may exchange it")
        if _depth(subject.get("act")) >= MAX_DELEGATION_DEPTH:
            raise OAuthError("invalid_grant", "delegation chain too long")

        granted = set(subject.get("scope", "").split())
        requested = set(form.get("scope", "").split()) or granted
        if not requested <= granted:
            raise OAuthError("invalid_scope", "requested scope exceeds the subject token's scope")

        actor = {"sub": client_id}
        if subject.get("act"):
            actor["act"] = subject["act"]
        now = int(time.time())
        claims = {"iss": issuer, "sub": subject["sub"], "aud": target, "iat": now,
                  "exp": min(subject["exp"], now + EXCHANGED_TOKEN_TTL), "jti": uuid.uuid4().hex,
                  "client_id": client_id, "scope": " ".join(sorted(requested)), "act": actor,
                  **{k: subject[k] for k in USER_CLAIMS if k in subject}}
        return {"access_token": sign(claims), "issued_token_type": ACCESS_TOKEN_TYPE,
                "token_type": "Bearer", "expires_in": claims["exp"] - now, "scope": claims["scope"]}

    @app.post("/token")
    async def token(request: Request):
        params = parse_qs((await request.body()).decode(), keep_blank_values=True)
        form = {k: v[0] for k, v in params.items()}
        try:
            grant = form.get("grant_type")
            if grant == "password":
                body = password_grant(form)
            elif grant == TOKEN_EXCHANGE:
                body = token_exchange(authenticate_client(request, form), form, params)
            else:
                raise OAuthError("unsupported_grant_type", f"grant_type '{grant}' is not supported")
        except OAuthError as err:
            headers = {"WWW-Authenticate": "Basic"} if err.status == 401 else None
            return JSONResponse({"error": err.error, "error_description": err.description},
                                status_code=err.status, headers=headers)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @app.get("/.well-known/jwks.json")
    def jwks():
        return {"keys": [jwk]}

    metadata = {
        "issuer": issuer,
        "token_endpoint": f"{issuer}/token",
        "jwks_uri": f"{issuer}/.well-known/jwks.json",
        "grant_types_supported": ["password", TOKEN_EXCHANGE],
        "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
    }

    @app.get("/.well-known/openid-configuration")
    @app.get("/.well-known/oauth-authorization-server")
    def discovery():
        return metadata

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    return app
