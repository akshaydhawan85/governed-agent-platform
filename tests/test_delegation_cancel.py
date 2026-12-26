"""Cancel and deadlines against a real A2A 1.0 server (the SDK's handler, real SSE, real CancelTask).

Each test starts the specialist app on a free port with a stub token check, so nothing here
needs the stack or a fixed port.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid

import httpx
import pytest
import uvicorn
from a2a.helpers import new_task
from a2a.server.agent_execution import AgentExecutor
from a2a.server.tasks import TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, TaskState

from gap.agents import a2a_client
from gap.agents.delegation import (
    CardCache,
    DelegationLimits,
    DelegationScope,
    Specialist,
    build_delegation_tools,
    discover,
)
from gap.agents.grounding import Fact, StructuredAnswer
from gap.agents.specialist import SpecialistExecutor, create_specialist_app
from gap.identity.tokens import Identity, InvalidToken

USERS = {"alice-token": "alice", "bob-token": "bob"}


class StubVerifier:
    def verify(self, token):
        if token not in USERS:
            raise InvalidToken("unknown token")
        return Identity(user=USERS[token], roles=(), region="EU", scopes=frozenset(), actors=(), claims={})


def card(url="http://127.0.0.1/") -> AgentCard:
    return AgentCard(name="test-specialist", description="A test agent.", version="1",
                     supported_interfaces=[AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")],
                     capabilities=AgentCapabilities(streaming=True), default_input_modes=["text/plain"],
                     default_output_modes=["text/plain"],
                     skills=[AgentSkill(id="s", name="Test", description="Answers.", tags=["t"])])


@pytest.fixture
def serve():
    servers = []

    def start(executor) -> str:
        app = create_specialist_app(card(), executor, StubVerifier())
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "test server did not start"
            time.sleep(0.02)
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/"

    yield start
    for server, thread in servers:
        server.should_exit = True
        thread.join(timeout=5)


class SlowRun:
    """A specialist's work that waits until it is cancelled (or 10 s), and says what it saw."""

    def __init__(self):
        self.started, self.saw_cancel = threading.Event(), threading.Event()
        self.prompts: list[str] = []

    def __call__(self, prompt, token, cancel, deadline):
        self.prompts.append(prompt)
        self.started.set()
        if cancel.wait(timeout=10):
            self.saw_cancel.set()
        return StructuredAnswer(answer="too late", confidence="high")


class Stubborn(AgentExecutor):
    """A specialist that ignores deadlines: only an explicit CancelTask stops it."""

    def __init__(self):
        self.cancelled: list[str] = []

    async def execute(self, context, event_queue):
        await event_queue.enqueue_event(new_task(context.task_id, context.context_id,
                                                 TaskState.TASK_STATE_SUBMITTED, history=[context.message]))
        await TaskUpdater(event_queue, context.task_id, context.context_id).start_work()
        await asyncio.sleep(30)

    async def cancel(self, context, event_queue):
        self.cancelled.append(context.task_id)
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def get_task(url, token, task_id) -> dict:
    body = httpx.post(url, json={"jsonrpc": "2.0", "id": "1", "method": "GetTask", "params": {"id": task_id}},
                      headers={"Authorization": f"Bearer {token}", "A2A-Version": "1.0"}, timeout=5).json()
    return body


def delegate(url, scope, request="Refund ORD-1001 $5"):
    spec = Specialist("test-specialist", url)
    found = discover([spec], "alice", "alice-token", CardCache(60), timeout=2)
    assert found.available, found.missing
    tool = build_delegation_tools(found, "alice-token", scope)[0]
    result = tool._tool_func({"toolUseId": "t1", "name": tool.tool_name, "input": {"request": request}})
    return result["content"][0]["json"]


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.02)


# ------------------------------------------------------------- the round trip
def test_a_delegation_round_trip_returns_the_checked_answer(serve):
    good = StructuredAnswer(answer="Refund RF-1 issued.", confidence="high",
                            facts=[Fact(label="refund id", value="RF-1", source="r#1", verified=True)])
    url = serve(SpecialistExecutor(lambda prompt, token, cancel, deadline: good, StubVerifier()))
    scope = DelegationScope(DelegationLimits(call_timeout=5, delegation_timeout=6, request_timeout=10))
    out = delegate(url, scope)
    assert out["answer"] == "Refund RF-1 issued." and out["confidence"] == "high"
    assert scope.log[0].ok and scope.log[0].task_id


