"""Delegation chains (RFC 8693 section 4.1): who acted for the user, in what order, and who may.

A token issued by exchange names the user in ``sub`` and the services that carried the
request in nested ``act`` claims. The outermost ``act`` is the current actor; each
nested ``act`` is the actor before it::

    {"sub": "alice", "act": {"sub": "agent-gateway", "act": {"sub": "support-concierge"}}}

reads, oldest first: alice -> support-concierge -> agent-gateway.

:class:`DelegationPolicy` holds three rules. The identity provider applies them before it
extends a chain, and any verifier can apply them to a token it receives:

1. **Length.** A chain holds at most ``max_actors`` actors.
2. **Allowed actors per audience.** Every actor in the chain of a token for audience X
   must be listed for X. A new client that can reach the gateway still cannot appear in
   a chain that ends at the refunds tool, unless someone lists it there.
3. **Shape.** The chain must be a path the exchange rules could have produced: the first
   actor is the audience of a sign-in token, each later actor is an audience the one
   before it may request, the token's audience is one the current actor may request,
   and the token's ``client_id`` is the current actor. A chain that breaks this was not
   made by these rules, so it is refused even when its signature is valid.

The chain is identity data, not content: audit records and spans carry the actor ids.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from gap.settings import (
    AUD_CONCIERGE,
    AUD_GATEWAY,
    AUD_KNOWLEDGE_MCP,
    AUD_ORDERS_MCP,
    AUD_REFUNDS_AGENT,
    AUD_REFUNDS_MCP,
)

MAX_ACTORS = 5
# The public client the demo console signs users in through.
SIGN_IN_CLIENTS = frozenset({"support-console"})

# Which audiences each confidential client may request through token exchange.
EXCHANGE: dict[str, frozenset[str]] = {
    AUD_CONCIERGE: frozenset({AUD_GATEWAY}),
    AUD_REFUNDS_AGENT: frozenset({AUD_GATEWAY}),
    AUD_GATEWAY: frozenset({AUD_ORDERS_MCP, AUD_REFUNDS_MCP, AUD_KNOWLEDGE_MCP, AUD_REFUNDS_AGENT}),
}

# Which actors may appear anywhere in the chain of a token for each audience.
# The refunds specialist may not appear in a chain that ends at itself, so it can't
# loop back to itself through the gateway.
_AGENTS = frozenset({AUD_CONCIERGE, AUD_GATEWAY, AUD_REFUNDS_AGENT})
ALLOWED_ACTORS: dict[str, frozenset[str]] = {
    AUD_GATEWAY: _AGENTS,
    AUD_REFUNDS_AGENT: frozenset({AUD_CONCIERGE, AUD_GATEWAY}),
    AUD_ORDERS_MCP: _AGENTS,
    AUD_KNOWLEDGE_MCP: _AGENTS,
    AUD_REFUNDS_MCP: _AGENTS,
}


class ChainError(Exception):
    """A delegation chain is malformed, too long, or names an actor the rules don't allow."""


@dataclass(frozen=True)
class ActChain:
    """The user and the actors that carried a request, oldest first."""

    subject: str
    actors: tuple[str, ...] = ()

    @classmethod
    def from_claims(cls, claims: Mapping[str, Any]) -> ActChain:
        nearest_first: list[str] = []
        act = claims.get("act")
        while act is not None:
            if not isinstance(act, Mapping) or not isinstance(act.get("sub"), str) or not act["sub"]:
                raise ChainError("malformed act claim")
            nearest_first.append(act["sub"])
            act = act.get("act")
            if len(nearest_first) > 64:  # a forged token can nest without end; stop reading early
                raise ChainError("delegation chain too long")
        return cls(str(claims.get("sub", "")), tuple(reversed(nearest_first)))

    @property
    def current(self) -> str | None:
        return self.actors[-1] if self.actors else None

    @property
    def path(self) -> tuple[str, ...]:
        """``(user, first actor, ..., current actor)``."""
        return (self.subject, *self.actors)

    def extend(self, actor: str) -> ActChain:
        return ActChain(self.subject, (*self.actors, actor))

    def to_claim(self) -> dict | None:
        """The nested ``act`` claim, current actor outermost."""
        claim: dict | None = None
        for actor in self.actors:
            claim = {"sub": actor, **({"act": claim} if claim else {})}
        return claim

    def __len__(self) -> int:
        return len(self.actors)


@dataclass(frozen=True)
class DelegationPolicy:
    exchange: Mapping[str, frozenset[str]] = field(default_factory=lambda: dict(EXCHANGE))
    allowed_actors: Mapping[str, frozenset[str]] = field(default_factory=lambda: dict(ALLOWED_ACTORS))
    sign_in_audiences: frozenset[str] = frozenset({AUD_CONCIERGE})
    sign_in_clients: frozenset[str] = SIGN_IN_CLIENTS
    max_actors: int = MAX_ACTORS

    def may_request(self, client: str, audience: str) -> bool:
        return audience in self.exchange.get(client, frozenset())

    def check_actors(self, chain: ActChain, audience: str) -> None:
        """Rules 1 and 2: length, and every actor allowed for ``audience``."""
        if len(chain) > self.max_actors:
            raise ChainError("delegation chain too long")
        allowed = self.allowed_actors.get(audience, frozenset())
        for actor in chain.actors:
            if actor not in allowed:
                raise ChainError(f"actor '{actor}' may not act for audience '{audience}'")

    def check_shape(self, chain: ActChain, audience: str, client_id: str | None) -> None:
        """Rule 3: the chain is a path the exchange rules could have produced."""
        if not chain.actors:
            if client_id not in self.sign_in_clients or audience not in self.sign_in_audiences:
                raise ChainError("a token without an act chain must be a sign-in token")
            return
        if chain.actors[0] not in self.sign_in_audiences:
            raise ChainError(f"chain starts at '{chain.actors[0]}', which no user signs in to")
        for before, after in zip(chain.actors, chain.actors[1:], strict=False):
            if not self.may_request(before, after):
                raise ChainError(f"'{before}' cannot hand a request to '{after}'")
        if not self.may_request(chain.actors[-1], audience):
            raise ChainError(f"'{chain.actors[-1]}' may not request audience '{audience}'")
        if client_id != chain.actors[-1]:
            raise ChainError("client_id does not match the current actor")

    def validate(self, claims: Mapping[str, Any], audience: str) -> ActChain:
        """Every rule, for a token received by ``audience``. Returns the chain."""
        chain = ActChain.from_claims(claims)
        self.check_actors(chain, audience)
        self.check_shape(chain, audience, claims.get("client_id"))
        return chain

    def extend(self, subject_claims: Mapping[str, Any], client: str, target: str) -> ActChain:
        """Check the subject token's chain as it arrived at ``client``, then the chain ``client`` would create."""
        chain = self.validate(subject_claims, client)
        if not self.may_request(client, target):
            raise ChainError(f"client '{client}' may not request audience '{target}'")
        extended = chain.extend(client)
        self.check_actors(extended, target)
        return extended


DEFAULT_POLICY = DelegationPolicy()
