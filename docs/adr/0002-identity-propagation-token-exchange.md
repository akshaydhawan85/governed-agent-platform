# 0002. Carry the user's identity on every hop with token exchange

**Status:** accepted

## Context

An agent that calls tools with its own service credential can do anything that credential allows, for anyone who can talk to the agent. Row-level security, per-user limits and a useful audit trail all need the tool to know which *person* is asking, and which agents passed the request along.

Forwarding the user's own token to every service is not the answer either. Any service that receives it could replay it against any other service that trusts it.

## Decision

Use OAuth 2.0 Token Exchange (RFC 8693) at every hop:

- Each service accepts tokens for **its own audience only**.
- To call the next hop, a service exchanges the token it received for one minted for that hop. The user stays the subject (`sub`), the exchanging service is added to a nested `act` claim, and the scope can only narrow.
- The identity provider controls which client may request which audience. That table is the platform's call graph.
- Exchanged tokens live at most 5 minutes and never beyond the token they came from.

The gateway does the exchange for tool and agent calls (agentgateway `oauthTokenExchange`, or an AgentCore Identity credential provider), so tool servers never see a token meant for anyone else.

## Consequences

- Tool servers can make decisions on the real user (`sub`, `roles`, `region`) and on the path (`act`). That is how "refunds only through the refunds specialist" is enforced.
- Every audit line records the full chain, for example `via: [agent-gateway, refunds-specialist, agent-gateway, support-concierge]`.
- A replayed token fails at every hop but the one it was minted for. Tested by the `token-replay-*` probes.
- Every hop costs a round trip to the identity provider. Caching exchanged tokens per (subject token, audience) is the obvious optimisation and is not done here.
- The design depends on the IdP supporting token exchange with nested `act` claims. Not every IdP does; the deploy notes list the requirements.

## Alternatives considered

- **Service credentials plus a user-id header.** Any compromised hop can claim to be any user.
- **Forwarding the user's token unchanged.** No audience separation, and no record of which agents acted.
- **Signed internal headers (a gateway-minted JWT per call).** Works inside one gateway, but does not carry across the A2A hop to another agent without inventing a token service, which is what token exchange already is.
