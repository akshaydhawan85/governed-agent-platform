# Verified multi-agent delegation

The concierge hands work to specialist agents over A2A 1.0. Three rules hold for every request, and code enforces each one, not the model:

1. **No permission, no tool.** The concierge asks each specialist for its Agent Card *with the user's own token*. A specialist whose card this user cannot fetch is never offered to the model, so no prompt can make the model call it.
2. **Delegation is bounded.** A specialist may not delegate further, a request may delegate at most six times, and deadlines nest: one specialist call fits inside one delegation, which fits inside the request. When the request runs out of time or the client cancels, every running specialist task is cancelled with A2A `CancelTask`.
3. **Answers are checked, not trusted.** A specialist returns facts with the tool call each one came from. Code checks that the call succeeded and that the value is in its result. The final answer's confidence, and its lists of who was consulted, who was unavailable and what is missing, come from the delegation log, never from model text.

Code: [`delegation.py`](../src/gap/agents/delegation.py) (discovery, guard, final answer), [`grounding.py`](../src/gap/agents/grounding.py) (budget and verifier), [`specialist.py`](../src/gap/agents/specialist.py) (the A2A server side), [`a2a_client.py`](../src/gap/agents/a2a_client.py) (the only module that knows the wire format; see [ADR 0005](adr/0005-a2a-version.md)).

## One delegated request

```mermaid
sequenceDiagram
    autonumber
    participant U as Alice
    participant C as Concierge
    participant G as agentgateway
    participant S as Refunds specialist
    participant T as Refunds MCP tool

    U->>C: "Refund $50 on ORD-1001" + token
    C->>G: GET agent card (Alice's gateway token)
    G->>S: same, token exchanged for aud=refunds-specialist
    S-->>C: card (cached 60 s for Alice only, a 401 or 403 is never cached)
    Note over C: one tool per card Alice may see,<br/>built for this request only
    C->>C: model calls delegate_refund (1 of 6 allowed)
    C->>G: SendStreamingMessage, metadata {depth: 1, deadlineMs}
    G->>S: forwarded (scope check, rate limit, token exchange)
    S->>S: depth ≤ 1? deadline = min(own, caller's)
    S-->>C: first event: task id (now cancellable)
    S->>T: request_refund (budget: 12 calls, 10 turns)
    T-->>S: result, tagged [source: refunds_request_refund#1]
    S->>S: model drafts {answer, facts, confidence}<br/>code verifies each fact against the call it names
    S-->>C: artifact: checked answer
    C->>C: confidence = min over specialists<br/>consulted / unavailable / gaps from the log
    C-->>U: reply + answer {confidence, consulted, unavailable, gaps, facts, flagged}

    alt request deadline, POST /chat/cancel, or the client disconnects
        C->>G: CancelTask(task id)
        G->>S: CancelTask
        S->>S: run stops at its next step
    end
```

## Discovery, per user

The concierge knows its specialists from configuration (name and URL). For each request it fetches each card with the token it will use to call that specialist, which names the user. The gateway's card route now requires a valid gateway token and exchanges it for the specialist's audience, and the specialist checks the token itself, as every service here does.

| Rule | Why |
|---|---|
| Cards are cached 60 s per (user, agent) | One card fetch per user per minute, not per message. The cost: a permission removed now is still honoured for up to a minute |
| A refusal (401, 403) or an error is never cached | A permission granted a moment ago works on the next request, and a passing outage does not hide an agent for a minute |
| One user's cache entry is never used for another | The card is the answer to "may *this* user see this agent?" |
| The card's own URL is not used | Where the user's token goes is configuration, not something a card can redirect |
| A card must offer JSON-RPC at protocol 1.x with streaming | Otherwise the agent is left out rather than called in a way it does not support |
| Card text in the tool description is capped | It is input to the model |

The tool for each card is built for this request only. It is named `ask_<agent>`, except the refunds specialist's, which keeps its established name `delegate_refund` because the governance evals and the eval gate assert it. Its input is `request` (plain words) plus any structured fields (`order_id`, `amount`), which travel as a data part.

**What the local gateway does with this.** The card route checks the token but not the `refunds:request` scope, so the auditor still sees the refunds tool and is refused at call time with HTTP 403, which the `auditor-blocked-at-gateway` eval checks. Add the same `authorization` rule as the message route to the card route and she is not offered the tool at all; `tests/test_delegation.py` covers that path.

## The guard

| Limit | Default | Setting |
|---|---|---|
| One specialist call (the A2A stream) | 50 s | `GAP_SPECIALIST_CALL_TIMEOUT` |
| One delegation (call plus cancel) | 55 s | `GAP_DELEGATION_TIMEOUT` |
| The whole request | 120 s | `GAP_REQUEST_TIMEOUT` |
| Delegation depth | 1 | `GAP_MAX_DELEGATION_DEPTH` |
| Delegations per request | 6 | `GAP_MAX_DELEGATIONS` |
| Card cache | 60 s | `GAP_AGENT_CARD_TTL` |

