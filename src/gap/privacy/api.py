"""Consent and data-subject-request endpoints, mounted on the policy service.

Every endpoint needs a token for audience ``privacy-api`` (the console signs in to it with
``resource=privacy-api``). A person may act on their own data; the ``privacy_officer``
role may act for anyone (no demo user has it). Someone else's subject id is refused with
403, the same answer whether or not that person has any data.

    GET    /v1/privacy/consent                 every purpose, granted or not, chosen or default
    PUT    /v1/privacy/consent/{purpose}       grant
    DELETE /v1/privacy/consent/{purpose}       revoke (takes effect on the next call)
    POST   /v1/privacy/export                  everything the local stores hold about the subject
    POST   /v1/privacy/erase                   delete or pseudonymise it ({"confirm": true} required)

Each accepts ``subject`` (query or body) for a privacy officer acting for someone else.
"""

from __future__ import annotations

from typing import Protocol

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from gap.identity.tokens import Identity, InvalidToken, bearer_token
from gap.privacy.consent import ConsentRegistry, UnknownPurpose
from gap.privacy.dsr import DataSubjectRequests

ADMIN_ROLES = frozenset({"privacy_officer"})
SUBJECT = r"^[A-Za-z0-9._@-]{1,128}$"


class Verifier(Protocol):
    def verify(self, token: str | None) -> Identity: ...


class SubjectBody(BaseModel):
    subject: str | None = Field(default=None, pattern=SUBJECT)


class EraseBody(SubjectBody):
    confirm: bool = False


def router(verifier: Verifier, consent: ConsentRegistry, dsr: DataSubjectRequests) -> APIRouter:
    api = APIRouter(prefix="/v1/privacy")

    def caller(authorization: str | None) -> Identity:
        try:
            return verifier.verify(bearer_token({"authorization": authorization or ""}))
        except InvalidToken as exc:
            raise HTTPException(401, "a token for the privacy endpoints is required",
                                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}) from exc

    def subject_for(who: Identity, requested: str | None) -> str:
        subject = requested or who.user
        if subject != who.user and not ADMIN_ROLES & set(who.roles):
            raise HTTPException(403, "you may only act on your own data")
        return subject

    @api.get("/consent")
    def list_consent(subject: str | None = None, authorization: str | None = Header(default=None)) -> dict:
        who = caller(authorization)
        target = subject_for(who, subject)
        return {"subject": target, "purposes": consent.state(target)}

    def change(purpose: str, granted: bool, subject: str | None, authorization: str | None) -> dict:
        who = caller(authorization)
        target = subject_for(who, subject)
        try:
            state = (consent.grant if granted else consent.revoke)(target, purpose, actor=who.user)
        except UnknownPurpose as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"subject": target, "purpose": purpose, **state}

    @api.put("/consent/{purpose}")
    def grant(purpose: str, subject: str | None = None, authorization: str | None = Header(default=None)) -> dict:
        return change(purpose, True, subject, authorization)

    @api.delete("/consent/{purpose}")
    def revoke(purpose: str, subject: str | None = None, authorization: str | None = Header(default=None)) -> dict:
        return change(purpose, False, subject, authorization)

    @api.post("/export")
    def export(body: SubjectBody | None = None, authorization: str | None = Header(default=None)) -> dict:
        who = caller(authorization)
        return dsr.export(subject_for(who, body.subject if body else None), requested_by=who.user)

    @api.post("/erase")
    def erase(body: EraseBody, authorization: str | None = Header(default=None)) -> dict:
        who = caller(authorization)
        target = subject_for(who, body.subject)
        if not body.confirm:
            raise HTTPException(400, 'erasure cannot be undone; send {"confirm": true}')
        return dsr.erase(target, requested_by=who.user)

    return api
