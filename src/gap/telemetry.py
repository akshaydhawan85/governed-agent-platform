"""One OpenTelemetry trace per user request, across every service it touches.

Strands already records the GenAI spans (``invoke_agent``, ``chat``, ``execute_tool``)
and sends the trace context to MCP servers in each request's ``_meta``. This module
adds what an agent platform needs around them:

* ``setup()`` picks the exporters: a JSON-lines file (local runs, tests, evals) and/or
  OTLP (Jaeger, Phoenix, Langfuse, an OpenTelemetry Collector, AWS ADOT).
* FastAPI services use FastAPI's own server span (``fastapi_options()``); the Starlette
  A2A app uses ``TraceMiddleware``. Both continue the caller's ``traceparent``.
* Only the concierge starts traces. Internal services only continue them, so health
  checks and the gateway's own token exchanges don't become stray traces.
* ``inject()`` adds the current context to outgoing HTTP calls (A2A, policy, IdP).
* ``tool_span()`` and ``note_decision()`` put the MCP tool call and its governance
  decision (who, via which agents, allowed or not, why) on the trace.

Message content is redacted by default. Prompts, replies and tool arguments carry
customer data, and tracing backends are usually readable by more people than the
audit log. Set ``GAP_TRACE_CONTENT=1`` to keep content on a development machine.

Tracing is off unless ``GAP_TRACE_FILE`` or ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON, ParentBased
from opentelemetry.trace import Link, SpanKind, Status, StatusCode

NAMESPACE = "governed-agent-platform"
# Strands reads this to choose the GenAI conventions and which content attributes to keep.
# An empty allow-list after "=" means: redact every content attribute.
REDACT_CONTENT = "gen_ai_latest_experimental,gen_ai_unredacted_attributes="
KEEP_CONTENT = "gen_ai_latest_experimental"
QUIET_PATHS = ("/healthz", "/.well-known/")
_TRACER = "gap"


def enabled() -> bool:
    return bool(os.environ.get("GAP_TRACE_FILE") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
                or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))


def setup(service: str, start_traces: bool = True) -> bool:
    """Install a tracer provider for this process. Safe to call more than once.

    ``start_traces=False`` records spans only inside a trace a caller started.

    Returns False when tracing is off, or when something else (for example the AWS
    ADOT auto-instrumentation on AgentCore) already installed a provider; spans then
    go wherever that provider sends them.
    """
    if not enabled() or isinstance(trace.get_tracer_provider(), TracerProvider):
        return False
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN",
                          KEEP_CONTENT if os.environ.get("GAP_TRACE_CONTENT") == "1" else REDACT_CONTENT)
    provider = build_provider(service, start_traces)
    if path := os.environ.get("GAP_TRACE_FILE"):
        # Written as each span ends, so a test can read the trace right after the request.
        provider.add_span_processor(SimpleSpanProcessor(JsonLinesExporter(path)))
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        except ImportError:  # telemetry must never stop the service from starting
            logging.getLogger(__name__).warning('OTLP endpoint set but exporter missing: pip install -e ".[otlp]"')
        else:
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return True


def build_provider(service: str, start_traces: bool = True) -> TracerProvider:
    """A provider without exporters. A service that may not start traces drops root spans."""
    return TracerProvider(resource=Resource.create({"service.name": service, "service.namespace": NAMESPACE}),
                          sampler=ParentBased(root=ALWAYS_ON if start_traces else ALWAYS_OFF))


class JsonLinesExporter(SpanExporter):
    """One JSON object per span, appended to a file that several processes share."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        data = "".join(json.dumps(span_record(s), default=str) + "\n" for s in spans).encode()
        # One O_APPEND write per batch keeps lines from different processes whole.
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None


