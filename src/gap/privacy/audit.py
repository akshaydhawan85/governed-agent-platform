"""A content-free audit writer: ids, decisions and counts, never what anyone said.

The tool servers, the identity provider and the privacy endpoints all append to the
same JSON-lines audit log (``AUDIT_LOG``, default ``.local/audit.jsonl``). This writer
enforces the rule the rest of the platform follows by convention: a record may only
use the field names below, and its strings are short identifiers or reasons, not text
from a conversation, a document or a tool result. A field outside the list is a bug,
so it raises instead of being written.

Appends take an exclusive ``flock`` on the file, the same lock the erasure code takes
before it rewrites the file, so a line is never lost to a concurrent rewrite.
"""

from __future__ import annotations

import fcntl
import json
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from gap import telemetry
from gap.settings import settings

# Every field an audit record may carry. Values are ids, decisions, reasons and counts.
ALLOWED_FIELDS = frozenset({
    "ts", "event", "trace_id", "user", "via", "chain", "client", "audience", "allowed", "reason", "error",
    "data_subject", "purpose", "purposes", "stores", "counts", "stage", "action", "rules", "categories",
    "tenant", "threshold", "used", "limit", "agent", "version", "model", "order_id", "amount", "refund_id",
    "returned", "classifications", "regions", "count", "session", "tool", "layer",
})
MAX_STRING = 200

Sink = Callable[[dict], None]


class NotContentFree(ValueError):
    """A record carried a field or a value an audit line must not hold."""


def _check_value(key: str, value: Any) -> None:
    if value is None or isinstance(value, bool | int | float):
        return
    if isinstance(value, str):
        if len(value) > MAX_STRING:
            raise NotContentFree(f"audit field '{key}' is {len(value)} characters; ids and reasons only")
        return
    if isinstance(value, list | tuple):
        for item in value:
            _check_value(key, item)
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _check_value(f"{key}.{k}", v)
        return
    raise NotContentFree(f"audit field '{key}' has type {type(value).__name__}")


def content_free(record: Mapping[str, Any]) -> dict:
    """Return ``record`` if it is fit for the audit log, else raise :class:`NotContentFree`."""
    unknown = set(record) - ALLOWED_FIELDS
    if unknown:
        raise NotContentFree(f"audit fields not allowed: {sorted(unknown)}")
    for key, value in record.items():
        _check_value(key, value)
    return dict(record)


@contextmanager
def locked(path: Path, mode: str = "a") -> Iterator:
    """Open ``path`` with an exclusive lock held until the block ends."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode) as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield fh
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def append_line(path: Path, line: str) -> None:
    with locked(path) as fh:
        fh.write(line + "\n")


def write(event: str, **fields: Any) -> dict:
    """Append one content-free record to the audit log and return it."""
    record = content_free({"ts": round(time.time(), 3), "event": event, **fields})
    if trace_id := telemetry.current_trace_id():
        record["trace_id"] = trace_id
    line = json.dumps(record, sort_keys=False)
    if settings.audit_log == "-":
        print(line, file=sys.stdout, flush=True)
    else:
        append_line(Path(settings.audit_log), line)
    return record


def file_sink(record: dict) -> None:
    """Default sink for components that build their own records (the identity provider)."""
    event = record.pop("event")
    write(event, **record)
