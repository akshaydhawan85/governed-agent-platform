# 0004. One trace per request, with no conversation text in it

**Status:** accepted

## Context

One chat turn crosses six processes: concierge, agentgateway, the refunds specialist, the refunds MCP server, the policy service and the IdP. When a refund is refused, support needs to see which hop refused it and why. When a turn is slow, they need to see where the time went. The audit log records each decision but does not link the decisions of one turn together.

Traces of agent systems tend to collect the conversation itself: prompts, replies and tool arguments. Here that would put customer data into a second store that has none of the region rules and none of the access controls of the first.

## Decision

- **OpenTelemetry, with the GenAI semantic conventions.** Strands already emits `invoke_agent`, `chat` and `execute_tool` spans with model, token-usage and tool attributes. This repository adds spans for the hops Strands can't see: the MCP tool call on the server side, the policy decision, and each service's HTTP server span. Any OpenTelemetry backend can read the spans.
- **W3C `traceparent` on every hop.** It goes in the HTTP header for A2A, the policy service and the IdP, and in the MCP request's `_meta` for tool calls. agentgateway forwards both unchanged, so one trace runs through it.
- **Only the concierge starts traces.** Every other service uses a parent-based sampler that drops root spans. Health checks, JWKS fetches and the gateway's own token exchanges then don't become separate traces.
- **Who, not what.** Spans carry `user.id`, `user.roles`, the `gap.actors` chain and each policy decision with its reason. Message text, replies, system prompts and tool arguments are redacted by default, through the Strands switch `OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental,gen_ai_unredacted_attributes=`. `GAP_TRACE_CONTENT=1` turns content on for local debugging only.
- **The audit record carries the trace id.** Audit stays the record of what was decided. The trace shows how that decision was reached, and the trace id links the two.
- **Feedback is linked to the trace it rates.** A rating is a span with a link to the rated turn, plus a JSON line with the turn's message, reply and tools. Thumbs-down feedback becomes a draft eval scenario that the runner fails until a person fills in what should have happened.

## Alternatives considered

- **Put the conversation in the trace, and restrict who can read traces.** That needs the same region rules as the orders data, in a tool built for engineers. Rejected: the feedback log holds the text for the turns that someone rated, under a file mode that only the service can read, and nothing else keeps it.
- **A vendor SDK (Langfuse, Phoenix, LangSmith) in the agents.** That ties the code to one backend. All three accept OTLP, so they work with this design as it is.
- **Propagate the trace in A2A message metadata.** That would be needed if the gateway stripped `traceparent`. It doesn't, and the test `trace-joins-every-hop` will catch it if a future version does.

## Consequences

- Locally, spans are written to `.local/traces.jsonl`, and `scripts/show_trace.py` prints a trace as a tree. Set `OTEL_EXPORTER_OTLP_ENDPOINT` (with `pip install -e ".[otlp]"`) to send them to a collector as well.
- agentgateway's own span is not exported here, so a trace has a gap at the gateway hop. The A2A server span's parent is a span id the local file doesn't have; the viewer marks it. Enabling the gateway's tracing to the same collector fills it in.
- On AgentCore, AWS's ADOT instrumentation installs its own tracer provider. `telemetry.setup()` then leaves it in place, so spans go to CloudWatch through ADOT. That path has not been run here.
- Trace files hold user ids and roles, so treat them as personal data, and set a retention period for them like the audit log.
- The A2A SDK can trace its internal queues as well. That adds about 30 spans per call, so the dev stack turns it off (`OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false`).
