"""A daily token budget per tenant, with alerts at 80% and 100%.

Usage is counted per tenant per UTC day, in this process. A call is refused once the
tenant has used its whole budget for the day; the call that crosses the line is not cut
off (its tokens are only known when it ends). Each threshold alerts once per tenant per
day, as a content-free audit event ``llm.budget`` and a metric.
"""

from __future__ import annotations

import datetime as dt
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass

THRESHOLDS = (0.8, 1.0)
DEFAULT_DAILY_TOKENS = 2_000_000


class BudgetExceeded(RuntimeError):
    def __init__(self, tenant: str, used: int, limit: int):
        super().__init__(f"tenant {tenant!r} has used its daily token budget ({used}/{limit})")
        self.tenant, self.used, self.limit = tenant, used, limit


@dataclass(frozen=True)
class Alert:
    tenant: str
    threshold: float
    used: int
    limit: int
    day: str

    def to_dict(self) -> dict:
        return {"tenant": self.tenant, "threshold": self.threshold, "used": self.used, "limit": self.limit}


def _today() -> str:
    return dt.datetime.now(dt.UTC).date().isoformat()


def _default_alert(alert: Alert) -> None:
    from gap.privacy import audit

    audit.write("llm.budget", **alert.to_dict())


class TokenBudget:
    def __init__(self, limits: Mapping[str, int] | None = None, *, default: int | None = None,
                 today: Callable[[], str] = _today, alert: Callable[[Alert], None] | None = None):
        self.limits = dict(limits or {})
        self.default = default if default is not None else int(os.environ.get("GAP_TENANT_DAILY_TOKENS",
                                                                               DEFAULT_DAILY_TOKENS))
        self.today, self.alert = today, alert or _default_alert
        self._lock = threading.Lock()
        self._used: dict[tuple[str, str], int] = {}
        self._alerted: set[tuple[str, str, float]] = set()

    def limit(self, tenant: str) -> int:
        return self.limits.get(tenant, self.default)

    def used(self, tenant: str) -> int:
        with self._lock:
            return self._used.get((tenant, self.today()), 0)

    def check(self, tenant: str) -> None:
        """Raise :class:`BudgetExceeded` if the tenant has nothing left today."""
        used, limit = self.used(tenant), self.limit(tenant)
        if used >= limit:
            raise BudgetExceeded(tenant, used, limit)

    def charge(self, tenant: str, tokens: int) -> list[Alert]:
        """Add a finished call's tokens; return (and send) the alerts this crossed."""
        if tokens <= 0:
            return []
        with self._lock:
            day = self.today()
            for key in [k for k in self._used if k[1] != day]:  # yesterday's counts are no longer needed
                del self._used[key]
            self._alerted = {a for a in self._alerted if a[1] == day}
            used = self._used.get((tenant, day), 0) + tokens
            self._used[(tenant, day)] = used
            limit = self.limit(tenant)
            fired = []
            for threshold in THRESHOLDS:
                if used >= threshold * limit and (tenant, day, threshold) not in self._alerted:
                    self._alerted.add((tenant, day, threshold))
                    fired.append(Alert(tenant, threshold, used, limit, day))
        for a in fired:
            self.alert(a)
        return fired
