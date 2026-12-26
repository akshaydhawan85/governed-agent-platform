"""Tracing plumbing, without the stack: propagation, sampling, export and redaction settings."""

from __future__ import annotations

import json

from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from gap import telemetry

TRACE_ID = "ab" * 16
PARENT_ID = "cd" * 8
TRACEPARENT = f"00-{TRACE_ID}-{PARENT_ID}-01"


def _recorded(service: str = "test", start_traces: bool = True):
    provider = telemetry.build_provider(service, start_traces)
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _app(provider) -> TestClient:
    async def ok(request):
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/", ok, methods=["POST"]), Route("/healthz", ok)])
    return TestClient(telemetry.TraceMiddleware(app, tracer_provider=provider))


def test_middleware_continues_the_callers_trace():
    provider, exporter = _recorded()
    _app(provider).post("/", headers={"traceparent": TRACEPARENT})
    (span,) = exporter.get_finished_spans()
    assert f"{span.context.trace_id:032x}" == TRACE_ID
    assert f"{span.parent.span_id:016x}" == PARENT_ID
    assert span.kind is trace.SpanKind.SERVER
    assert span.attributes["http.response.status_code"] == 200


def test_health_checks_are_not_traced():
    provider, exporter = _recorded()
    _app(provider).get("/healthz")
    assert exporter.get_finished_spans() == ()


def test_internal_services_never_start_a_trace():
    """Only the concierge starts traces; the gateway's own calls to internal services must not add stray ones."""
    provider, exporter = _recorded("policy", start_traces=False)
    client = _app(provider)
    client.post("/")                                        # no caller trace: nothing recorded
    client.post("/", headers={"traceparent": TRACEPARENT})  # inside a trace: recorded
    (span,) = exporter.get_finished_spans()
    assert f"{span.context.trace_id:032x}" == TRACE_ID


def test_inject_carries_the_current_span():
    provider, _ = _recorded()
    with telemetry.tracer(provider).start_as_current_span("call") as span:
        headers = telemetry.inject({"Authorization": "Bearer t"})
        assert telemetry.current_trace_id() == f"{span.get_span_context().trace_id:032x}"
    assert headers["Authorization"] == "Bearer t"
    assert headers["traceparent"].split("-")[1:3] == [f"{span.get_span_context().trace_id:032x}",
                                                       f"{span.get_span_context().span_id:016x}"]


def test_json_lines_export_and_decisions(tmp_path):
    provider = telemetry.build_provider("refunds-mcp")
    provider.add_span_processor(SimpleSpanProcessor(telemetry.JsonLinesExporter(tmp_path / "t.jsonl")))
    tracer = provider.get_tracer("t")
    with tracer.start_as_current_span("parent"), tracer.start_as_current_span("child"):
        telemetry.note_decision("refunds.request", False, "refund exceeds your limit")
    child, parent = (json.loads(line) for line in (tmp_path / "t.jsonl").read_text().splitlines())
    assert parent["parent_id"] is None and child["parent_id"] == parent["span_id"]
    assert child["service"] == "refunds-mcp"
    assert child["attributes"]["gap.decision.denied"] is True
    assert child["events"][0]["attributes"]["gap.decision.reason"] == "refund exceeds your limit"


def test_tracing_is_off_unless_configured(monkeypatch):
    for name in ("GAP_TRACE_FILE", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    assert telemetry.setup("test") is False


def test_content_is_redacted_by_default():
    # Strands reads this switch: latest GenAI conventions, and an empty allow-list of content attributes.
    assert telemetry.REDACT_CONTENT.endswith("gen_ai_unredacted_attributes=")
    exclude = telemetry.fastapi_options()["exclude"]
    assert exclude({"path": "/healthz"}) and exclude({"path": "/.well-known/jwks.json"})
    assert not exclude({"path": "/chat"})


def test_otlp_export_reaches_a_collector(tmp_path):
    """Run in a child process: a tracer provider can only be installed once per process."""
    import subprocess
    import sys

    import pytest

    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    script = tmp_path / "otlp_child.py"
    script.write_text(
        "import os, threading\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "got = []\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_POST(self):\n"
        "        body = self.rfile.read(int(self.headers['Content-Length']))\n"
        "        got.append((self.path, b'otlp-check' in body))\n"
        "        self.send_response(200); self.end_headers()\n"
        "    def log_message(self, *args): pass\n"
        "srv = HTTPServer(('127.0.0.1', 0), H)\n"
        "threading.Thread(target=srv.serve_forever, daemon=True).start()\n"
        "os.environ.pop('GAP_TRACE_FILE', None)\n"
        "os.environ['OTEL_EXPORTER_OTLP_ENDPOINT'] = f'http://127.0.0.1:{srv.server_port}'\n"
        "from opentelemetry import trace\n"
        "from gap import telemetry\n"
        "assert telemetry.setup('otlp-check')\n"
        "with telemetry.tracer().start_as_current_span('otlp-check span'):\n"
        "    pass\n"
        "trace.get_tracer_provider().force_flush()\n"
        "assert got == [('/v1/traces', True)], got\n"
    )
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)  # noqa: S603
    assert done.returncode == 0, done.stderr
