# Delegated identity and layered authorization

Two questions come up at every hop of a request: **who is asking**, and **what may this
request do**. This page covers the answer to both: an act chain that records every service
that carried the request, and five authorization layers that can each only narrow what the
request may do.

Code: `src/gap/identity/actchain.py`, `src/gap/identity/idp.py`, `src/gap/identity/tokens.py`,
`src/gap/policy/layers.py`. Tests: `tests/test_actchain.py`, `tests/test_authz_layers.py`.
Decision record: [ADR 0006](adr/0006-act-chain-delegated-identity.md).

## The act chain

A user signs in once. Every later token is made by [RFC 8693](https://www.rfc-editor.org/rfc/rfc8693)
token exchange, and the identity provider (IdP) records each exchange in a nested `act`
claim (section 4.1). The outermost `act` is the current actor; each nested `act` is the
one before it. The user stays in `sub` the whole way.

A refund takes four exchanges. The token that reaches the refunds tool reads:

```json
{
  "sub": "alice", "aud": "refunds-mcp", "client_id": "agent-gateway", "channel": "support-console",
  "act": {"sub": "agent-gateway",
          "act": {"sub": "refunds-specialist",
                  "act": {"sub": "agent-gateway",
                          "act": {"sub": "support-concierge"}}}}
}
```

Oldest first, that is alice → support-concierge → agent-gateway → refunds-specialist →
agent-gateway. `Identity.chain` gives a verifier this list; `Identity.actors` gives the
same actors nearest first, as before.

```mermaid
sequenceDiagram
    autonumber
    participant U as Alice (support-console)
    participant I as IdP
    participant C as Concierge
    participant G as agentgateway
    participant S as Refunds specialist
    participant R as Refunds MCP server
    U->>I: sign in (resource = support-concierge)
    I-->>U: token, no act, channel = support-console
    U->>C: /chat
    C->>I: exchange for agent-gateway
    I-->>C: act chain [concierge]
    C->>G: A2A 1.0 SendStreamingMessage (route to the specialist)
    G->>I: exchange for refunds-specialist
    I-->>G: act chain [concierge, gateway]
    G->>S: SendStreamingMessage
    S->>I: exchange for agent-gateway
    I-->>S: act chain [concierge, gateway, specialist]
    S->>G: tools/call request_refund
    G->>I: exchange for refunds-mcp
    I-->>G: act chain [concierge, gateway, specialist, gateway]
    G->>R: tools/call, with the full chain
    Note over I: every exchange: length, allowed actors and shape checked,<br/>one content-free audit record written
```

### Rules the IdP enforces

`DelegationPolicy` holds the rules. The IdP applies them before it extends a chain, and any
verifier can apply the same object to a token it receives (`TokenVerifier(..., delegation=DEFAULT_POLICY)`).

| Rule | What it says | Refusal |
|---|---|---|
| Length | A chain holds at most 5 actors (`MAX_ACTORS`) | `delegation chain too long` |
| Allowed actors per audience | Every actor in a chain for audience X must be listed for X (`ALLOWED_ACTORS`). The specialist is not listed for its own audience, so it cannot loop back to itself through the gateway | `actor 'X' may not act for audience 'Y'` |
| Shape | The chain must be a path the exchange rules could have produced: the first actor is a sign-in audience, each later actor is an audience the one before may request (`EXCHANGE`), and `client_id` is the current actor | `'A' cannot hand a request to 'B'`, `client_id does not match the current actor` |
| No caller-supplied actor | `actor_token` is refused: the IdP builds the chain from the subject token alone | `invalid_request` |

The shape rule matters because it catches a chain that is signed but was never produced by
the rules. One example is a token minted by a misconfigured client, or by a future code path
that skips a check. Such a token is refused even though its signature is valid.

### What is recorded

Each exchange writes one audit record, `idp.token_exchange`, with the user, the client, the
audience, the chain (actor ids) and the outcome. Refused exchanges are recorded too, with the
reason. The audit writer (`gap.privacy.audit`) accepts only an allow-list of fields, and
refuses free text, so a record cannot carry a prompt or a reply.

The sign-in channel (`channel: support-console`) is copied into every exchanged token, so
the layers below know which front end the request started from.

## Five layers that only narrow

`gap.policy.layers.authorize` asks five layers about a request. Each layer looks at the
request on its own and returns a `Grant`. A grant holds the tools it permits, the regions,
classifications and refund limit it permits, and rules that each record must pass.

| Layer | Decides from | Example refusal |
|---|---|---|
| L1 channel | `channels:` in `policies.yaml`: the tools a sign-in channel offers, and the document classes it may show | `channel 'customer-portal' does not offer refunds.request_refund` |
| L2 subject and consent | the token's scopes, and the data subject's consent for the tool's purpose (`tools:` table) | `the customer has not agreed to 'conversation-memory'` |
| L3 agent session scope | `agents:` in `policies.yaml`, **frozen when the session starts** | `agent 'support-concierge' did not have refunds.request_refund when this session started` |
| L4 tool policy | the existing per-tool policy engine (`PolicyEngine.decide`): roles, regions, classifications, refund limits | `refund 800.00 exceeds your limit of 100.00; escalate to a supervisor` |
| L5 data | which records: the policy's region, and a customer's own records for tools marked `records: customer` | `a customer may only see their own records` |

The grants are combined with `Grant.meet`, and `meet` only ever narrows:

- sets of tools, regions and classifications are intersected
- the refund limit is the lower of the two
- record rules are added together (a record must pass all of them)

So the result of N layers is never more permissive than the result of any N−1 of them, in any
order. `test_adding_any_layer_never_grants_more` checks this on random layers and requests (a
seeded property test, 2,000 cases).

The first layer after which the tool is no longer allowed is named in the decision
(`denied_by`), so a refusal can be traced to one layer.

### Frozen session scope (L3)

The first call of a session records the agent's tools under the policy at that moment. A
later relaxation of the policy adds nothing to a running session. A later tightening still
removes tools, because L3 grants the frozen set intersected with the current one. Sessions
expire after 8 hours, and the registry holds at most 10,000 of them.

### Consent revoked mid-session (L2)

L2 asks the consent registry on every call, and it also adds a record rule, so rows about
a customer who has revoked consent are filtered out of a result. A revoke takes effect on
the next call (see [privacy](privacy.md)).

### Where the layers run

`POST /v1/authorize` on the policy service runs all five layers and returns the decision,
the layer trace and, if rows were sent, the rows the request may see. `POST /v1/decide`
(L4 alone) is unchanged, and the MCP servers still call it. Moving them to `/v1/authorize`
is the next step.

## Limits

- **Verifier-side chain checks are opt-in.** The IdP enforces the rules on every exchange.
  The MCP servers still check only the nearest actors, as before; passing
  `delegation=DEFAULT_POLICY` to their verifiers adds the full check.
- **Tokens are bearer tokens.** A stolen token works for its one audience until it expires.
  See the [threat model](threat-model.md).
- **The session registry is in memory, in one process.** Several policy service replicas
  would each freeze their own copy. A shared store is needed for that.
