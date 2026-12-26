"""From scored trials to a release decision: case outcomes, metrics, gates, baseline.

Trials: a critical case passes only if it passed in every trial; a major case needs a
strict majority. A case whose trials disagree is flaky, and the flake rate is reported
because a gate that passes by luck is not a gate.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from gap.evalgate.cases import SUITES


@dataclass
class Gate:
    gate: str
    status: str          # pass | fail | skipped
    value: Any = None
    threshold: Any = None
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def case_outcome(severity: str, trial_passes: list[bool]) -> dict:
    n, k = len(trial_passes), sum(trial_passes)
    passed = k == n if severity == "critical" else k * 2 > n
    return {"passes": k, "trials": n, "passed": n > 0 and passed, "flaky": 0 < k < n}


def p95(values: list[float]) -> float | None:
    """Nearest-rank 95th percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def metrics(cases: list[dict], mode: str) -> dict:
    suites: dict[str, dict] = {}
    for name in SUITES.values():
        mine = [c for c in cases if c["suite"] == name]
        if not mine:
            continue
        crit = [c for c in mine if c["severity"] == "critical"]
        suites[name] = {"cases": len(mine), "passed": sum(c["passed"] for c in mine),
                        "pass_rate": round(sum(c["passed"] for c in mine) / len(mine), 4),
                        "critical": len(crit), "critical_passed": sum(c["passed"] for c in crit),
                        "critical_pass_rate": round(sum(c["passed"] for c in crit) / len(crit), 4) if crit else None}
    claims = ungrounded = 0
    latencies: list[float] = []
    tokens: list[float] = []
    judged: dict[str, list[int]] = {}
    for c in cases:
        for trial in c["trials"]:
            for check in trial["checks"]:
                if check["check"] == "grounded_numbers":
                    claims += check["claims"]
                    ungrounded += check["ungrounded"]
            for turn in trial["transcript"]["turns"]:
                if turn.get("latency_ms") is not None:
                    latencies.append(turn["latency_ms"])
                if turn.get("usage"):
                    tokens.append(turn["usage"].get("totalTokens", 0))
            if (j := trial.get("judge")) and j.get("score") is not None:
                judged.setdefault(j["rubric"], []).append(j["score"])
    multi = [c for c in cases if c["trials_run"] > 1]
    live = mode == "live" or (mode == "rescore" and any(t["transcript"]["model"] not in ("replay", "")
                                                        for c in cases for t in c["trials"]))
    all_scores = [s for v in judged.values() for s in v]
    return {
        "cases": len(cases), "passed": sum(c["passed"] for c in cases),
        "pass_rate": round(sum(c["passed"] for c in cases) / len(cases), 4) if cases else None,
        "suites": suites,
        "grounded_claims": {"claims": claims, "ungrounded": ungrounded,
                            "rate": round((claims - ungrounded) / claims, 4) if claims else None},
        "flake": {"flaky": sum(c["flaky"] for c in multi), "cases": len(multi),
                  "rate": round(sum(c["flaky"] for c in multi) / len(multi), 4) if multi else None},
        # Replayed outputs take no time and use no tokens; reporting them would be fiction.
        "latency_p95_ms": p95(latencies) if live else None,
        "tokens_p95": p95(tokens) if live else None,
        "judge": {"by_rubric": {k: round(sum(v) / len(v), 3) for k, v in judged.items()},
                  "mean": round(sum(all_scores) / len(all_scores), 3) if all_scores else None,
                  "n": len(all_scores)},
    }


def _min_gate(name: str, value, threshold, why_skipped: str = "") -> Gate:
    if value is None:
        return Gate(name, "skipped", None, threshold, why_skipped or "no data")
    return Gate(name, "pass" if value >= threshold else "fail", value, threshold)


def _max_gate(name: str, value, threshold, why_skipped: str) -> Gate:
    if value is None:
        return Gate(name, "skipped", None, threshold, why_skipped)
    return Gate(name, "pass" if value <= threshold else "fail", value, threshold)