- Deadlines must nest (call < delegation < request) or the service refuses to start. A call's deadline is the earliest of its own, its delegation's and the request's, so a delegation that starts late gets only the time that is left.
- The depth travels in the message metadata (`gap.delegation: {depth, requestId, deadlineMs}`). The concierge is depth 0 and gives its specialists depth 1. A service at the maximum depth is built no delegation tools, and a specialist rejects a message whose depth is beyond the limit, so even a caller that ignores the rules cannot chain delegations through it.
- The specialist runs to the caller's remaining time (`deadlineMs`), capped by its own limit and finishing slightly early, so it fails its own task with `deadline_exceeded` before the caller gives up.
- **Cancel is explicit.** Streaming returns the task id in the first event. On a call deadline, a request deadline (a watchdog timer, so it fires even between tool calls), `POST /chat/cancel` or a client disconnect, the concierge sends `CancelTask` for each running task. Closing the connection is never the only signal: an A2A server may keep a task running after its client goes away. The specialist's run checks for the cancel before every model turn and tool call.
- Tasks belong to their user. Another user's `GetTask` or `CancelTask` finds nothing.

## Grounded answers

A specialist returns:

```json
{"answer": "Refund RF-60BC51A9 issued for 50.00 on ORD-1001.",
 "facts": [{"label": "amount", "value": "50.00", "source": "refunds_request_refund#1", "verified": true}],
 "confidence": "high", "gaps": [], "truncated": false}
```

The model writes a draft with `answer`, `facts`, `confidence` and `gaps`. Then code decides:

- **A fact is verified only if** its `source` names a tool call that succeeded in this run (its call id, or a tool name that ran exactly once) **and** its value appears in that call's result as the model saw it. Text compares case-insensitively, with whitespace collapsed and on word boundaries (`ORD-100` is not in `ORD-1001`). Numbers compare by value: `42.50`, `42.5` and `$42.50` match, and a number never matches inside an id.
- A fact that fails is kept and flagged with the reason: `unknown_source`, `source_failed` or `value_not_found`. Any flagged fact, or no verified fact at all, drops the confidence to `low`. A gap, a truncated result or a run stopped at a limit caps it at `medium`. The model's own confidence is only the starting ceiling: code can lower it, never raise it. Whatever the draft says about `verified` is ignored.
- The concierge cannot see the specialist's tool results, so it cannot check facts again. It trusts the specialist's code, not its model, and re-applies one rule: an answer with a flagged fact, or without facts, is `low`.

The specialist's run is bounded too:

| Rule | Default |
|---|---|
| Tool calls per run | 12 (`GAP_SPECIALIST_MAX_TOOL_CALLS`) |
| Model turns | 10, then one wrap-up turn with tools closed (`GAP_SPECIALIST_MAX_TURNS`) |
| Tool result size | 4,000 characters, then cut and marked `truncated` (`GAP_TOOL_RESULT_MAX_CHARS`) |
| An identical repeat of a successful call | answered from memory, not run again |
| An identical repeat of a failed call | refused |
| A tool that failed twice | closed for the rest of the run |

After the wrap-up turn the model is not called again: a run always ends.

## The final answer

`POST /chat` keeps `reply` (the model's words) and adds `answer`:

| Field | Comes from |
|---|---|
| `confidence` | the lowest confidence of the specialists that contributed; `low` if any delegation failed; `null` if nothing was delegated |
| `consulted` | agents with at least one successful delegation |
| `unavailable` | agents whose every delegation in this request failed |
| `gaps` | each failure's safe message, each specialist's gaps, and a cancelled request |
| `facts`, `flagged` | the specialists' verified and flagged facts, with the agent each came from |
| `delegations` | one line per delegation: agent, status, code, time, confidence |

Agents the user may not see are in none of these lists: an answer never reveals that a hidden agent exists.

Failures reach the model and the user as safe codes with short messages, never stack traces: `agent_refused` (with the HTTP status), `rate_limited`, `agent_unreachable`, `deadline_exceeded`, `request_cancelled`, `delegation_limit_reached`, `delegation_depth_exceeded`, `agent_failed`, `invalid_answer`, `protocol_error`.

## Limits

- Verification proves that a value is in a tool result, not that the label is right. A model that reports an order total as the refund amount, with the right number, passes. It catches invented values, not misread ones.
- The concierge's own tool answers (orders, documents) are not graded; `confidence` covers delegated work only.
- A cancel stops a specialist between steps. A tool call already in flight runs to its end.
- The card cache keys on the user, not on the token's scope, so a narrower token for the same user sees the same cached card for up to 60 s. The gateway still checks the scope on every call.
- Tested here: the scripted model, a real A2A 1.0 server on a local port, and the full stack through agentgateway. Not tested: a real model writing the structured answer, and the AgentCore path (see ADR 0005).
