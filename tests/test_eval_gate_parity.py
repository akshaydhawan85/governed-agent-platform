"""Model parity: no agent may fall back to its secondary model without a passing parity run."""

from __future__ import annotations

import json

import pytest
import yaml

from gap.evalgate.cases import load_suite
from gap.evalgate.parity import agent_configs, fallback_allowed, load_record, write_record


def test_no_agent_config_allows_fallback_without_a_passing_parity_record():
    configs = agent_configs()
    assert configs, "evals/agents.yaml lists no agents"
    offenders = [name for name, cfg in configs.items()
                 if cfg.get("allow_fallback") and not fallback_allowed(name, str(cfg["version"]))]
    assert offenders == [], f"allow_fallback is true without a passing parity record: {offenders}"


def test_the_gate_suite_and_the_agent_config_name_the_same_models():
    suite = load_suite()
    cfg = agent_configs()[suite.agent]
    assert (cfg["primary_model"], cfg["secondary_model"]) == (suite.models["primary"], suite.models["secondary"])


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    agents = tmp_path / "agents.yaml"
    agents.write_text(yaml.safe_dump({"concierge": {"version": "1.2.0", "primary_model": "claude-opus-5-5",
                                                    "secondary_model": "claude-sonnet-5-5", "allow_fallback": True}}))
    monkeypatch.setenv("GAP_PARITY_DIR", str(tmp_path / "parity"))
    monkeypatch.setenv("GAP_AGENTS_FILE", str(agents))
    return tmp_path


def _write(passed=True, version="1.2.0", secondary="claude-sonnet-5-5"):
    return write_record("concierge", version, "claude-opus-5-5", secondary, passed, "run-1", "2026-12-26")


def test_fallback_needs_a_passing_record_for_this_exact_version(isolated):
    assert fallback_allowed("concierge", "1.2.0") is False          # no record
    path = _write()
    assert set(json.loads(path.read_text())) == {"agent", "agent_version", "primary_model", "secondary_model",
                                                 "passed", "run_id", "date"}
    assert fallback_allowed("concierge", "1.2.0") is True
    assert fallback_allowed("concierge", "1.3.0") is False          # a new version needs a new parity run
    assert fallback_allowed("refunds-specialist", "1.2.0") is False


def test_fallback_fails_closed(isolated):
    _write(passed=False)
    assert fallback_allowed("concierge", "1.2.0") is False
    _write(secondary="claude-haiku-5-5")                            # parity was for another model
    assert fallback_allowed("concierge", "1.2.0") is False
    (isolated / "parity" / "concierge.json").write_text("{not json")
    assert fallback_allowed("concierge", "1.2.0") is False and load_record("concierge") is None
    assert fallback_allowed("../etc", "1.2.0") is False


def test_the_guard_test_would_catch_a_config_that_allows_fallback(isolated):
    """The repository test above, run against a config that allows fallback with no record."""
    configs = agent_configs()
    assert configs["concierge"]["allow_fallback"]
    assert not fallback_allowed("concierge", "1.2.0")
    _write()
    assert fallback_allowed("concierge", "1.2.0")
