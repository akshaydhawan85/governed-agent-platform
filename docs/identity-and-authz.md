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

**The live tool path.** Each MCP server names the tool it serves when it asks the policy
service, for example `policy.decide(who, "orders.read", {"region": ...}, tool="orders.get_order")`.
The policy client then sends the token's scopes, its `channel` claim and its act chain
(oldest first) with the role and region. It uses the request's trace id as the session id.
`POST /v1/decide` with a `tool` runs `layered_decision`:

1. L4 decides first, exactly as before. If L4 refuses, its decision is the answer, with the
   same reason.
2. If L4 allows, all five layers must allow too. A refusal names the layer, for example
   `agent 'support-concierge' may not use refunds.request_refund (L3 agent session scope)`.
3. The obligations the server applies (regions for row filtering, document classifications,
   the refund limit) are L4's own, in L4's shape, narrowed by the other layers. The customer
   portal, for instance, cuts a supervisor's documents to `public`.
4. A record rule the server cannot apply refuses the call. L5's "own records only" on a list
   of orders is one: the orders server filters by region, not by customer.

`/v1/decide` without a `tool` is L4 alone, as before. The concierge's clearance lookup for
the output guard uses this form, because it asks about an action, not a tool call. The
policy client still fails closed: any error or timeout (2 s) is a refusal.
`POST /v1/authorize` runs the same layers for callers that can send the records, and it
returns the records the request may see.

**Defaults for inputs a call site does not have.** Each default is met with L4's grant, so
none of them can allow what L4 refuses:

| Missing input | Default | Effect |
|---|---|---|
| `channel` claim (tokens from an external IdP) | `support-console`, the one sign-in client | L1 offers every tool: no limit beyond L4 |
| act chain | no acting agent | L3 adds no limit on `/v1/decide`. `/v1/authorize` refuses instead. The in-repo IdP never issues a tool-server token without a chain |
| session id (tracing off) | the call is its own session | L3 grants the agent's current tools |
| data subject | none | L2 checks the signed-in customer's consent when there is one. Otherwise consent falls to each purpose's default (contract purposes are on), because the order records carry no customer ids |
| scopes | none | L2 refuses, as for any token without the tool's scope |

On today's paths these layers change no answer. `test_every_demo_call_gets_exactly_the_role_rules_answer`
compares the layered decision with L4's for every demo user and every tool call the demo
makes, including region and amount variations. `test_the_running_tool_servers_ask_all_five_layers`
shows the running servers refusing calls that L4 alone would allow: one with a token
narrowed to drop `kb:read` (L2), and one where the specialist lists orders (L3).

## Limits

- **Verifier-side chain checks are opt-in.** The IdP enforces the rules on every exchange.
  The MCP servers still check only the nearest actors, as before; passing
  `delegation=DEFAULT_POLICY` to their verifiers adds the full check.
- **Tokens are bearer tokens.** A stolen token works for its one audience until it expires.
  See the [threat model](threat-model.md).
- **The session registry is in memory, in one process.** Several policy service replicas
  would each freeze their own copy. A shared store is needed for that. The live path freezes
  per request (the trace id). Freezing across a whole console session needs the console's
  session id passed down the chain.
- **Consent is not filtered per record on the live path.** The order fixtures carry no
  customer ids, and the tool servers apply regions and classifications, not record rules.
  `/v1/authorize` with rows does filter per record.
- **On AgentCore**, the gateway's own actor id must be added to `GATEWAYS` in
  `gap.policy.layers`, or L3 would take the gateway for the acting agent.
