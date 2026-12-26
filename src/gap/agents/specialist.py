"""Serve a specialist over A2A 1.0: the caller's identity, the delegation guard, cancel, a checked answer.

Shared by every specialist. What a specialist does is one function, ``run(prompt, token,
cancel, deadline) -> StructuredAnswer``; this module wraps it with what each of them must
do the same way:

* every request, the Agent Card included, needs a valid token for this agent;
* tasks belong to the user who started them: another user cannot read or cancel them;
* the delegation depth in the message metadata is checked, and a call beyond the limit
  is rejected, so a specialist cannot be used to chain delegations;
* the run gets the caller's deadline (capped by this agent's own), and an A2A
  ``CancelTask`` stops it between steps;
* failures go back as a safe code (``deadline_exceeded``, ``agent_failed``, ...), never a trace.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable

from a2a.auth.user import UnauthenticatedUser, User
from a2a.helpers import get_data_parts, new_data_part, new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import DefaultServerCallContextBuilder, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCard, Part, TaskState
from google.protobuf import json_format
from opentelemetry import trace
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from gap import telemetry
from gap.agents.delegation import DelegationLimits, error_message, incoming_delegation
from gap.agents.grounding import StructuredAnswer
from gap.identity.tokens import InvalidToken, bearer_token

PUBLIC_PATHS = ("/healthz",)  # the Agent Card is not public: who may see an agent is part of the policy
Run = Callable[[str, str, threading.Event, float], StructuredAnswer]


class TokenUser(User):
    def __init__(self, subject: str):
        self._subject = subject

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._subject


class IdentityContextBuilder(DefaultServerCallContextBuilder):
    """The A2A user is the token's subject, so the task store keeps each user's tasks apart."""

    def build_user(self, request) -> User:
        who = getattr(request.state, "identity", None)
        return TokenUser(who.user) if who is not None else UnauthenticatedUser()


class RequireBearer(BaseHTTPMiddleware):
    """Reject calls without a valid token for this agent before they reach the A2A handler."""

    def __init__(self, app, verifier):
        super().__init__(app)
        self.verifier = verifier

    async def dispatch(self, request, call_next):
        if request.url.path in PUBLIC_PATHS:
            return await call_next(request)
        try:
            request.state.identity = self.verifier.verify(bearer_token(request.headers))
        except InvalidToken:
            return JSONResponse({"error": "invalid_token"}, status_code=401,
                                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
        return await call_next(request)


class SpecialistExecutor(AgentExecutor):
    def __init__(self, run: Run, verifier, limits: DelegationLimits | None = None):
        self.run, self.verifier = run, verifier
        self.limits = limits or DelegationLimits.from_env()
        self._cancels: dict[str, threading.Event] = {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.current_task is None:
            await event_queue.enqueue_event(new_task(context.task_id, context.context_id,
                                                     TaskState.TASK_STATE_SUBMITTED, history=[context.message]))
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        headers = context.call_context.state.get("headers", {}) if context.call_context else {}
        token = bearer_token(headers)
        try:
            who = self.verifier.verify(token)
        except InvalidToken:
            await updater.requires_auth(_message(updater, "A valid token for this agent is required.",
                                                 "agent_refused"))
            return
        telemetry.set_identity(trace.get_current_span(), who)

        metadata = json_format.MessageToDict(context.message.metadata) if context.message else {}
        depth, seconds, code = incoming_delegation(metadata, self.limits)
        if code:
            await updater.reject(_message(updater, error_message(code), code))
            return

        budget = min(self.limits.call_timeout, seconds) if seconds is not None else self.limits.call_timeout
        budget -= min(1.0, budget * 0.1)  # finish a little before the caller gives up
        deadline = time.monotonic() + max(budget, 0.0)
        cancel = threading.Event()
        self._cancels[context.task_id] = cancel
        await updater.start_work()
        try:
            answer = await asyncio.wait_for(asyncio.to_thread(self.run, _prompt(context), token, cancel, deadline),
                                            timeout=max(budget, 0.001))
        except TimeoutError:
            cancel.set()
            await updater.failed(_message(updater, error_message("deadline_exceeded"), "deadline_exceeded"))
            return
        except asyncio.CancelledError:  # CancelTask: stop the run at its next step
            cancel.set()
            raise
        except Exception:  # report a safe code on the task rather than a trace or a dropped connection
            cancel.set()
            await updater.failed(_message(updater, error_message("agent_failed"), "agent_failed"))
            return
        finally:
            self._cancels.pop(context.task_id, None)
        if cancel.is_set():
            return  # cancelled while finishing; the cancel already ended the task
        await updater.add_artifact([Part(text=answer.answer), new_data_part(answer.model_dump())], name="answer")
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        if event := self._cancels.get(context.task_id):
            event.set()
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def _prompt(context: RequestContext) -> str:
    text = context.get_user_input()
    data = get_data_parts(context.message.parts) if context.message else []
    details = {k: v for part in data if isinstance(part, dict) for k, v in part.items()}
    return f"{text}\n\nDetails: {json.dumps(details, sort_keys=True)}" if details else text


def _message(updater: TaskUpdater, text: str, code: str):
    return updater.new_agent_message([Part(text=text), new_data_part({"code": code})])


def create_specialist_app(card: AgentCard, executor: SpecialistExecutor, verifier) -> Starlette:
    handler = DefaultRequestHandler(agent_executor=executor, task_store=InMemoryTaskStore(), agent_card=card)
    routes = [*create_agent_card_routes(card),
              *create_jsonrpc_routes(handler, "/", context_builder=IdentityContextBuilder()),
              Route("/healthz", lambda request: JSONResponse({"ok": True}), methods=["GET"])]
    app = Starlette(routes=routes)
    app.add_middleware(RequireBearer, verifier=verifier)
    app.add_middleware(telemetry.TraceMiddleware)  # outermost, so refused calls are traced too
    return app
