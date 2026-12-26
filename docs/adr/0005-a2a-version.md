# 0005. Speak A2A 1.0 between agents

**Status:** accepted

## Context

The concierge and the refunds specialist talked A2A 0.3 (`message/send`, `kind`-tagged parts, a card with one `url`), pinned as `a2a-sdk>=0.3,<0.4` on the belief that Strands and the AgentCore SDK required it. Verified delegation needs things 0.3 made awkward: the task id while the task runs, so it can be cancelled explicitly, and per-request metadata that carries the delegation depth and deadline. A2A 1.0 is out, and staying on 0.3 means every later migration gets bigger.

What was checked, on 2026-12-26:

| Check | Result |
|---|---|
| `pip index versions a2a-sdk` | 1.0.0 to 1.4.1 published; 0.3.26 is the last 0.3 |
| strands-agents 1.71.0, core requirements | no a2a-sdk at all; only its optional `[a2a]` extra pins `a2a-sdk<0.4`. This repository does not use that extra: it calls the A2A SDK directly |
| bedrock-agentcore 1.30.0, core requirements | no a2a-sdk; extras `a2a` (`<0.4`) and `a2a-v1` (`>=1.0.1,<2`). The repository's `agentcore` extra asks for neither |
| `pip check` with a2a-sdk 1.4.1, strands-agents 1.71.0, mcp 1.30.0 | no broken requirements |
| agentgateway v1.8.1, `a2a: {}` route policy | proxies `SendMessage`, `SendStreamingMessage` (server-sent events), `GetTask` and `CancelTask`; passes message metadata through; rewrites `supportedInterfaces[].url` in a 1.0 card to the gateway's own route |
| Full test suite, including the governance evals through agentgateway | passes on a2a-sdk 1.4.1 |

So the old pin was not forced by any dependency this repository uses.

## Decision

- **Upgrade to `a2a-sdk[http-server]>=1.4,<2`** (1.4.1 is what the tests ran on) and use the 1.0 wire names: methods `SendStreamingMessage`, `CancelTask` and `GetTask`, the `A2A-Version: 1.0` header, role `ROLE_USER`, task states `TASK_STATE_*`, parts as `{"text": ...}` or `{"data": ...}`, and a card with `supportedInterfaces` and `securityRequirements`.
- **1.0 only.** The specialist does not turn on the SDK's 0.3 compatibility mode, so there is one protocol on the wire and no doubt about which version ran. A 0.3 caller gets "version not supported".
- **The wire format lives in one module**, `src/gap/agents/a2a_client.py`. The delegation layer above it deals in plain dicts and a `TaskOutcome`, so a later protocol change, or a fallback, touches one file.
- **Streaming for every delegation.** The first streamed event carries the task id, so the caller can send `CancelTask` while the task runs. Polling `GetTask` would also work, but would spend the gateway's per-user rate limit on the A2A route.

## Consequences

- The specialist's server code moved to the 1.x SDK: protobuf types, `DefaultRequestHandler` with the card, Starlette routes from `create_agent_card_routes` and `create_jsonrpc_routes`. It must enqueue a `Task` before any status update.
- Tasks are stored per user: the SDK's task store is keyed by the A2A user, which is now the token's subject. One user cannot read or cancel another's task.
- `strands-agents[a2a]` still pins `a2a-sdk<0.4`, so Strands' own A2A server and client cannot be installed next to this repository until Strands moves to 1.x.
- **Not verified here: the AgentCore path.** The refunds agent's runtime forwards only the `Authorization` header (`request_header_allowlist` in the Terraform). If the `A2A-Version` header does not reach the container, the 1.x server reads the request as 0.3 and refuses the 1.0 method names. Before deploying, either allowlist the header (if AgentCore permits it) or turn on the SDK's 0.3 compatibility on the specialist, as the AgentCore SDK's own A2A glue does, and send 0.3 names from `a2a_client.py`.

## Alternatives considered

- **Stay on 0.3 behind an adapter.** No dependency required it, and it would have meant writing the cancel and metadata handling twice.
- **Accept both 0.3 and 1.0 on the specialist.** Useful during a migration with outside callers. Here the only caller is the concierge, which moves in the same change, so it would only add a second protocol to test and secure.
- **Use the A2A SDK's client instead of plain HTTP.** It would hide the wire format, which this repository shows on purpose, and tie the delegation layer to SDK types.
