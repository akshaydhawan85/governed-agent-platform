"""Five authorization layers. Each one can narrow what a request may do; none can widen it.

    L1 channel      the tools a sign-in channel offers, and the most sensitive documents it may show
    L2 subject      the user's own scopes, and the data subject's consent for each tool's purpose
    L3 agent        the tools the acting agent had when the session started (frozen for the session)
    L4 tool policy  the policy engine's decision for this tool and resource (``PolicyEngine``)
    L5 data         which records: the region the policy allows, a customer's own records only

Each layer looks at the request on its own and returns a :class:`Grant`: the tools it
permits, the regions, classifications and refund limit it permits, and rules a record
must pass. :func:`authorize` combines the grants with :meth:`Grant.meet`, which only
ever intersects sets, takes the lower limit and adds record rules (logical AND). So the
result of N layers is never more permissive than the result of any N-1 of them, in any
order. ``tests/test_authz_layers.py`` checks that property on random layers and requests.

"Frozen at session start" (L3): the first call of a session records the agent's tools
under the policy of that moment. A later relaxation of the policy does not add tools to
that session; a later tightening still removes them, because L3 grants the frozen set
intersected with the current one.

The three tables these layers read (``tools``, ``channels``, ``agents``) live in
``policies.yaml`` next to the role rules L4 uses.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from gap.policy.engine import PolicyEngine

GATEWAYS = frozenset({"agent-gateway"})


class ConsentCheck(Protocol):
    def check(self, subject: str | None, purpose: str) -> bool: ...


def _meet_sets(a: frozenset[str] | None, b: frozenset[str] | None) -> frozenset[str] | None:
    if a is None:
        return b
    if b is None:
        return a
    return a & b


def _min(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


@dataclass(frozen=True)
class RowRule:
    """A test every visible record must pass. ``name`` explains a refusal; the test is not compared."""

    name: str
    test: Callable[[Mapping[str, Any]], bool] = field(compare=False, repr=False)

    def __call__(self, row: Mapping[str, Any]) -> bool:
        try:
            return bool(self.test(row))
        except Exception:  # noqa: BLE001 - a rule that cannot decide hides the record
            return False


@dataclass(frozen=True)
class Grant:
    """What one layer, or a combination of layers, permits. ``None`` means "no limit from here"."""

    tools: frozenset[str] | None = None
    regions: frozenset[str] | None = None
    classifications: frozenset[str] | None = None
    max_amount: float | None = None
    rows: tuple[RowRule, ...] = ()
    reason: str = ""

    def meet(self, other: Grant) -> Grant:
        """The most either grant permits that both permit."""
        return Grant(tools=_meet_sets(self.tools, other.tools),
                     regions=_meet_sets(self.regions, other.regions),
                     classifications=_meet_sets(self.classifications, other.classifications),
                     max_amount=_min(self.max_amount, other.max_amount),
                     rows=self.rows + other.rows,
                     reason=self.reason or other.reason)

    def allows(self, tool: str) -> bool:
        return self.tools is None or tool in self.tools

    def visible(self, row: Mapping[str, Any]) -> bool:
        """Whether a record (an order, a document, a refund request) is inside this grant."""
        if self.regions is not None:
            region = row.get("region")
            # "ALL" marks a record meant for every region; it still needs some region to be allowed.
            if region is None or not (region in self.regions or (region == "ALL" and self.regions)):
                return False
        if self.classifications is not None and "classification" in row:
            if row["classification"] not in self.classifications:
                return False
        if self.max_amount is not None and "amount" in row:
            try:
                if float(row["amount"]) > self.max_amount:
                    return False
            except (TypeError, ValueError):
                return False
        return all(rule(row) for rule in self.rows)

    def filter(self, rows: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        return [r for r in rows if self.visible(r)]

    def obligations(self) -> dict[str, Any]:
        """The same limits in the shape the tool servers already apply (``regions: ["*"]`` is any)."""
        out: dict[str, Any] = {"regions": ["*"] if self.regions is None else sorted(self.regions)}
        if self.classifications is not None:
            out["classifications"] = sorted(self.classifications)
        if self.max_amount is not None:
            out["max_amount"] = self.max_amount
        if self.rows:
            out["row_rules"] = [r.name for r in self.rows]
        return out


TOP = Grant()


def tool_key(name: str) -> str:
    """``orders_get_order`` (agentgateway) or ``orders___get_order`` (AgentCore) -> ``orders.get_order``."""
    return re.sub(r"^([a-z0-9-]+?)_+", r"\1.", name, count=1) if "." not in name else name


@dataclass(frozen=True)
class AuthzRequest:
    """One tool call, described by everything the layers may look at."""

    tool: str
    user: str
    roles: tuple[str, ...]
    region: str
    scopes: frozenset[str]
    channel: str
    actors: tuple[str, ...] = ()  # oldest first, as in ActChain
    session_id: str | None = None
    customer_id: str | None = None  # set when the signed-in user is a customer
    data_subject: str | None = None  # the customer this call is about, when the caller knows
    resource: Mapping[str, Any] | None = None  # the record acted on (region, status, amount, customer_id)

    @classmethod
    def from_identity(cls, identity, tool: str, **kwargs: Any) -> AuthzRequest:
        claims = identity.claims or {}
        return cls(tool=tool_key(tool), user=identity.user, roles=tuple(identity.roles), region=identity.region,
                   scopes=frozenset(identity.scopes), channel=identity.channel,
                   actors=tuple(reversed(identity.actors)), customer_id=claims.get("customer_id"), **kwargs)

    @property
    def agent(self) -> str | None:
        """The agent acting for the user: the nearest actor that is not a gateway."""
        return next((a for a in reversed(self.actors) if a not in GATEWAYS), None)

    def subject(self) -> dict[str, Any]:
        return {"sub": self.user, "roles": list(self.roles), "region": self.region}


class Layer(Protocol):
    name: str

    def grant(self, request: AuthzRequest) -> Grant: ...


PolicySource = Callable[[], Mapping[str, Any]]


class ChannelLayer:
    """L1: the channel the user signed in through decides the most any request from it may do."""

    name = "L1 channel"

    def __init__(self, policies: PolicySource):
        self.policies = policies

    def grant(self, request: AuthzRequest) -> Grant:
        rule = self.policies().get("channels", {}).get(request.channel)
        if rule is None:
            return Grant(tools=frozenset(), reason=f"channel '{request.channel}' is not known")
        classifications = rule.get("classifications")
        return Grant(tools=frozenset(rule.get("tools", ())),
                     classifications=frozenset(classifications) if classifications is not None else None,
                     reason=f"channel '{request.channel}' does not offer {request.tool}")


class SubjectConsentLayer:
    """L2: the user's own scopes, and the data subject's consent for each tool's purpose.

    The data subject is the signed-in customer, or the customer the call is about when
    the caller names one. When neither is known (a support agent listing orders), the
    purpose is checked for every record instead, by the record's ``customer_id``.
    """

    name = "L2 subject and consent"

    def __init__(self, policies: PolicySource, consent: ConsentCheck):
        self.policies = policies
        self.consent = consent

    def grant(self, request: AuthzRequest) -> Grant:
        catalog = self.policies().get("tools", {})
        person = request.data_subject or request.customer_id
        tools, reason = set(), ""
        for tool, spec in catalog.items():
            if spec.get("scope") not in request.scopes:
                if tool == request.tool:
                    reason = f"the token lacks the '{spec.get('scope')}' scope"
                continue
            purpose = spec.get("purpose")
            if purpose and person is not None and not self.consent.check(person, purpose):
                if tool == request.tool:
                    reason = f"the customer has not agreed to '{purpose}'"
                continue
            tools.add(tool)
        rows: tuple[RowRule, ...] = ()
        purpose = catalog.get(request.tool, {}).get("purpose")
        if purpose:
            consent = self.consent
            rows = (RowRule(f"consent:{purpose}", lambda row: consent.check(row.get("customer_id"), purpose)),)
        return Grant(tools=frozenset(tools), rows=rows, reason=reason or f"{request.tool} is not a known tool")


class SessionRegistry:
    """The tool scope each (session, agent) had when the session started. Bounded and expiring."""

    def __init__(self, ttl: float = 8 * 3600, max_sessions: int = 10_000, clock: Callable[[], float] = time.time):
        self.ttl, self.max_sessions, self.clock = ttl, max_sessions, clock
        self._frozen: OrderedDict[tuple[str, str], tuple[float, frozenset[str]]] = OrderedDict()
        self._lock = threading.Lock()

    def freeze(self, session_id: str, agent: str, current: frozenset[str]) -> frozenset[str]:
        """Return the scope recorded at the session's first call, recording ``current`` if this is it."""
        now = self.clock()
        with self._lock:
            key = (session_id, agent)
            entry = self._frozen.get(key)
            if entry is None or now - entry[0] > self.ttl:
                entry = (now, current)
                self._frozen[key] = entry
            self._frozen.move_to_end(key)
            while len(self._frozen) > self.max_sessions:
                self._frozen.popitem(last=False)
            return entry[1]


