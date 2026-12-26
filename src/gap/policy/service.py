"""Policy decision point over HTTP: POST /v1/decide."""

from __future__ import annotations

from fastapi import FastAPI
from opentelemetry import trace
from pydantic import BaseModel

from gap import telemetry
from gap.policy.engine import PolicyEngine


class DecideRequest(BaseModel):
    subject: dict
    action: str
    resource: dict | None = None


def create_app(engine: PolicyEngine | None = None) -> FastAPI:
    engine = engine or PolicyEngine()
    telemetry.setup("policy", start_traces=False)
    app = FastAPI(title="Policy decision point", docs_url=None, redoc_url=None,
                  telemetry=telemetry.fastapi_options())

    @app.post("/v1/decide")
    def decide(req: DecideRequest):
        decision = engine.decide(req.subject, req.action, req.resource)
        span = trace.get_current_span()
        span.set_attribute("gap.decision.allowed", decision.allowed)
        span.set_attribute("gap.decision.reason", decision.reason)
        return decision.to_dict()

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    return app
