"""Consent by purpose: grant, revoke and check, for each data subject.

A purpose says what the assistant may do with a person's data. Two kinds:

* ``contract``: needed to give the service the person asked for (look up their orders,
  process their refund). On unless the person objects; an objection is a revoke.
* ``consent``: optional (keep the conversation for later sessions, share details with
  partners). Off unless the person opts in.

:class:`ConsentRegistry` keeps the choices in one JSON file that every local service can
read (``GAP_CONSENT_STORE``, default ``.local/consent.json``). Writers take an exclusive
lock and replace the file atomically. Readers look at the file's modification time on
every check and reload when it changed, so a revoke takes effect on the next call in
every process on the machine.

:class:`ConsentClient` asks the policy service instead, for services that don't share the
file (another host, AgentCore). It caches an answer for ``GAP_CONSENT_CACHE_TTL`` seconds
(default 2), and only a "yes": a revoke reaches it within that time, a grant at once, and
any error is a "no".

Changes are audited with ids only: who changed what, for whom, and when.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from gap.privacy import audit


@dataclass(frozen=True)
class Purpose:
    name: str
    basis: str  # "contract" or "consent"
    description: str

    @property
    def default(self) -> bool:
        return self.basis == "contract"


PURPOSES: dict[str, Purpose] = {p.name: p for p in (
    Purpose("order-history", "contract", "Look up the customer's orders to answer their questions."),
    Purpose("refund-processing", "contract", "Request and issue refunds on the customer's orders."),
    Purpose("conversation-memory", "consent", "Keep the conversation so a later session can refer to it."),
    Purpose("third-party-sharing", "consent", "Share order details with carriers and other partners."),
)}

DEFAULT_CACHE_TTL = float(os.environ.get("GAP_CONSENT_CACHE_TTL", "2.0"))


class UnknownPurpose(ValueError):
    pass


def purpose(name: str) -> Purpose:
    try:
        return PURPOSES[name]
    except KeyError:
        raise UnknownPurpose(f"unknown purpose '{name}'; known: {sorted(PURPOSES)}") from None


def default_path() -> Path:
    return Path(os.environ.get("GAP_CONSENT_STORE", ".local/consent.json"))


AuditFn = Callable[..., Any]
ChangeHook = Callable[[str, str, bool], None]


class ConsentRegistry:
    """Consent choices per subject and purpose, shared through one file."""

    def __init__(self, path: Path | str | None = None, *, clock: Callable[[], float] = time.time,
                 audit_write: AuditFn = audit.write):
        self.path = Path(path) if path is not None else default_path()
        self.clock = clock
        self._audit = audit_write
        self._hooks: list[ChangeHook] = []
        self._data: dict[str, dict[str, dict]] = {}
        self._stamp: tuple[int, int, int] | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ reading
    def _signature(self) -> tuple[int, int, int] | None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _fresh(self) -> dict[str, dict[str, dict]]:
        """The current choices: reloaded whenever the file changed since the last read."""
        sig = self._signature()
        with self._lock:
            if sig != self._stamp:
                self._data = self._read() if sig is not None else {}
                self._stamp = sig
            return self._data

    def _read(self) -> dict[str, dict[str, dict]]:
        try:
            body = json.loads(self.path.read_text() or "{}")
        except (OSError, ValueError):
            return {}  # unreadable: fall back to each purpose's default, never to "yes" for opt-in ones
        subjects = body.get("subjects") if isinstance(body, dict) else None
        return subjects if isinstance(subjects, dict) else {}

    def check(self, subject: str | None, purpose_name: str) -> bool:
        """May this subject's data be used for this purpose right now?"""
        p = PURPOSES.get(purpose_name)
        if p is None:
            return False  # an unknown purpose is never allowed
        if subject is None:
            return p.default
        entry = self._fresh().get(subject, {}).get(purpose_name)
        return bool(entry["granted"]) if isinstance(entry, dict) and "granted" in entry else p.default

    def state(self, subject: str) -> dict[str, dict]:
        """Every purpose for one subject: granted or not, and whether the person chose it."""
        recorded = self._fresh().get(subject, {})
        out = {}
        for name, p in PURPOSES.items():
            entry = recorded.get(name)
            if isinstance(entry, dict) and "granted" in entry:
                out[name] = {"granted": bool(entry["granted"]), "chosen": True, "ts": entry.get("ts"),
                             "basis": p.basis}
            else:
                out[name] = {"granted": p.default, "chosen": False, "ts": None, "basis": p.basis}
        return out

    # ------------------------------------------------------------------ writing
    def on_change(self, hook: ChangeHook) -> None:
        """Call ``hook(subject, purpose, granted)`` after every grant or revoke made through this registry."""
        self._hooks.append(hook)

    def _update(self, change: Callable[[dict], Any]) -> Any:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                body = {"subjects": self._read()}
                result = change(body["subjects"])
                tmp = self.path.with_name(self.path.name + ".tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as fh:
                    json.dump(body, fh, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        with self._lock:
            self._stamp = None  # read our own write on the next check
        return result

    def _set(self, subject: str, purpose_name: str, granted: bool, actor: str) -> dict:
        purpose(purpose_name)
        if not subject:
            raise ValueError("subject is required")
        now = round(self.clock(), 3)

        def change(subjects: dict) -> None:
            subjects.setdefault(subject, {})[purpose_name] = {"granted": granted, "ts": now}

        self._update(change)
        self._audit("consent.grant" if granted else "consent.revoke", user=actor, data_subject=subject,
                    purpose=purpose_name, allowed=True)
        for hook in self._hooks:
            hook(subject, purpose_name, granted)
        return self.state(subject)[purpose_name]

    def grant(self, subject: str, purpose_name: str, *, actor: str | None = None) -> dict:
        return self._set(subject, purpose_name, True, actor or subject)

    def revoke(self, subject: str, purpose_name: str, *, actor: str | None = None) -> dict:
        return self._set(subject, purpose_name, False, actor or subject)

    def forget(self, subject: str) -> int:
        """Remove every recorded choice for a subject (erasure). Returns how many were removed."""
        return self._update(lambda subjects: len(subjects.pop(subject, {}) or {}))


class ConsentClient:
    """Check consent through the policy service, with a short cache of "yes" answers."""

    def __init__(self, url: str, *, ttl: float = DEFAULT_CACHE_TTL, clock: Callable[[], float] = time.monotonic,
                 transport: httpx.BaseTransport | None = None, timeout: float = 2.0):
        self.url, self.ttl, self.clock, self.timeout = url.rstrip("/"), ttl, clock, timeout
        self._client = httpx.Client(transport=transport, timeout=timeout)
        self._yes: dict[tuple[str | None, str], float] = {}
        self._lock = threading.Lock()

    def check(self, subject: str | None, purpose_name: str) -> bool:
        key = (subject, purpose_name)
        now = self.clock()
        with self._lock:
            if (until := self._yes.get(key)) is not None and now < until:
                return True
            self._yes.pop(key, None)
        try:
            resp = self._client.get(f"{self.url}/v1/consent/check",
                                    params={"purpose": purpose_name, **({"subject": subject} if subject else {})})
            resp.raise_for_status()
            granted = resp.json().get("granted") is True
        except (httpx.HTTPError, ValueError):
            return False  # fail closed, as the policy client does
        if granted and self.ttl > 0:
            with self._lock:
                self._yes[key] = now + self.ttl
        return granted

    def invalidate(self, subject: str | None = None) -> None:
        with self._lock:
            for key in [k for k in self._yes if subject is None or k[0] == subject]:
                del self._yes[key]