class AgentSessionLayer:
    """L3: the acting agent's tools, as they were when the session started."""

    name = "L3 agent session scope"

    def __init__(self, policies: PolicySource, sessions: SessionRegistry):
        self.policies = policies
        self.sessions = sessions

    def grant(self, request: AuthzRequest) -> Grant:
        agent = request.agent
        if agent is None:
            return Grant(tools=frozenset(), reason="no agent is acting for this request")
        current = frozenset(self.policies().get("agents", {}).get(agent, ()))
        # Without a session id the call is its own session: nothing earlier to freeze against.
        frozen = self.sessions.freeze(request.session_id, agent, current) if request.session_id else current
        return Grant(tools=frozen & current,
                     reason=f"agent '{agent}' did not have {request.tool} when this session started"
                     if request.tool in current else f"agent '{agent}' may not use {request.tool}")


class ToolPolicyLayer:
    """L4: the existing policy engine, for this tool's action and the record it acts on."""

    name = "L4 tool policy"

    def __init__(self, engine: PolicyEngine):
        self.engine = engine

    def grant(self, request: AuthzRequest) -> Grant:
        spec = self.engine.policies.get("tools", {}).get(request.tool)
        if spec is None:
            return Grant(tools=frozenset(), reason=f"{request.tool} is not a known tool")
        decision = self.engine.decide(request.subject(), spec["action"], dict(request.resource or {}) or None)
        if not decision.allowed:
            return Grant(tools=frozenset(), reason=decision.reason)
        ob = decision.obligations
        regions = ob.get("regions") or []
        classes = ob.get("classifications")
        return Grant(tools=frozenset({request.tool}),
                     regions=None if "*" in regions else frozenset(regions),
                     classifications=frozenset(classes) if classes is not None else None,
                     max_amount=ob.get("max_amount"))


