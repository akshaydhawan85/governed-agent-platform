"""Conversation memory across sessions, kept only with the person's consent.

Nothing is stored for a person who has not opted in to ``conversation-memory``, and
consent is checked again on every read, so a revoke stops recall on the next call.
Revoking also deletes what was kept (see ``gap.policy.service``, which wires the
registry's change hook to :meth:`ConversationMemory.forget`).

Records are JSON lines in ``GAP_MEMORY_STORE`` (default ``.local/memory.jsonl``), file
mode 600, appended under the same lock the erasure code takes.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from gap.privacy.audit import append_line
from gap.privacy.consent import ConsentRegistry
from gap.privacy.jsonl import rewrite

PURPOSE = "conversation-memory"


def default_path() -> Path:
    return Path(os.environ.get("GAP_MEMORY_STORE", ".local/memory.jsonl"))


class ConversationMemory:
    def __init__(self, consent: ConsentRegistry, path: Path | str | None = None):
        self.consent = consent
        self.path = Path(path) if path is not None else default_path()

    def remember(self, user: str, turn_id: str, message: str, reply: str) -> bool:
        """Keep one turn. Returns False, and keeps nothing, without the person's consent."""
        if not self.consent.check(user, PURPOSE):
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        record = {"ts": round(time.time(), 3), "user": user, "turn_id": turn_id, "message": message, "reply": reply}
        append_line(self.path, json.dumps(record))
        return True

    def recall(self, user: str, limit: int = 10) -> list[dict]:
        if not self.consent.check(user, PURPOSE) or not self.path.exists():
            return []
        mine = [r for r in (json.loads(line) for line in self.path.read_text().splitlines() if line.strip())
                if r.get("user") == user]
        return mine[-limit:]

    def forget(self, user: str) -> int:
        return rewrite(self.path, lambda record: None if record.get("user") == user else record)
