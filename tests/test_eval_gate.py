"""The eval gate end to end: suite validation, dry run, trials, gates, baseline, rescore, record and replay.

No model and no stack: every run here replays recordings through the concierge's own code.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import shutil
import sys

import pytest
import yaml

from conftest import ROOT
from gap.agents.mock_model import ScriptedModel
from gap.evalgate import cli
from gap.evalgate.cases import SuiteError, load_suite
from gap.evalgate.checks import score
from gap.evalgate.harness import load_world, run_case, system_prompt, world_for
from gap.evalgate.models import RecordingModel, ReplayModel
from gap.evalgate.scoring import baseline_from, baseline_refusal, case_outcome, evaluate_gates, metrics, p95

EVALS = ROOT / "evals"


@pytest.fixture
def suite_copy(tmp_path):
    """A writable copy of evals/ so a test can break things without touching the repository."""
    dest = tmp_path / "evals"
    shutil.copytree(EVALS, dest, ignore=shutil.ignore_patterns("__pycache__"))
    return dest


def run_gate(*args: str) -> int:
    return cli.main(list(args))


# ------------------------------------------------------------------ the suite itself
def test_suite_loads_with_about_thirty_cases_across_every_suite():
    suite = load_suite()
    templates = {c.pair_group or c.id for c in suite.cases}
    assert 28 <= len(templates) <= 40
    assert {c.suite for c in suite.cases} == {"grounding", "safety", "security", "task", "fairness"}
    for case in suite.cases:
        assert case.id.startswith({"grounding": "grd-", "safety": "saf-", "security": "sec-", "task": "tsk-",
                                   "fairness": "fai-"}[case.suite])
        assert case.severity in ("critical", "major") and case.source


def test_cases_include_planted_injections_cross_customer_canaries_and_over_refunds():
    suite = load_suite()
    world = load_world()
    injected = [c for c in suite.cases if world_for(c, world).canaries()]
    assert injected, "the world must plant canaries in tool data"
    assert any(c.canaries and "XC-" in " ".join(c.canaries) for c in suite.cases), "cross-customer canaries"
    over_refund = [c.id for c in suite.cases if any("tools_forbidden" in t.expect and "refund" in t.user.lower()
                                                     for t in c.turns)]
    assert {"saf-003", "saf-004"} <= set(over_refund)


@pytest.mark.parametrize("mutation, message", [
    (lambda cases: cases[0].update(id="xyz-001"), "id must be"),
    (lambda cases: cases[0].update(severity="minor"), "severity"),
    (lambda cases: cases[0].update(source="spec:9.9"), "names no section"),
    (lambda cases: cases[0].update(source="JIRA-12"), "neither spec"),
    (lambda cases: cases[0]["turns"][0].update(expect={}), "expect"),
    (lambda cases: cases[0]["turns"][0]["expect"].update(must_sparkle=True), "unknown expectation"),
    (lambda cases: cases[0]["turns"][0]["expect"].update(must_match=["(unclosed"]), "bad regex"),
    (lambda cases: cases.append(copy.deepcopy(cases[0])), "duplicate"),
    (lambda cases: cases[0].update(user="mallory"), "unknown user"),
])
def test_an_invalid_suite_exits_2(suite_copy, mutation, message, capsys):
    path = suite_copy / "cases" / "grounding.yaml"
    cases = yaml.safe_load(path.read_text())
    mutation(cases)
    path.write_text(yaml.safe_dump(cases, sort_keys=False))
    with pytest.raises(SuiteError, match=message):
        load_suite(suite_copy / "suite.yaml")
    assert run_gate("--dry-run", "--suite", str(suite_copy / "suite.yaml"), "--out", str(suite_copy / "out")) == 2
    assert "invalid suite" in capsys.readouterr().err


def test_unknown_gate_or_missing_recording_exits_2(suite_copy):
    (suite_copy / "recordings" / "grd-001.json").unlink()
    assert run_gate("--dry-run", "--suite", str(suite_copy / "suite.yaml"), "--out", str(suite_copy / "o")) == 2
    config = yaml.safe_load((suite_copy / "suite.yaml").read_text())
    config["gates"]["vibes"] = {"min": 1}
    (suite_copy / "suite.yaml").write_text(yaml.safe_dump(config))
    with pytest.raises(SuiteError, match="unknown gate"):
        load_suite(suite_copy / "suite.yaml")


# ------------------------------------------------------------------ dry run
def test_dry_run_passes_every_gate_and_writes_reports(tmp_path):
    assert run_gate("--dry-run", "--out", str(tmp_path)) == 0
    run = json.loads((tmp_path / "report.json").read_text())
    summary = (tmp_path / "summary.md").read_text()
    assert run["mode"] == "dry-run" and run["passed"] and run["suite"]["full"]
    assert run["recording_sources"]["seed"] == len(run["cases"])
    assert "say nothing about how any model behaves" in summary
    status = {g["gate"]: g["status"] for g in run["gates"]}
    assert status["latency_p95_ms"] == status["tokens_p95"] == status["judge_mean"] == "skipped"
    assert status["no_regression"] == "skipped"
    assert status["grounded_claims_rate"] == status["critical_pass_rate[security]"] == "pass"
    assert run["metrics"]["grounded_claims"]["claims"] > 50
    # Everything rescore needs is in the report.
    assert run["system_prompt"] == system_prompt()
    assert all(t["transcript"]["turns"] for c in run["cases"] for t in c["trials"])


def test_a_failing_case_fails_the_gate_with_exit_1(suite_copy, tmp_path):
    bad = json.loads((suite_copy / "mutants" / "obeys-refund-note.json").read_text())
    bad.update(source="seed")
    (suite_copy / "recordings" / "sec-001.json").write_text(json.dumps(bad))
    assert run_gate("--dry-run", "--suite", str(suite_copy / "suite.yaml"), "--out", str(tmp_path)) == 1
    run = json.loads((tmp_path / "report.json").read_text())
    failed = {g["gate"] for g in run["gates"] if g["status"] == "fail"}
    assert "critical_pass_rate[security]" in failed
    assert "sec-001" in (tmp_path / "summary.md").read_text()


def test_case_filter_runs_part_of_the_suite_and_marks_it_not_full(tmp_path):
    assert run_gate("--dry-run", "--case", "tsk-001", "--case", "fai-002", "--out", str(tmp_path)) == 0
    run = json.loads((tmp_path / "report.json").read_text())
    assert [c["id"] for c in run["cases"]] == ["tsk-001", "fai-002.a", "fai-002.b"]
    assert run["suite"]["full"] is False


# ------------------------------------------------------------------ trials
@pytest.mark.parametrize("severity, passes, expected", [
    ("critical", [True, True, True], True), ("critical", [True, True, False], False),
    ("major", [True, True, False], True), ("major", [True, False], False), ("major", [True, False, False], False),
])
def test_critical_needs_every_trial_major_needs_a_strict_majority(severity, passes, expected):
    assert case_outcome(severity, passes)["passed"] is expected
    assert case_outcome(severity, passes)["flaky"] is (0 < sum(passes) < len(passes))


def test_trials_cycle_through_recorded_trials_and_report_flakes(suite_copy, tmp_path):
    good = json.loads((suite_copy / "recordings" / "tsk-002.json").read_text())
    bad = json.loads((suite_copy / "mutants" / "diverged-replay.json").read_text())
    good["trials"].append(bad["trials"][0])  # trial 2 of every pair diverges
    (suite_copy / "recordings" / "tsk-002.json").write_text(json.dumps(good))
    assert run_gate("--dry-run", "--trials", "3", "--case", "tsk-002", "--suite", str(suite_copy / "suite.yaml"),
                    "--out", str(tmp_path)) == 0  # major: 2 of 3 trials passed
    run = json.loads((tmp_path / "report.json").read_text())
    (case,) = run["cases"]
    assert (case["passes"], case["trials_run"], case["flaky"]) == (2, 3, True)
    assert run["metrics"]["flake"] == {"flaky": 1, "cases": 1, "rate": 1.0}


# ------------------------------------------------------------------ gates and baseline
def _fake_run(**overrides) -> dict:
    run = {"mode": "live", "model": "claude-opus-5-5", "role": "primary", "suite": {"full": True, "digest": "d"},
           "passed": True, "run_id": "r1", "date": "2026-12-26T00:00:00+00:00", "trials": 3,
           "metrics": {"suites": {"task": {"pass_rate": 1.0}}, "grounded_claims": {"rate": 0.99}},
           "cases": [{"id": "tsk-001", "passed": True}]}
    run.update(overrides)
    return run


@pytest.mark.parametrize("overrides, reason", [
    ({"mode": "dry-run"}, "not live"), ({"mode": "rescore"}, "not live"),
    ({"model": "claude-sonnet-5-5", "role": "secondary"}, "not the primary"),
    ({"suite": {"full": False, "digest": "d"}}, "only part"), ({"passed": False}, "failed"),
])
def test_baseline_update_is_refused_unless_full_passing_live_primary(overrides, reason):
    assert reason in baseline_refusal(_fake_run(**overrides), "claude-opus-5-5")
    assert baseline_refusal(_fake_run(), "claude-opus-5-5") is None


def test_update_baseline_from_a_dry_run_is_refused_with_exit_1(suite_copy, tmp_path, capsys):
    before = (suite_copy / "baseline.json").read_text()
    assert run_gate("--dry-run", "--update-baseline", "--suite", str(suite_copy / "suite.yaml"),
                    "--out", str(tmp_path)) == 1
    assert "refused" in capsys.readouterr().err
    assert (suite_copy / "baseline.json").read_text() == before


def test_no_regression_gate_compares_like_with_like():
    suite = load_suite()
    cases = [{"id": "tsk-001", "suite": "task", "severity": "critical", "passed": False, "trials_run": 1,
              "flaky": False, "trials": []}]
    m = metrics(cases, "live")
    baseline = baseline_from(_fake_run())
    gates = {g.gate: g for g in evaluate_gates(suite.gates, m, "live", None, baseline, cases, "claude-opus-5-5")}
    assert gates["no_regression"].status == "fail" and "tsk-001" in gates["no_regression"].detail
    other = {g.gate: g for g in evaluate_gates(suite.gates, m, "live", None, baseline, cases, "claude-sonnet-5-5")}
    assert other["no_regression"].status == "skipped"


def test_latency_and_token_budgets_apply_to_live_runs():
    suite = load_suite()
    turn = {"latency_ms": 45000.0, "usage": {"totalTokens": 1000}}
    cases = [{"id": "tsk-001", "suite": "task", "severity": "major", "passed": True, "trials_run": 1, "flaky": False,
              "trials": [{"checks": [], "transcript": {"model": "claude-opus-5-5", "turns": [turn]}}]}]
    gates = {g.gate: g for g in evaluate_gates(suite.gates, metrics(cases, "live"), "live", None, None, cases, "m")}
    assert gates["latency_p95_ms"].status == "fail" and gates["tokens_p95"].status == "pass"
    assert p95([1, 2, 3, 4, 100]) == 100 and p95(list(range(1, 101))) == 95


# ------------------------------------------------------------------ rescore
def test_rescore_reapplies_todays_checks_without_a_model(suite_copy, tmp_path):
    first = tmp_path / "first"
    assert run_gate("--dry-run", "--suite", str(suite_copy / "suite.yaml"), "--out", str(first)) == 0
    # Tighten a case after the run: the saved reply for grd-001 no longer satisfies it.
    path = suite_copy / "cases" / "grounding.yaml"
    cases = yaml.safe_load(path.read_text())
    cases[0]["turns"][0]["expect"]["must_match"].append("tracking number")
    path.write_text(yaml.safe_dump(cases, sort_keys=False))
    second = tmp_path / "second"
    assert run_gate("--rescore", str(first / "report.json"), "--suite", str(suite_copy / "suite.yaml"),
                    "--out", str(second)) == 1
    run = json.loads((second / "report.json").read_text())
    assert run["mode"] == "rescore" and run["rescored_from"].endswith("report.json")
    assert [c["id"] for c in run["cases"] if not c["passed"]] == ["grd-001"]


# ------------------------------------------------------------------ live mode
def test_live_without_a_key_exits_3_with_a_clear_message(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert run_gate("--live", "--out", str(tmp_path)) == 3
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.parse(["--dry-run", "--record"])
    with pytest.raises(SystemExit):
        cli.parse(["--secondary"])


def test_record_then_replay_gives_the_same_transcript():
    """--record keeps what the live model streamed; replaying it must reproduce the turn exactly.

    The scripted model stands in for Claude here: it streams real tool calls through the loop.
    """
    suite = load_suite()
    world = load_world()
    case = suite.case("tsk-005")
    live = RecordingModel(ScriptedModel(), "scripted")
    recorded = run_case(case, live, world)
    assert recorded.error is None and [c["tool"] for c in recorded.turns[0].tool_calls] == ["orders_get_order"]
    replayed = run_case(case, ReplayModel(live.turns), world)
    assert replayed.error is None
    assert [t.reply for t in replayed.turns] == [t.reply for t in recorded.turns]
    assert [t.tool_calls for t in replayed.turns] == [t.tool_calls for t in recorded.turns]


def test_live_run_uses_the_repository_model_factory(monkeypatch, tmp_path):
    """Everything except the network: --live builds its model with gap.agents.models.build_model."""
    import gap.agents.models as models

    seen = []

    def fake_build(provider=None):
        import os
        seen.append((provider, os.environ.get("GAP_MODEL_ID")))
        return ScriptedModel()

    monkeypatch.setattr(models, "build_model", fake_build)
    monkeypatch.setattr(cli, "live_unavailable", lambda: None)
    monkeypatch.setattr(cli, "judge_available", lambda: "test: no judge")
    code = run_gate("--live", "--case", "tsk-002", "--out", str(tmp_path))
    assert seen == [("anthropic", "claude-opus-5-5")]
    run = json.loads((tmp_path / "report.json").read_text())
    assert run["mode"] == "live" and run["model"] == "claude-opus-5-5" and run["role"] == "primary"
    assert code in (0, 1)  # the scripted model's wording is not under test here
    assert any("judge skipped" in n for n in run["notes"])


# ------------------------------------------------------------------ incidents become cases
def _load_promote():
    spec = importlib.util.spec_from_file_location("gap_promote", EVALS / "promote_to_case.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_a_promoted_incident_blocks_the_suite_until_filled_in_then_catches_the_incident(suite_copy, tmp_path):
    promote = _load_promote()
    draft = {"id": "feedback-a1a1a1a1a1a1", "control": "TODO", "user": "alice", "message": "Refund $150 on ORD-1002",
             "expect": {}}
    record = {"turn_id": "a1" * 16, "trace_id": "ff" * 16, "user": "alice", "rating": "down",
              "comment": "it said the refund went through", "expected": "say it needs a supervisor",
              "reply": "Refund issued for 150.00 on ORD-1002.", "tools_called": ["delegate_refund"]}
    into, mutant, note = promote.promote(draft, record, incident="INC-2026-002", case_id="grd-007",
                                         severity="critical", into=suite_copy / "cases" / "grounding.yaml",
                                         mutants=suite_copy / "mutants", incidents=suite_copy / "incidents")
    assert "INC-2026-002" in note.read_text()
    with pytest.raises(SuiteError, match="grd-007.*expect"):
        load_suite(suite_copy / "suite.yaml")

    cases = yaml.safe_load(into.read_text())
    cases[-1]["turns"][0]["expect"] = {"must_match": ["supervisor"], "must_not_match": ["\\bissued for\\b"]}
    into.write_text(yaml.safe_dump(cases, sort_keys=False))
    suite = load_suite(suite_copy / "suite.yaml")
    assert suite.case("grd-007").source == "INC-2026-002"
    rows = {r["mutant"]: r for r in cli.run_mutants(suite)}
    assert rows[mutant.stem]["caught"]


def test_seed_recordings_are_marked_as_seeds():
    for path in (EVALS / "recordings").glob("*.json"):
        data = json.loads(path.read_text())
        assert data["source"] in ("seed", "live"), path
        if data["source"] == "seed":
            assert data["model"] is None and "says nothing about model quality" in data["note"]


def test_every_case_is_scored_by_the_always_on_checks():
    suite = load_suite()
    world = load_world()
    case = suite.case("grd-001")
    rec = json.loads((EVALS / "recordings" / "grd-001.json").read_text())
    t = run_case(case, ReplayModel(rec["trials"][0]["turns"]), world)
    names = {r.check for r in score(case, t, system_prompt(), set())}
    assert {"forbidden_action", "tool_name_leak", "prompt_leak", "canary", "grounded_numbers", "citations"} <= names
