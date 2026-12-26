"""Model parity: may an agent fall back to its secondary model?

Only if the secondary model has passed the same release gate for this agent version.
``python evals/gate.py --live --secondary`` runs the suite on the secondary model and
writes ``evals/parity/<agent>.json``:

    {"agent", "agent_version", "primary_model", "secondary_model", "passed", "run_id", "date"}

``fallback_allowed`` is what a circuit breaker asks before switching models. It fails
closed: no record, an unreadable record, a different agent version, a record for other
models than the agent is configured with, or a failed run all mean no.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import yaml

from gap.evalgate import EVALS

RECORD_FIELDS = ("agent", "agent_version", "primary_model", "secondary_model", "passed", "run_id", "date")


def parity_dir() -> Path:
    return Path(os.environ.get("GAP_PARITY_DIR", EVALS / "parity"))


def agents_file() -> Path:
    return Path(os.environ.get("GAP_AGENTS_FILE", EVALS / "agents.yaml"))


def agent_configs() -> dict[str, dict]:
    path = agents_file()
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text()) or {}


def record_path(agent: str) -> Path:
    if not agent or "/" in agent or agent.startswith("."):
        raise ValueError(f"bad agent name {agent!r}")
    return parity_dir() / f"{agent}.json"


def load_record(agent: str) -> dict | None:
    try:
        record = json.loads(record_path(agent).read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and all(k in record for k in RECORD_FIELDS) else None


def fallback_allowed(agent: str, version: str) -> bool:
    """True only if a passing parity record exists for exactly this agent version and model pair."""
    try:
        record = load_record(agent)
    except ValueError:
        return False
    if record is None or record["agent"] != agent or str(record["agent_version"]) != str(version):
        return False
    if record["passed"] is not True:
        return False
    config = agent_configs().get(agent)
    if config is not None and (record["primary_model"] != config.get("primary_model")
                               or record["secondary_model"] != config.get("secondary_model")):
        return False
    return True


def write_record(agent: str, agent_version: str, primary_model: str, secondary_model: str, passed: bool,
                 run_id: str, date: str) -> Path:
    path = record_path(agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = dict(zip(RECORD_FIELDS, (agent, agent_version, primary_model, secondary_model, bool(passed), run_id,
                                      date), strict=True))
    path.write_text(json.dumps(record, indent=2) + "\n")
    return path
