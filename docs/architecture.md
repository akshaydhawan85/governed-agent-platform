# Architecture

## Components

| Service | Local port | Role | Accepts tokens for |
|---|---|---|---|
| Identity provider (`gap.identity.idp`) | 9000 | Signs users in; exchanges tokens (RFC 8693); serves JWKS | — |
| Policy service (`gap.policy.service`) | 9100 | Decides *which rows* and *how much*; default deny | — (internal) |
| Orders MCP server | 9201 | `list_orders`, `get_order` | `orders-mcp` |
| Refunds MCP server | 9202 | `request_refund` | `refunds-mcp` |
| Knowledge MCP server | 9203 | `search_docs`, filtered by the user's rights ([details](permission-aware-rag.md)) | `knowledge-mcp` |
| Refunds specialist (A2A) | 9300 | Agent that may issue refunds | `refunds-specialist` |
| Concierge | 8080 | The agent users talk to | `support-concierge` |
| agentgateway | 3000 | `/mcp` for tools, `/a2a/refunds` for the agent | `agent-gateway` |

Every service verifies the token itself, even behind the gateway. A token is minted for one audience, so a token stolen at one hop fails at every other.

## Two layers of authorization

```mermaid
flowchart LR
    subgraph gateway["agentgateway: which tools"]
        J[jwtAuth<br/>aud = agent-gateway] --> A[CEL rules<br/>tool × scope × actor] --> R[rate limit<br/>per user]
    end
    subgraph tool["tool server: which data"]
        V[verify JWT<br/>aud = orders-mcp] --> S[scope and actor check] --> P[policy service<br/>region, status, limit]
    end
    R -- "token exchange<br/>aud = orders-mcp" --> V
```

- **The gateway** decides who may use which tool. Its rules see only the token and the tool name. A caller who may not use a tool is never shown it, and a call to it fails as if the tool did not exist.
- **The policy service** decides what a permitted call may touch. It sees the data: an order's region and status, and the refund amount. It returns obligations (for example `regions: [EU]`), and the orders server applies them as a filter.

Each layer is complete for its own question, so neither trusts the other to have asked it.

## Tokens on each hop

| Hop | Who exchanges | Audience | `act` chain on arrival |
|---|---|---|---|
| user → concierge | — (sign-in) | `support-concierge` | — |
| concierge → gateway | concierge | `agent-gateway` | concierge |
| gateway → orders MCP | gateway | `orders-mcp` | gateway, concierge |
| gateway → refunds specialist | gateway | `refunds-specialist` | gateway, concierge |
| specialist → gateway | specialist | `agent-gateway` | specialist, gateway, concierge |
| gateway → refunds MCP | gateway | `refunds-mcp` | gateway, specialist, gateway, concierge |

Rules the identity provider applies to every exchange:

- Only the client a token was issued to (its audience) may exchange it.
- Each client may ask only for the audiences listed for it.
- `sub`, `roles` and `region` are copied unchanged. `scope` can be narrowed, never widened.
- The new token expires at the subject token's expiry or in 5 minutes, whichever comes first. User tokens last 15 minutes.
- Delegation chains deeper than 5 are refused.

## Failure behaviour

| Failure | Result |
|---|---|
| Policy service unreachable or returns an error | deny, with the reason in the audit line |
| Token exchange refused (wrong audience, scope or client) | concierge returns 403; the gateway refuses the call |
| Gateway unreachable, or it refuses the MCP session | concierge returns 503 |
| A user without `refunds:request` asks for a refund | gateway refuses the A2A call (403) before any agent runs |
| Rate limit reached | tool call refused; the agent reports it |

## Audit

The refunds and orders servers write one JSON line per decision: the user, the full `via` chain, the arguments and the outcome. Locally the lines go to `.local/audit.jsonl`; on AgentCore they go to stdout and CloudWatch Logs.

## Tracing

One trace per chat turn, started by the concierge and continued by every other service ([ADR 0004](adr/0004-one-trace-per-request.md)).

| Hop | How the trace crosses it | Spans on the far side |
|---|---|---|
| concierge → IdP (token exchange) | `traceparent` header | `POST /token` |
| concierge → gateway → refunds specialist (A2A) | `traceparent` header, forwarded by agentgateway | `POST /`, then the specialist's GenAI spans |
| agent → gateway → MCP server | `traceparent` in the MCP request's `_meta`, forwarded by agentgateway | `tools/call <tool>` |
| MCP server → policy service | `traceparent` header | `policy.decide <action>`, `POST /v1/decide` |

The audit line for a decision carries the trace id. Spans record user, roles, actor chain and decisions; message text and tool arguments are redacted.

## The same design on AgentCore

AgentCore Runtime hosts the four services from one image (`GAP_SERVICE` selects the role), and AgentCore Gateway replaces agentgateway for MCP. Token exchange at the gateway is done by an AgentCore Identity OAuth2 credential provider. See [deploy/agentcore/README.md](../deploy/agentcore/README.md) for the differences.
