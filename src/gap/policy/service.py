"""Policy decision point over HTTP.

    POST /v1/decide          with a ``tool``: all five layers, answered in L4's shape (the
                             live tool path); without one: the role rule alone (layer L4)
    POST /v1/authorize       all five layers (gap.policy.layers), with the visible rows
    GET  /v1/consent/check   may this subject's data be used for this purpose right now?
    /v1/privacy/...          consent changes and data-subject requests (gap.privacy.api);
                             these need a token for audience "privacy-api"

The decide, authorize and consent-check endpoints are internal, like the service itself:
they answer questions about a caller the asking service has already authenticated.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from opentelemetry import trace
from pydantic import BaseModel, Field

from gap import telemetry
from gap.policy.engine import PolicyEngine
from gap.policy.layers import Authorizer, AuthzRequest, SessionRegistry, decide_request, layered_decision, tool_key
from gap.privacy import api as privacy_api
from gap.privacy.consent import ConsentRegistry
from gap.privacy.dsr import DataSubjectRequests
from gap.privacy.memory import PURPOSE as MEMORY_PURPOSE
from gap.privacy.memory import ConversationMemory


class DecideRequest(BaseModel):
    subject: dict  # sub, roles, region; with a tool also scopes, channel, customer_id
    action: str
    resource: dict | None = None
    tool: str | None = None  # the tool being called; selects the layered decision
    actors: list[str] = Field(default_factory=list, description="oldest first, as in the act chain")
    session_id: str | None = None
    data_subject: str | None = None


class AuthorizeSubject(BaseModel):
    sub: str
    roles: list[str] = Field(default_factory=list)
    region: str = ""
    scopes: list[str] = Field(default_factory=list)
    channel: str = ""
    customer_id: str | None = None


class AuthorizeRequest(BaseModel):
    tool: str
    subject: AuthorizeSubject
    actors: list[str] = Field(default_factory=list, description="oldest first, as in the act chain")
    session_id: str | None = None
    data_subject: str | None = None
    resource: dict[str, Any] | None = None
    rows: list[dict[str, Any]] | None = None


def _privacy_verifier():
    from gap.identity.idp import AUD_PRIVACY
    from gap.identity.tokens import TokenVerifier

    return TokenVerifier(AUD_PRIVACY)


class _LazyVerifier:
    """Fetch the IdP's keys on the first privacy call, not at start-up."""

    def __init__(self):
        self._verifier = None

    def verify(self, token):
        if self._verifier is None:
            self._verifier = _privacy_verifier()
        return self._verifier.verify(token)


def create_app(engine: PolicyEngine | None = None, *, consent: ConsentRegistry | None = None,
               sessions: SessionRegistry | None = None, privacy_verifier=None,
               dsr: DataSubjectRequests | None = None, memory: ConversationMemory | None = None) -> FastAPI:
    engine = engine or PolicyEngine()
    consent = consent or ConsentRegistry()
    memory = memory or ConversationMemory(consent)
    # Withdrawing consent for conversation memory also deletes what was kept on that basis.
    consent.on_change(lambda subject, purpose, granted: memory.forget(subject)
                      if purpose == MEMORY_PURPOSE and not granted else None)
    authorizer = Authorizer(engine, consent, sessions)
    decider = Authorizer(engine, consent, authorizer.sessions, require_agent=False)
    dsr = dsr or DataSubjectRequests(consent)
    telemetry.setup("policy", start_traces=False)
    app = FastAPI(title="Policy decision point", docs_url=None, redoc_url=None,
                  telemetry=telemetry.fastapi_options())

    @app.post("/v1/decide")
    def decide(req: DecideRequest):
        span = trace.get_current_span()
        if req.tool is None:
            decision = engine.decide(req.subject, req.action, req.resource)
        else:
            request = decide_request(req.subject, req.tool, actors=req.actors, session_id=req.session_id,
                                     data_subject=req.data_subject, resource=req.resource)
            decision = layered_decision(decider, request, req.action)
            span.set_attribute("gap.authz.tool", request.tool)
        span.set_attribute("gap.decision.allowed", decision.allowed)
        span.set_attribute("gap.decision.reason", decision.reason)
        return decision.to_dict()

    @app.post("/v1/authorize")
    def authorize(req: AuthorizeRequest):
        s = req.subject
        request = AuthzRequest(tool=tool_key(req.tool), user=s.sub, roles=tuple(s.roles), region=s.region,
                               scopes=frozenset(s.scopes), channel=s.channel, actors=tuple(req.actors),
                               session_id=req.session_id, customer_id=s.customer_id,
                               data_subject=req.data_subject, resource=req.resource)
        decision = authorizer.authorize(request)
        span = trace.get_current_span()
        span.set_attribute("gap.decision.allowed", decision.allowed)
        span.set_attribute("gap.authz.layers", list(decision.layers))
        if decision.denied_by:
            span.set_attribute("gap.authz.denied_by", decision.denied_by)
        out = decision.to_dict()
        if req.rows is not None:
            out["rows"] = decision.visible(req.rows)
        return out

    @app.get("/v1/consent/check")
    def consent_check(purpose: str, subject: str | None = None):
        return {"subject": subject, "purpose": purpose, "granted": consent.check(subject, purpose)}

    app.include_router(privacy_api.router(privacy_verifier or _LazyVerifier(), consent, dsr))

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    app.state.authorizer, app.state.consent, app.state.memory = authorizer, consent, memory
    return app
