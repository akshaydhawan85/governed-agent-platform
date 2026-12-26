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
   The chain is checked before it is extended (``gap.identity.actchain``): its length,
   the actors allowed for the requested audience, and that it is a path these rules
   could have produced. A caller cannot name its own actor: ``actor_token`` is refused.
5. The exchanged token never outlives the token it came from.

Every exchange, allowed or refused, writes one audit record with the actor ids of the
chain and nothing else.

Not for production: there are no refresh tokens and no MFA, and the demo users have
fixed passwords.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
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
from gap.identity.actchain import DEFAULT_POLICY, EXCHANGE, MAX_ACTORS, ActChain, ChainError, DelegationPolicy
from gap.privacy import audit
from gap.settings import AUD_CONCIERGE, read_secret, settings

TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"  # noqa: S105 - OAuth URN
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105 - OAuth URN
JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"  # noqa: S105 - OAuth URN

USER_TOKEN_TTL = 15 * 60
EXCHANGED_TOKEN_TTL = 5 * 60
MAX_DELEGATION_DEPTH = MAX_ACTORS
# Audience of the consent and data-subject-request endpoints on the policy service.
AUD_PRIVACY = "privacy-api"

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

# Public client used by the demo console to sign users in. It may ask for a token for
# the concierge (the default) or for the privacy endpoints (RFC 8707 ``resource``).
CONSOLE_CLIENT = "support-console"
CONSOLE_AUDIENCES = (AUD_CONCIERGE, AUD_PRIVACY)

# Which audiences each confidential client may request through token exchange.
EXCHANGE_POLICY: dict[str, frozenset[str]] = EXCHANGE

USER_CLAIMS = ("name", "roles", "region")
# Copied unchanged from the subject token on every exchange. ``channel`` is the client the
# user signed in through, so services far down the chain still know where a request began.
COPIED_CLAIMS = (*USER_CLAIMS, "channel")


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


def create_app(clients: dict[str, str] | None = None, issuer: str | None = None, *,
               delegation: DelegationPolicy | None = None, private_key: rsa.RSAPrivateKey | None = None,
               audit_sink: audit.Sink | None = None) -> FastAPI:
    """Build the IdP. ``clients`` maps confidential client ids to secrets.

    ``delegation`` replaces the default exchange and actor rules (tests use it to add a
    client or shorten the chain limit); ``audit_sink`` receives each exchange record.
    """
    issuer = issuer or settings.issuer
    policy = delegation or DEFAULT_POLICY
    if clients is None:
        clients = {cid: read_secret(cid) for cid in policy.exchange}
    record = audit_sink or audit.file_sink
    key = private_key or _load_or_create_key()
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
        audience = form.get("resource") or form.get("audience") or AUD_CONCIERGE
        if audience not in CONSOLE_AUDIENCES:
            raise OAuthError("invalid_target", f"the console may not sign in to '{audience}'")
        now = int(time.time())
        claims = {"iss": issuer, "sub": form["username"], "aud": audience, "iat": now,
                  "exp": now + USER_TOKEN_TTL, "jti": uuid.uuid4().hex, "client_id": CONSOLE_CLIENT,
                  "channel": CONSOLE_CLIENT, "scope": user["scope"], **{k: user[k] for k in USER_CLAIMS}}
        return {"access_token": sign(claims), "token_type": "Bearer", "expires_in": USER_TOKEN_TTL,
                "scope": user["scope"]}

    def token_exchange(client_id: str, form: dict[str, str], params: dict[str, list[str]],
                       seen: dict) -> dict:
        subject_token = form.get("subject_token")
        if not subject_token:
            raise OAuthError("invalid_request", "subject_token is required")
        if form.get("subject_token_type", ACCESS_TOKEN_TYPE) not in (ACCESS_TOKEN_TYPE, JWT_TOKEN_TYPE):
            raise OAuthError("invalid_request", "unsupported subject_token_type")
        if form.get("actor_token") or form.get("actor_token_type"):
            # The actor is always the authenticated client. Accepting a caller-supplied actor
            # token would let a client write someone else's name into the chain.
            raise OAuthError("invalid_request", "actor_token is not accepted; the actor is the authenticated client")
        audiences = params.get("audience", [])
        if len(audiences) != 1:
            raise OAuthError("invalid_target", "exactly one audience is required")
        target = seen["audience"] = audiences[0]
        if not policy.may_request(client_id, target):
            raise OAuthError("invalid_target", f"client '{client_id}' may not request audience '{target}'")

        subject = verify_own(subject_token)
        seen["user"] = subject["sub"]
        subject_aud = subject["aud"] if isinstance(subject["aud"], list) else [subject["aud"]]
        if client_id not in subject_aud:
            raise OAuthError("invalid_grant", "only the audience of a token may exchange it")
        try:
            seen["chain"] = list(ActChain.from_claims(subject).actors)
            chain = policy.extend(subject, client_id, target)
        except ChainError as exc:
            raise OAuthError("invalid_grant", str(exc)) from exc
        seen["chain"] = list(chain.actors)

        granted = set(subject.get("scope", "").split())
        requested = set(form.get("scope", "").split()) or granted
        if not requested <= granted:
            raise OAuthError("invalid_scope", "requested scope exceeds the subject token's scope")

        now = int(time.time())
        claims = {"iss": issuer, "sub": subject["sub"], "aud": target, "iat": now,
                  "exp": min(subject["exp"], now + EXCHANGED_TOKEN_TTL), "jti": uuid.uuid4().hex,
                  "client_id": client_id, "scope": " ".join(sorted(requested)), "act": chain.to_claim(),
                  **{k: subject[k] for k in COPIED_CLAIMS if k in subject}}
        return {"access_token": sign(claims), "issued_token_type": ACCESS_TOKEN_TYPE,
                "token_type": "Bearer", "expires_in": claims["exp"] - now, "scope": claims["scope"]}

    def audit_exchange(client_id: str, seen: dict, error: OAuthError | None) -> None:
        """One record per exchange by an authenticated client: actor ids and the outcome, nothing else."""
        entry = {"event": "idp.token_exchange", "user": seen.get("user"), "client": client_id,
                 "audience": seen.get("audience"), "chain": seen.get("chain", []), "allowed": error is None}
        if error is not None:
            entry.update(error=error.error, reason=error.description[:200])
        try:
            record(entry)
        except Exception:  # noqa: BLE001 - an audit failure must not turn into an outage of sign-in
            logging.getLogger(__name__).exception("audit write failed")

    @app.post("/token")
    async def token(request: Request):
        params = parse_qs((await request.body()).decode(), keep_blank_values=True)
        form = {k: v[0] for k, v in params.items()}
        try:
            grant = form.get("grant_type")
            if grant == "password":
                body = password_grant(form)
            elif grant == TOKEN_EXCHANGE:
                client_id = authenticate_client(request, form)
                seen: dict = {}
                try:
                    body = token_exchange(client_id, form, params, seen)
                except OAuthError as err:
                    audit_exchange(client_id, seen, err)
                    raise
                audit_exchange(client_id, seen, None)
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
