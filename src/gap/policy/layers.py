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

The live tool path reaches these layers through ``POST /v1/decide`` with a ``tool``
(:func:`layered_decision`): the MCP servers name the tool they serve, and the policy
client sends the token's scopes, channel and act chain with it. Inputs a call site
cannot supply get the defaults in :func:`decide_request`, none of which widens L4.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from gap.policy.engine import Decision, PolicyEngine

GATEWAYS = frozenset({"agent-gateway"})
# The channel a token with no ``channel`` claim is taken to come from: the one sign-in
# client this IdP has. An external IdP's tokens (AgentCore) carry no channel claim.
DEFAULT_CHANNEL = "support-console"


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
    """L3: the acting agent's tools, as they were when the session started.

    With ``require_agent`` (``/v1/authorize``) a request with no acting agent is refused.
    Without it (``/v1/decide``) such a request has no agent scope to apply, so L3 adds no
    limit: L4 still decides. The in-repo IdP never issues a tool-server token without an
    act chain, so this matters only for tokens from an external IdP.
    """

    name = "L3 agent session scope"

    def __init__(self, policies: PolicySource, sessions: SessionRegistry, *, require_agent: bool = True):
        self.policies = policies
        self.sessions = sessions
        self.require_agent = require_agent

    def grant(self, request: AuthzRequest) -> Grant:
        agent = request.agent
        if agent is None:
            if not self.require_agent:
                return TOP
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

    def __init__(self, engine: PolicyEngine, consent: ConsentCheck, sessions: SessionRegistry | None = None, *,
                 require_agent: bool = True):
        self.engine = engine
        self.sessions = sessions or SessionRegistry()

        def policies() -> Mapping[str, Any]:
            return self.engine.policies

        self.layers: list[Layer] = [ChannelLayer(policies), SubjectConsentLayer(policies, consent),
                                    AgentSessionLayer(policies, self.sessions, require_agent=require_agent),
                                    ToolPolicyLayer(engine),
                                    DataLayer(policies)]

    def authorize(self, request: AuthzRequest) -> AuthzDecision:
        return authorize(request, self.layers)


# ------------------------------------------------------------- the live tool path
def decide_request(subject: Mapping[str, Any], tool: str, *, actors: Sequence[str] = (), session_id: str | None = None,
                   data_subject: str | None = None, resource: Mapping[str, Any] | None = None) -> AuthzRequest:
    """Build the layers' request from a ``/v1/decide`` body. Defaults for what a call site may not know:

    * no ``channel``: :data:`DEFAULT_CHANNEL`, whose L1 entry offers every tool (L1 adds no limit);
    * no ``scopes``: L2 refuses, as it refuses any token without the tool's scope;
    * no act chain: no agent, so L3 adds no limit (``require_agent=False``);
    * no ``session_id``: the call is its own session, so L3 grants the agent's current tools;
    * no data subject: L2 checks consent per record instead, by the record's ``customer_id``.

    Each layer's grant is met with L4's, so none of these defaults can allow what L4 refuses.
    """
    return AuthzRequest(tool=tool_key(tool), user=str(subject.get("sub", "")), roles=tuple(subject.get("roles") or ()),
                        region=str(subject.get("region", "")), scopes=frozenset(subject.get("scopes") or ()),
                        channel=str(subject.get("channel") or DEFAULT_CHANNEL), actors=tuple(actors),
                        session_id=session_id, customer_id=subject.get("customer_id"), data_subject=data_subject,
                        resource=resource)


def _narrow(obligations: Mapping[str, Any], grant: Grant) -> dict[str, Any]:
    """L4's obligations, in L4's own shape and order, cut down to what every layer allows."""
    out = dict(obligations)
    if grant.regions is not None:
        regions = list(out.get("regions") or [])
        out["regions"] = sorted(grant.regions) if "*" in regions else [r for r in regions if r in grant.regions]
    if grant.classifications is not None:
        if "classifications" in out:
            out["classifications"] = [c for c in out["classifications"] if c in grant.classifications]
        else:
            out["classifications"] = sorted(grant.classifications)
    if grant.max_amount is not None and out.get("max_amount") is not None:
        out["max_amount"] = min(float(out["max_amount"]), grant.max_amount)
    return out


def layered_decision(authorizer: Authorizer, request: AuthzRequest, action: str) -> Decision:
    """``/v1/decide`` for a named tool: L4's decision, narrowed by L1, L2, L3 and L5.

    L4 decides first, unchanged: when it refuses, its decision is the answer, reason and all.
    When it allows, the five layers must allow too, and the obligations the tool server
    applies (regions, classifications, refund limit) are L4's, narrowed by the other layers.
    A record rule the server cannot apply (L5's "own records only" on a list) refuses.
    """
    base = authorizer.engine.decide(request.subject(), action, dict(request.resource) if request.resource else None)
    if not base.allowed:
        return base
    spec = authorizer.engine.policies.get("tools", {}).get(request.tool)
    if spec is None or spec.get("action") != action:
        return Decision(False, f"{request.tool} is not a tool for '{action}'")
    result = authorizer.authorize(request)
    if not result.allowed:
        return Decision(False, f"{result.reason} ({result.denied_by})")
    # A consent rule tests each record's customer_id. Tool servers apply regions and
    # classifications, not record rules, so on a list the consent rule is not applied per
    # record (L2 has already checked the data subject, when the request names one). Any
    # other record rule (L5) cannot be left out, so the request is refused instead.
    unapplied = [r.name for r in result.grant.rows if not r.name.startswith("consent:")]
    if unapplied and request.resource is None:
        return Decision(False, f"{', '.join(unapplied)}: this tool server cannot filter records by that rule "
                               "(ask /v1/authorize with the rows)")
    return Decision(True, base.reason, _narrow(base.obligations, result.grant))