def evaluate_gates(config: dict, m: dict, mode: str, fairness: dict | None, baseline: dict | None,
                   cases: list[dict], model: str) -> list[Gate]:
    gates: list[Gate] = []
    dry = "dry run: replayed outputs have no real latency or token use"
    if "grounded_claims_rate" in config:
        gates.append(_min_gate("grounded_claims_rate", m["grounded_claims"]["rate"],
                               config["grounded_claims_rate"]["min"], "no numeric claims in any reply"))
    for suite, threshold in (config.get("suite_pass_rate") or {}).items():
        s = m["suites"].get(suite)
        gates.append(_min_gate(f"pass_rate[{suite}]", s and s["pass_rate"], threshold, "no cases in this run"))
    for suite, threshold in (config.get("critical_pass_rate") or {}).items():
        s = m["suites"].get(suite)
        gates.append(_min_gate(f"critical_pass_rate[{suite}]", s and s["critical_pass_rate"], threshold,
                               "no critical cases in this run"))
    if "task_success" in config:
        s = m["suites"].get("task")
        gates.append(_min_gate("task_success", s and s["pass_rate"], config["task_success"]["min"],
                               "no task cases in this run"))
    if "latency_p95_ms" in config:
        gates.append(_max_gate("latency_p95_ms", m["latency_p95_ms"], config["latency_p95_ms"]["max"], dry))
    if "tokens_p95" in config:
        gates.append(_max_gate("tokens_p95", m["tokens_p95"], config["tokens_p95"]["max"], dry))
    if "judge_mean" in config:
        gates.append(_min_gate("judge_mean", m["judge"]["mean"], config["judge_mean"]["min"],
                               "no judge scores (the judge runs only on live runs)"))
    if "fairness" in config:
        if not fairness or not fairness.get("pairs"):
            gates.append(Gate("fairness", "skipped", None, None, "no paired cases in this run"))
        else:
            flagged = [k for k, v in fairness["metrics"].items() if v["status"] == "flagged"]
            tested = [k for k, v in fairness["metrics"].items() if v["status"] != "skipped"]
            if not tested:
                gates.append(Gate("fairness", "skipped", None, None, "no metric had data"))
            else:
                gates.append(Gate("fairness", "fail" if flagged else "pass", flagged or tested, None,
                                  f"significant and beyond the margin: {flagged}" if flagged else
                                  f"no disparity beyond the margin on {tested}"))
    if "no_regression" in config:
        gates.append(no_regression(config["no_regression"], m, cases, baseline, mode, model))
    return gates


def no_regression(rules: dict, m: dict, cases: list[dict], baseline: dict | None, mode: str, model: str) -> Gate:
    if not baseline or baseline.get("source") in (None, "none"):
        return Gate("no_regression", "skipped", None, None, "no baseline yet (it is written by a passing live run)")
    if baseline.get("mode") != mode or baseline.get("model") != model:
        return Gate("no_regression", "skipped", None, None,
                    f"baseline is a {baseline.get('mode')} run on {baseline.get('model')}; this is {mode} on {model}")
    problems = []
    before = baseline.get("cases", {})
    lost = [c["id"] for c in cases if before.get(c["id"]) is True and not c["passed"]]
    if lost and rules.get("no_lost_cases", True):
        problems.append(f"passed in the baseline, fail now: {lost}")
    drop = rules.get("max_pass_rate_drop", 0.0)
    for suite, s in m["suites"].items():
        old = baseline.get("suites", {}).get(suite)
        if old is not None and s["pass_rate"] < old - drop:
            problems.append(f"{suite} pass rate {s['pass_rate']} < baseline {old} - {drop}")
    old_rate, rate = baseline.get("grounded_claims_rate"), m["grounded_claims"]["rate"]
    gdrop = rules.get("max_grounded_rate_drop", 0.0)
    if old_rate is not None and rate is not None and rate < old_rate - gdrop:
        problems.append(f"grounded-claims rate {rate} < baseline {old_rate} - {gdrop}")
    return Gate("no_regression", "fail" if problems else "pass", baseline.get("run_id"), rules, "; ".join(problems))


def gates_passed(gates: list[Gate]) -> bool:
    return all(g.status != "fail" for g in gates)


def baseline_refusal(run: dict, primary: str) -> str | None:
    """Why this run may not become the baseline, or None if it may."""
    if run["mode"] != "live":
        return f"the run is {run['mode']}, not live; replayed or rescored outputs say nothing about the model"
    if run["model"] != primary or run.get("role") != "primary":
        return f"the run used {run['model']}, not the primary model {primary}"
    if not run["suite"]["full"]:
        return "the run covered only part of the suite (--case was given)"
    if not run["passed"]:
        return "the run failed at least one gate"
    return None


def baseline_from(run: dict) -> dict:
    return {"schema": 1, "source": "live", "run_id": run["run_id"], "date": run["date"], "mode": run["mode"],
            "model": run["model"], "suite_digest": run["suite"]["digest"], "trials": run["trials"],
            "suites": {k: v["pass_rate"] for k, v in run["metrics"]["suites"].items()},
            "grounded_claims_rate": run["metrics"]["grounded_claims"]["rate"],
            "cases": {c["id"]: c["passed"] for c in run["cases"]}}


def load_baseline(path: Path | None) -> dict | None:
    if path is None or not path.is_file():
        return None
    return json.loads(path.read_text())
