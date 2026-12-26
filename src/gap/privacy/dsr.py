"""Data-subject requests (export and erase) and retention, across every local store.

``RETENTION`` is the one table the code and ``docs/privacy.md`` follow. Each store says
what it holds, how long it is kept, and what erasure does to it:

* ``delete``: the person's records go (feedback text, conversation memory, consent choices).
* ``pseudonymise``: the records stay, with the person's id replaced by a random token that
  is not stored anywhere (access logs, traces). Counts and timings survive; the link to
  the person does not.
* ``retain``: decision records stay as they are (refund decisions, token exchanges,
  consent and erasure events). They hold ids and outcomes only, no content, and they are
  the evidence of what the platform did. They expire with the retention period.

An export returns everything the stores hold about the person, content included, to the
person (or a privacy officer). The audit record of the export or erasure holds counts.

    python -m gap.privacy.dsr purge      # apply the retention periods now
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gap.privacy import audit, jsonl
from gap.privacy.consent import ConsentRegistry
from gap.privacy.memory import default_path as memory_path
from gap.settings import settings

DAY = 86_400
# Audit events that record an access (who looked at what), as opposed to a decision.
ACCESS_EVENTS = frozenset({"orders.list", "orders.get", "docs.search"})


def _audit_path() -> Path | None:
    return None if settings.audit_log == "-" else Path(settings.audit_log)


def _feedback_path() -> Path:
    return Path(os.environ.get("GAP_FEEDBACK_LOG", ".local/feedback.jsonl"))


def _trace_path() -> Path | None:
    value = os.environ.get("GAP_TRACE_FILE", ".local/traces.jsonl")
    return Path(value) if value else None


def _span_user(record: dict) -> Any:
    return (record.get("attributes") or {}).get("user.id")


def _set_span_user(record: dict, token: str) -> dict:
    return {**record, "attributes": {**(record.get("attributes") or {}), "user.id": token}}


def _span_ts(record: dict) -> float | None:
    start = record.get("start_ns")
    return start / 1e9 if isinstance(start, int | float) else None


@dataclass(frozen=True)
class Store:
    """One kind of record in one JSON-lines file."""

    name: str
    holds: str
    path: Callable[[], Path | None]
    belongs: Callable[[dict], bool]  # is this record of this kind?
    subject_of: Callable[[dict], Any]
    on_erase: str  # "delete" | "pseudonymise" | "retain"
    retention_days: int
    timestamp: Callable[[dict], float | None] = lambda r: r.get("ts")
    pseudonymise: Callable[[dict, str], dict] = lambda r, token: {**r, "user": token}

    def about(self, record: dict, subject: str) -> bool:
        return self.belongs(record) and (self.subject_of(record) == subject or record.get("data_subject") == subject)


def _always(_: dict) -> bool:
    return True


RETENTION: tuple[Store, ...] = (
    Store("feedback", "rated turns: the message, the reply, the comment", _feedback_path, _always,
          lambda r: r.get("user"), "delete", 30),
    Store("conversation-memory", "turns kept with consent for later sessions", memory_path, _always,
          lambda r: r.get("user"), "delete", 30),
    Store("access-log", "who listed or read which orders and documents (ids only)", _audit_path,
          lambda r: r.get("event") in ACCESS_EVENTS, lambda r: r.get("user"), "pseudonymise", 90),
    Store("decision-audit", "refund decisions, token exchanges, consent and erasure events (ids only)",
          _audit_path, lambda r: r.get("event") not in ACCESS_EVENTS, lambda r: r.get("user"), "retain", 400),
    Store("traces", "spans: user id, roles, agent chain, decisions; no message text", _trace_path, _always,
          _span_user, "pseudonymise", 14, _span_ts, _set_span_user),
)


def _token(subject: str) -> str:
    """A random stand-in for the subject: the key is thrown away, so nobody can map it back."""
    return "erased-" + hmac.new(secrets.token_bytes(16), subject.encode(), hashlib.sha256).hexdigest()[:12]


class DataSubjectRequests:
    def __init__(self, consent: ConsentRegistry, stores: tuple[Store, ...] = RETENTION,
                 audit_write: Callable[..., Any] = audit.write):
        self.consent = consent
        self.stores = stores
        self._audit = audit_write

    def export(self, subject: str, *, requested_by: str) -> dict:
        data = {s.name: [r for r in jsonl.records(s.path()) if s.about(r, subject)] for s in self.stores}
        counts = {name: len(rows) for name, rows in data.items()}
        self._audit("dsr.export", user=requested_by, data_subject=subject, counts=counts, allowed=True)
        return {"subject": subject, "generated_at": round(time.time(), 3), "consent": self.consent.state(subject),
                "stores": data, "counts": counts}

    def erase(self, subject: str, *, requested_by: str) -> dict:
        token = _token(subject)
        counts: dict[str, dict[str, int]] = {}
        for store in self.stores:
            path = store.path()
            if store.on_erase == "retain":
                counts[store.name] = {"retained": sum(1 for r in jsonl.records(path) if store.about(r, subject))}
                continue

            def transform(record: dict, store: Store = store) -> dict | None:
                if not store.about(record, subject):
                    return record
                return None if store.on_erase == "delete" else store.pseudonymise(record, token)

            counts[store.name] = {"deleted" if store.on_erase == "delete" else "pseudonymised":
                                  jsonl.rewrite(path, transform)}
        counts["consent"] = {"deleted": self.consent.forget(subject)}
        # The erasure itself is a decision record: it keeps the subject id as evidence it happened.
        self._audit("dsr.erase", user=requested_by, data_subject=subject, counts=counts, allowed=True)
        return {"subject": subject, "counts": counts}


def purge(stores: tuple[Store, ...] = RETENTION, now: float | None = None) -> dict[str, int]:
    """Drop every record older than its store's retention period. Returns how many went per store."""
    now = time.time() if now is None else now
    removed: dict[str, int] = {}
    for store in stores:
        cutoff = now - store.retention_days * DAY

        def transform(record: dict, store: Store = store, cutoff: float = cutoff) -> dict | None:
            if not store.belongs(record):
                return record
            ts = store.timestamp(record)
            return None if isinstance(ts, int | float) and ts < cutoff else record

        removed[store.name] = jsonl.rewrite(store.path(), transform)
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m gap.privacy.dsr")
    parser.add_argument("command", choices=["purge", "table"])
    args = parser.parse_args()
    if args.command == "table":
        for s in RETENTION:
            print(f"{s.name:<20} {s.retention_days:>4} days  erase: {s.on_erase:<13} {s.holds}")
        return
    print(purge())


if __name__ == "__main__":
    main()
