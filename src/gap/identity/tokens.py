"""Verify bearer tokens and exchange them on behalf of the user (RFC 8693)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

import httpx
import jwt

from gap import telemetry
from gap.identity.actchain import ActChain, ChainError, DelegationPolicy
from gap.settings import settings

TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"  # noqa: S105 - OAuth URN
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105 - OAuth URN


class InvalidToken(Exception):
    """The token is missing, expired, forged or minted for someone else."""


@dataclass(frozen=True)
class Identity:
    """Who the request is for, and which services carried it here."""

    user: str
    roles: tuple[str, ...]
    region: str
    scopes: frozenset[str]
    actors: tuple[str, ...]  # nearest actor first
    claims: Mapping = field(repr=False)

    @property
    def via(self) -> str:
        return " <- ".join(self.actors) if self.actors else "direct"

    @property
    def chain(self) -> ActChain:
        """The full delegation path, oldest first: user, first actor, ..., current actor."""
        return ActChain(self.user, tuple(reversed(self.actors)))

    @property
    def channel(self) -> str:
        """The client the user signed in through (``support-console`` for the demo console)."""
        return str(self.claims.get("channel") or self.claims.get("client_id") or "")


def actor_chain(claims: Mapping) -> tuple[str, ...]:
    chain, act = [], claims.get("act")
    while isinstance(act, Mapping):
        chain.append(str(act.get("sub")))
        act = act.get("act")
    return tuple(chain)


def identity_from_claims(claims: Mapping) -> Identity:
    return Identity(
        user=str(claims["sub"]),
        roles=tuple(claims.get("roles", ())),
        region=str(claims.get("region", "")),
        scopes=frozenset(str(claims.get("scope", "")).split()),
        actors=actor_chain(claims),
        claims=dict(claims),
    )


def bearer_token(headers: Mapping[str, str]) -> str | None:
    value = headers.get("authorization") or headers.get("Authorization") or ""
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


class TokenVerifier:
    """Verify RS256 tokens against the issuer's JWKS for one audience.

    With ``delegation``, the token's ``act`` chain must also pass the delegation rules
    for this audience (length, allowed actors, shape), so a service does not have to
    trust that the issuer applied them.
    """

    def __init__(self, audience: str, issuer: str | None = None, jwks_url: str | None = None,
                 delegation: DelegationPolicy | None = None):
        self.audience = audience
        self.issuer = issuer or settings.issuer
        self.delegation = delegation
        self._jwks = jwt.PyJWKClient(jwks_url or settings.jwks_url, cache_keys=True, lifespan=300)

    def verify(self, token: str | None) -> Identity:
        if not token:
            raise InvalidToken("missing bearer token")
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=self.audience,
                                issuer=self.issuer, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except (jwt.PyJWTError, jwt.PyJWKClientError) as exc:
            raise InvalidToken(str(exc)) from exc
        return check_delegation(claims, self.audience, self.delegation)


def check_delegation(claims: Mapping, audience: str, delegation: DelegationPolicy | None) -> Identity:
    """Build the identity, refusing a chain the delegation rules don't allow (when rules are given)."""
    if delegation is not None:
        try:
            delegation.validate(claims, audience)
        except ChainError as exc:
            raise InvalidToken(f"delegation chain refused: {exc}") from exc
    return identity_from_claims(claims)


def _exchange_form(subject_token: str, audience: str, scope: str | None) -> dict[str, str]:
    form = {"grant_type": TOKEN_EXCHANGE, "subject_token": subject_token,
            "subject_token_type": ACCESS_TOKEN_TYPE, "audience": audience}
    if scope:
        form["scope"] = scope
    return form


def _exchange_result(resp: httpx.Response, audience: str) -> str:
    if resp.status_code != 200:
        raise InvalidToken(f"token exchange for '{audience}' failed: {resp.status_code} {resp.text}")
    return resp.json()["access_token"]


async def exchange_token(subject_token: str, audience: str, client_id: str, client_secret: str,
                         scope: str | None = None) -> str:
    """Swap a token we received for one addressed to ``audience``, on behalf of the same user."""
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.post(settings.token_url, data=_exchange_form(subject_token, audience, scope),
                                 auth=(client_id, client_secret), headers=telemetry.inject())
    return _exchange_result(resp, audience)


def exchange_token_sync(subject_token: str, audience: str, client_id: str, client_secret: str,
                        scope: str | None = None) -> str:
    """Blocking twin of :func:`exchange_token` for code that runs in a worker thread."""
    resp = httpx.post(settings.token_url, data=_exchange_form(subject_token, audience, scope),
                      auth=(client_id, client_secret), headers=telemetry.inject(), timeout=5.0)
    return _exchange_result(resp, audience)
