# 0006. Carry the whole delegation chain in nested `act` claims

**Status:** accepted

## Context

[ADR 0002](0002-identity-propagation-token-exchange.md) set up token exchange: every hop gets a
token for exactly one audience, with the user in `sub`. Each exchange already nested the
previous `act`, but nothing checked the chain as a whole:

- The IdP checked each hop alone: may this client ask for that audience, and is the chain
  shorter than the depth limit? It did not check which actors a chain may contain for a
  given audience. A newly registered client that could reach the gateway could appear in the
  chain of a refund.
- The chain had no shape check. A token signed by the IdP but made outside the exchange rules
  (a misconfigured client, a future code path that skips a step) would pass every
  per-hop check that still ran downstream.
- Verifiers read only the nearest actors (`Identity.actors`), and the audit log recorded the
  tool's view, not the IdP's.
- With A2A 1.0 delegation ([ADR 0005](0005-a2a-version.md)) the refund path has five
  parties: the concierge, the gateway, the specialist, the gateway again, and the refunds tool.
  Answering "who touched this refund" needs the whole chain at every hop.

## Decision

- **RFC 8693 §4.1 nested `act`, built only by the IdP.** The IdP extends the chain from the
  subject token. A caller cannot supply an actor token (`actor_token` is refused), so the
  chain cannot be asserted, only accumulated.
- **One policy object, `DelegationPolicy`, used by the IdP and by any verifier.** It holds
  three rules: a maximum length (5 actors), the actors allowed in a chain for each audience,
  and the shape rule (the chain must be a path the exchange table could have produced, and
  `client_id` must be the current actor). The IdP applies it before it signs. A verifier can
  apply the same object to a token it receives, so a forged or out-of-policy chain is refused
  even when the signature is valid.
- **The chain is identity data.** `Identity.chain` (oldest first) is available to every
  verifier. Audit records and spans carry actor ids. They never carry content.
- **The sign-in channel travels with the chain** (`channel` claim), so authorization layers
  can tell the support console from another front end at any hop.
- **Every exchange is audited by the IdP**, allowed or refused, with the chain and the reason.

## Alternatives considered

- **Opaque tokens with introspection.** Every service would ask the IdP about every token.
  The chain would be central and current, but every hop would add a network call to the IdP,
  and an IdP outage would become an outage of every tool. Rejected for this platform. It is a
  reasonable choice where revocation must be instant.
- **A custom `delegation` claim (a flat list).** Easier to read, but non-standard. Libraries
  and gateways that understand RFC 8693 already read nested `act`. Rejected.
- **Let each service add itself to the chain** (the service signs the outer `act`). This needs
  a key per service and chained signatures, which is much more machinery for the same answer
  while the IdP is trusted to issue all tokens. Rejected for now.

## Consequences

- A new agent cannot take part in a delegation until it is listed in `ALLOWED_ACTORS` for each
  audience it would reach, and in `EXCHANGE` for each hop. Adding an agent is a reviewed
  change to one table.
- Tokens grow by a few dozen bytes per hop. With at most 5 actors this is negligible.
- The refund token shows all four actors, so the refund's audit record, the IdP's exchange
  records and the trace can be joined on the chain and the trace id.
- Verifier-side checks are opt-in (`TokenVerifier(..., delegation=DEFAULT_POLICY)`). The IdP
  check runs on every exchange. Turning on the verifier check in every service is a follow-up.
- Tested by `tests/test_actchain.py`. The tests cover forged chains (bad signature, and
  IdP-signed chains that break each rule), an actor not allowed for an audience, a chain that
  is too long, and the live A2A 1.0 refund path through agentgateway.