def span_record(span: ReadableSpan) -> dict:
    ctx = span.get_span_context()
    return {
        "trace_id": f"{ctx.trace_id:032x}",
        "span_id": f"{ctx.span_id:016x}",
        "parent_id": f"{span.parent.span_id:016x}" if span.parent else None,
        "service": span.resource.attributes.get("service.name"),
        "name": span.name,
        "kind": span.kind.name,
        "start_ns": span.start_time,
        "duration_ms": round(((span.end_time or span.start_time) - span.start_time) / 1e6, 2),
        "status": span.status.status_code.name,
        "attributes": dict(span.attributes or {}),
        "events": [{"name": e.name, "attributes": dict(e.attributes or {})} for e in span.events],
        "links": [f"{link.context.trace_id:032x}" for link in span.links],
    }


def _quiet(scope) -> bool:
    return scope.get("path", "").startswith(QUIET_PATHS)


def fastapi_options() -> dict:
    """Settings for FastAPI's built-in tracing: one server span per request, exporters from ``setup()``."""
    return {"operation_spans": False, "auto_configure": False, "metrics": False, "exclude": _quiet}


def tracer(provider: trace.TracerProvider | None = None) -> trace.Tracer:
    return trace.get_tracer(_TRACER, tracer_provider=provider)


def inject(headers: dict[str, str] | None = None) -> dict[str, str]:
    """Return ``headers`` plus ``traceparent`` (and ``tracestate``) for the current span."""
    carrier = dict(headers or {})
    propagate.inject(carrier)
    return carrier


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return f"{ctx.trace_id:032x}" if ctx.is_valid else None


def set_identity(span: trace.Span, identity) -> None:
    """Who the request is for and which agents it passed through. Never message content."""
    span.set_attribute("user.id", identity.user)
    span.set_attribute("gap.actors", list(identity.actors))
    if identity.roles:
        span.set_attribute("user.roles", sorted(identity.roles))


@contextmanager
def tool_span(name: str, identity) -> Iterator[trace.Span]:
    """Server-side span for one MCP tool call, joined to the agent's trace through ``_meta``."""
    with tracer().start_as_current_span(f"tools/call {name}", kind=SpanKind.SERVER, attributes={
            "mcp.method.name": "tools/call", "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": name}) as span:
        set_identity(span, identity)
        yield span


def note_decision(event: str, allowed: bool, reason: str | None = None) -> None:
    """Record a governance decision on the current span, as the audit log does."""
    span = trace.get_current_span()
    attrs = {"gap.decision.event": event, "gap.decision.allowed": allowed}
    if reason:
        attrs["gap.decision.reason"] = reason
    span.add_event("gap.decision", attrs)
    if not allowed:
        span.set_attribute("gap.decision.denied", True)


def record_feedback(trace_id: str | None, span_id: str | None, rating: str, user: str) -> None:
    """A span for a piece of user feedback, linked to the turn it rates."""
    links = []
    if trace_id and span_id:
        links.append(Link(trace.SpanContext(int(trace_id, 16), int(span_id, 16), is_remote=True,
                                            trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED))))
    with tracer().start_as_current_span("user feedback", links=links, attributes={
            "gap.feedback.rating": rating, "user.id": user, "gap.feedback.trace_id": trace_id or ""}):
        pass


class TraceMiddleware:
    """ASGI middleware for apps without built-in tracing: one server span per HTTP request."""

    def __init__(self, app, tracer_provider: trace.TracerProvider | None = None):
        self.app = app
        self._provider = tracer_provider

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith(QUIET_PATHS):
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers", [])}
        parent = propagate.extract(headers)
        method, path = scope["method"], scope["path"]
        with tracer(self._provider).start_as_current_span(f"{method} {path}", context=parent, kind=SpanKind.SERVER,
                                                          attributes={"http.request.method": method,
                                                                      "url.path": path}) as span:
            async def send_and_record(message):
                if message["type"] == "http.response.start":
                    span.set_attribute("http.response.status_code", message["status"])
                    if message["status"] >= 500:
                        span.set_status(Status(StatusCode.ERROR))
                await send(message)

            await self.app(scope, receive, send_and_record)