def test_card_needs_a_token_and_tasks_belong_to_their_user(serve):
    run = SlowRun()
    url = serve(SpecialistExecutor(run, StubVerifier(), DelegationLimits(call_timeout=5, delegation_timeout=6,
                                                                        request_timeout=10)))
    assert httpx.get(url + ".well-known/agent-card.json").status_code == 401
    assert a2a_client.fetch_card(url, "mallory-token", 2).code == "card_refused"
    assert a2a_client.fetch_card(url, "alice-token", 2).status == "ok"

    ids: list[str] = []
    worker = threading.Thread(target=a2a_client.run_task, args=(url, "alice-token", "hi", None, None),
                              kwargs={"deadline": time.monotonic() + 8, "on_task_id": ids.append}, daemon=True)
    worker.start()
    wait_for(lambda: ids and run.started.is_set())
    assert "error" in get_task(url, "bob-token", ids[0])  # bob cannot see alice's task...
    assert a2a_client.cancel_task(url, "bob-token", ids[0], timeout=2) is False  # ...or cancel it
    assert not run.saw_cancel.is_set()
    assert a2a_client.cancel_task(url, "alice-token", ids[0], timeout=2) is True
    wait_for(run.saw_cancel.is_set)
    worker.join(timeout=5)


# ------------------------------------------------------------------- cancel
def test_client_cancel_sends_cancel_task_and_stops_the_specialists_run(serve):
    run = SlowRun()
    url = serve(SpecialistExecutor(run, StubVerifier(), DelegationLimits(call_timeout=8, delegation_timeout=9,
                                                                        request_timeout=10)))
    scope = DelegationScope(DelegationLimits(call_timeout=8, delegation_timeout=9, request_timeout=10))
    out: dict = {}
    worker = threading.Thread(target=lambda: out.update(delegate(url, scope)), daemon=True)
    worker.start()
    wait_for(run.started.is_set)
    wait_for(lambda: scope._running)  # the task id came back in the first streamed event
    started = time.monotonic()
    assert scope.cancel("request_cancelled") == 1  # what POST /chat/cancel or a disconnect calls
    worker.join(timeout=5)
    assert out["code"] == "request_cancelled" and time.monotonic() - started < 3
    wait_for(run.saw_cancel.is_set)  # the run inside the specialist saw it, between steps
    task_id = scope.cancelled_tasks[0]
    assert get_task(url, "alice-token", task_id)["result"]["status"]["state"] == "TASK_STATE_CANCELED"


def test_a_specialist_that_ignores_its_deadline_is_cancelled_explicitly(serve):
    stubborn = Stubborn()
    url = serve(stubborn)
    scope = DelegationScope(DelegationLimits(call_timeout=0.5, delegation_timeout=1.5, request_timeout=5))
    started = time.monotonic()
    out = delegate(url, scope)
    assert out["code"] == "deadline_exceeded" and 0.4 < time.monotonic() - started < 2.5
    wait_for(lambda: stubborn.cancelled)  # CancelTask reached the agent: not just a closed connection
    assert stubborn.cancelled == [scope.log[0].task_id]


def test_the_request_deadline_cancels_running_tasks(serve):
    stubborn = Stubborn()
    url = serve(stubborn)
    limits = DelegationLimits(call_timeout=2, delegation_timeout=2.5, request_timeout=3)
    scope = DelegationScope(limits)
    scope.deadline = time.monotonic() + 0.6  # most of the request is already spent
    scope.start_watchdog()
    out = delegate(url, scope)
    scope.close()
    assert out["code"] == "deadline_exceeded"
    wait_for(lambda: stubborn.cancelled)
    assert stubborn.cancelled == [scope.log[0].task_id]


def test_the_specialist_keeps_to_the_callers_deadline(serve):
    run = SlowRun()
    url = serve(SpecialistExecutor(run, StubVerifier(), DelegationLimits(call_timeout=30, delegation_timeout=31,
                                                                        request_timeout=32)))
    scope = DelegationScope(DelegationLimits(call_timeout=0.6, delegation_timeout=2, request_timeout=3))
    out = delegate(url, scope)
    assert out["code"] == "deadline_exceeded"  # it failed its own task first, with the safe code
    wait_for(run.saw_cancel.is_set)


# ---------------------------------------------------------- specialist side
def test_a_delegation_deeper_than_the_limit_is_rejected(serve):
    run = SlowRun()
    url = serve(SpecialistExecutor(run, StubVerifier(), DelegationLimits()))
    outcome = a2a_client.run_task(url, "alice-token", "pass it on", None, {"gap.delegation": {"depth": 2}},
                                  deadline=time.monotonic() + 5)
    assert outcome.state == "TASK_STATE_REJECTED" and outcome.data == {"code": "delegation_depth_exceeded"}
    assert not run.started.is_set()


