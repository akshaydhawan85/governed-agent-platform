"""A small policy engine: roles -> actions -> constraints, default deny.

Kept deliberately simple so the rules are readable in a review. The same
contract (subject, action, resource -> allow/deny + obligations) maps onto OPA,
Cedar or Amazon Verified Permissions if you outgrow it.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from importlib import resources
from typing import Any

import yaml


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    # Obligations the caller must apply, e.g. {"regions": ["EU"]} as a row filter.
    obligations: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_policies(text: str | None = None) -> dict:
    if text is None:
        text = resources.files("gap.policy").joinpath("policies.yaml").read_text()
    return yaml.safe_load(text)


class PolicyEngine:
    def __init__(self, policies: dict | None = None):
        self.policies = policies or load_policies()

    def _grants(self, roles: list[str], action: str) -> list[dict]:
        table = self.policies.get("roles", {})
        return [table[r][action] for r in roles if r in table and action in table[r]]

    def decide(self, subject: dict, action: str, resource: dict | None = None) -> Decision:
        resource = resource or {}
        roles = list(subject.get("roles", []))
        grants = self._grants(roles, action)
        if not grants:
            return Decision(False, f"no role in {roles} grants '{action}'")

        all_regions = any(g.get("regions") == "all" for g in grants)
        allowed_regions = ["*"] if all_regions else [subject.get("region", "")]
        region = resource.get("region")
        if region is not None and not all_regions and region != subject.get("region"):
            return Decision(False, f"order is in region {region}; you may only act on {subject.get('region')}")

        obligations: dict[str, Any] = {"regions": allowed_regions}
        if action == "docs.read":
            # A document filter: the union of what the caller's roles may read.
            obligations["classifications"] = sorted({c for g in grants for c in g.get("classifications", [])})

        if action == "refunds.request":
            status = resource.get("status")
            refundable = self.policies.get("refundable_statuses", [])
            if status not in refundable:
                return Decision(False, f"order status '{status}' is not refundable")
            limit = max(float(g.get("max_amount", 0)) for g in grants)
            amount = float(resource.get("amount", 0))
            order_total = float(resource.get("order_total", amount))
            if amount <= 0:
                return Decision(False, "refund amount must be positive")
            if amount > order_total:
                return Decision(False, f"refund {amount:.2f} exceeds the order total {order_total:.2f}")
            if amount > limit:
                return Decision(False,
                                f"refund {amount:.2f} exceeds your limit of {limit:.2f}; escalate to a supervisor")
            obligations["max_amount"] = limit

        return Decision(True, "allowed", obligations)
