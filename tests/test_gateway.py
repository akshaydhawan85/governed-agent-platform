"""End to end through agentgateway: every scenario and probe in evals/ must pass."""

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

_spec = importlib.util.spec_from_file_location("gap_evals", Path(__file__).parents[1] / "evals" / "run.py")
evals = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = evals  # dataclasses look their module up here
_spec.loader.exec_module(evals)


def test_governance_evals(full_stack):
    results = evals.run_all()
    assert all(r.passed for r in results), evals.report(results)