class DataLayer:
    """L5: record-level rules that depend on who the user is, such as a customer's own orders.

    Tools marked ``records: customer`` return records that belong to one customer. For
    them a customer sees only records carrying their own ``customer_id``; a record without
    one is hidden. Shared records (support documents) are left to the other layers.
    """

    name = "L5 data"

    def __init__(self, policies: PolicySource | None = None):
        self.policies = policies or (lambda: {})

    def grant(self, request: AuthzRequest) -> Grant:
        if request.customer_id is None and "customer" not in request.roles:
            return TOP
        spec = self.policies().get("tools", {}).get(request.tool, {})
        if spec.get("records", "customer") != "customer":
            return TOP
        customer = request.customer_id
        return Grant(rows=(RowRule("own records only",
                                   lambda row: customer is not None and row.get("customer_id") == customer),),
                     reason="a customer may only see their own records")


@dataclass(frozen=True)
class AuthzDecision:
    allowed: bool
    reason: str
    grant: Grant
    denied_by: str | None = None
    layers: tuple[str, ...] = ()

    def visible(self, rows: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        return self.grant.filter(rows) if self.allowed else []

    def to_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "reason": self.reason, "denied_by": self.denied_by,
                "layers": list(self.layers), "obligations": self.grant.obligations() if self.allowed else {}}


def authorize(request: AuthzRequest, layers: Sequence[Layer]) -> AuthzDecision:
    """Meet every layer's grant; refuse at the first layer after which the tool or record is out."""
    grant, seen = TOP, []
    for layer in layers:
        layer_grant = layer.grant(request)
        grant = grant.meet(layer_grant)
        seen.append(layer.name)
        if not grant.allows(request.tool):
            return AuthzDecision(False, layer_grant.reason or f"refused by {layer.name}", grant, layer.name,
                                 tuple(seen))
        if request.resource is not None and not grant.visible(request.resource):
            return AuthzDecision(False, f"the record is outside what this request may see ({layer.name})", grant,
                                 layer.name, tuple(seen))
    return AuthzDecision(True, "allowed", grant, None, tuple(seen))


class Authorizer:
    """The five layers over one policy engine, one consent registry and one session registry."""

    def __init__(self, engine: PolicyEngine, consent: ConsentCheck, sessions: SessionRegistry | None = None):
        self.engine = engine
        self.sessions = sessions or SessionRegistry()

        def policies() -> Mapping[str, Any]:
            return self.engine.policies

        self.layers: list[Layer] = [ChannelLayer(policies), SubjectConsentLayer(policies, consent),
                                    AgentSessionLayer(policies, self.sessions), ToolPolicyLayer(engine),
                                    DataLayer(policies)]

    def authorize(self, request: AuthzRequest) -> AuthzDecision:
        return authorize(request, self.layers)
