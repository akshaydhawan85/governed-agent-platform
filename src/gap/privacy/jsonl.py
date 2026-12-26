"""Read and rewrite the local JSON-lines stores under the lock their writers take.

A rewrite (erasure, pseudonymisation, retention) happens in place: the same file is
truncated and written again while an exclusive ``flock`` is held. Writers that append
through :func:`gap.privacy.audit.append_line` wait for the lock and then append to the
same file, so none of their lines is lost. (Replacing the file with a new one would let
a writer that opened the old file append to a file nobody reads any more.)
"""

from __future__ import annotations

import fcntl
import json
from collections.abc import Callable, Iterator
from pathlib import Path


def records(path: Path | None) -> Iterator[dict]:
    if path is None or not path.is_file():
        return
    for line in path.read_text().splitlines():
        if line.strip():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def rewrite(path: Path | None, transform: Callable[[dict], dict | None]) -> int:
    """Apply ``transform`` to every record; ``None`` drops it. Returns how many records changed or went."""
    if path is None or not path.is_file():
        return 0
    changed = 0
    with path.open("r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            out: list[str] = []
            for line in fh.read().splitlines():
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    out.append(line)  # not ours to judge; keep it as it was
                    continue
                new = transform(record) if isinstance(record, dict) else record
                if new is None or new != record:
                    changed += 1
                if new is not None:
                    out.append(json.dumps(new))
            fh.seek(0)
            fh.write("".join(line + "\n" for line in out))
            fh.truncate()
            fh.flush()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return changed