def test_failures_go_back_as_safe_codes_without_internals(serve):
    def broken(prompt, token, cancel, deadline):
        raise RuntimeError("db password=hunter2 at /srv/app/internal.py line 42")

    url = serve(SpecialistExecutor(broken, StubVerifier(), DelegationLimits()))
    outcome = a2a_client.run_task(url, "alice-token", "x", None, None, deadline=time.monotonic() + 5)
    assert outcome.state == "TASK_STATE_FAILED" and outcome.data == {"code": "agent_failed"}
    assert "hunter2" not in json.dumps(outcome.__dict__) and "internal.py" not in outcome.text


def test_the_specialist_reads_the_request_text_and_its_structured_fields(serve):
    run = SlowRun()
    url = serve(SpecialistExecutor(run, StubVerifier(), DelegationLimits()))
    threading.Thread(target=a2a_client.run_task, daemon=True,
                     args=(url, "alice-token", "Refund ORD-1001 $5", {"order_id": "ORD-1001", "amount": 5.0}, None),
                     kwargs={"deadline": time.monotonic() + 3}).start()
    wait_for(run.started.is_set)
    assert run.prompts == ['Refund ORD-1001 $5\n\nDetails: {"amount": 5.0, "order_id": "ORD-1001"}']


# ------------------------------------------------------------- the concierge
@pytest.fixture
def concierge_app(monkeypatch):
    """The concierge's FastAPI app with identity stubbed and a turn that runs until it is cancelled."""
    from gap.agents import concierge

    monkeypatch.setattr(concierge, "verifier", lambda: StubVerifier())
    monkeypatch.setattr(concierge, "read_secret", lambda name: "secret")
    monkeypatch.setattr(concierge, "exchange_token_sync", lambda *a, **k: "gateway-token")
    seen: dict = {}

    def handle(message, user_token, gateway_token, *, subject=None, scope=None):
        seen["scope"] = scope
        scope.track("task-7", "http://specialist", "gateway-token")  # a delegation is running
        stopped = scope.event.wait(timeout=5)
        return {"reply": "stopped" if stopped else "finished", "tools": [], "trace": [],
                "request_id": scope.request_id}

    cancels: list = []
    monkeypatch.setattr(concierge, "handle", handle)
    monkeypatch.setattr(concierge, "cancel_task", lambda *a, **k: cancels.append(a[2]) or True)
    return concierge, seen, cancels


def test_post_chat_cancel_cancels_the_running_specialist_task(concierge_app):
    from fastapi.testclient import TestClient

    concierge, seen, cancels = concierge_app
    client = TestClient(concierge.app)
    rid = uuid.uuid4().hex
    out: dict = {}
    worker = threading.Thread(target=lambda: out.update(client.post(
        "/chat", json={"message": "refund", "request_id": rid},
        headers={"Authorization": "Bearer alice-token"}).json()), daemon=True)
    worker.start()
    wait_for(lambda: rid in concierge._active)
    bob = client.post("/chat/cancel", json={"request_id": rid}, headers={"Authorization": "Bearer bob-token"})
    assert bob.status_code == 404 and not seen["scope"].event.is_set()  # not bob's request
    resp = client.post("/chat/cancel", json={"request_id": rid}, headers={"Authorization": "Bearer alice-token"})
    assert resp.json() == {"cancelled": True, "request_id": rid, "tasks_cancelled": 1}
    worker.join(timeout=5)
    assert out["reply"] == "stopped" and cancels == ["task-7"]


def test_a_client_disconnect_cancels_the_request_explicitly(concierge_app):
    concierge, seen, cancels = concierge_app
    body = json.dumps({"message": "refund"}).encode()
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": "/chat",
             "raw_path": b"/chat", "query_string": b"", "scheme": "http", "server": ("test", 80),
             "client": ("test", 1), "root_path": "",
             "headers": [(b"content-type", b"application/json"), (b"authorization", b"Bearer alice-token"),
                         (b"content-length", str(len(body)).encode())]}

    async def run():
        sent = asyncio.Event()
        gone_at = time.monotonic() + 0.3  # the client goes away while the turn runs

        async def receive():  # like uvicorn: a disconnect that already happened is returned at once
            if not sent.is_set():
                sent.set()
                return {"type": "http.request", "body": body, "more_body": False}
            if time.monotonic() >= gone_at:
                return {"type": "http.disconnect"}
            await asyncio.sleep(3600)

        async def send(message):
            pass

        await asyncio.wait_for(concierge.app(scope, receive, send), timeout=10)

    asyncio.run(run())
    assert seen["scope"].cancelled == "request_cancelled" and cancels == ["task-7"]
