"""Policy decision point over HTTP: POST /v1/decide."""

from __future__ import annotations

from fastapi import FastAPI
from pydantic import BaseModel

from gap.policy.engine import PolicyEngine


class DecideRequest(BaseModel):
    subject: dict
    action: str
    resource: dict | None = None


def create_app(engine: PolicyEngine | None = None) -> FastAPI:
    engine = engine or PolicyEngine()
    app = FastAPI(title="Policy decision point", docs_url=None, redoc_url=None)

    @app.post("/v1/decide")
    def decide(req: DecideRequest):
        return engine.decide(req.subject, req.action, req.resource).to_dict()

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    return app
