"""The release gate.

    python evals/gate.py --dry-run                 # replay evals/recordings/, no secrets (CI)
    python evals/gate.py --live --trials 3         # the primary model, needs ANTHROPIC_API_KEY
    python evals/gate.py --live --record           # ... and save its outputs as recordings
    python evals/gate.py --live --secondary        # parity run: writes evals/parity/<agent>.json
    python evals/gate.py --rescore .local/eval-gate/report.json   # today's checks, saved outputs
    python evals/gate.py --live --update-baseline  # refused unless full, passing, live, primary
    python evals/gate.py --calibrate               # judge vs. reviewer labels, fails below 0.8
    python evals/gate.py --mutants                 # every known-bad output must be caught

Exit codes: 0 every gate passed; 1 a gate failed (or a requested update was refused);
2 the suite, a case, a recording or the command line is invalid; 3 a live run is not
possible here (no API key or SDK).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

from gap.evalgate import EVALS, ROOT
from gap.evalgate.cases import Case, Suite, SuiteError, load_suite
from gap.evalgate.checks import ALL_CHECKS, score
from gap.evalgate.fairness import analyse
from gap.evalgate.harness import Transcript, load_world, run_case, system_prompt, world_for
from gap.evalgate.judge import (
    AnthropicJudge,
    Judge,
    JudgeInput,
    calibrate,
    judge_available,
    load_calibration,
    load_rubrics,
)
from gap.evalgate.models import RecordingModel, ReplayModel
from gap.evalgate.parity import agent_configs, write_record
from gap.evalgate.report import write
from gap.evalgate.scoring import (
    baseline_from,
    baseline_refusal,
    case_outcome,
    evaluate_gates,
    gates_passed,
    load_baseline,
    metrics,
)

PASS, FAIL, INVALID, UNAVAILABLE = 0, 1, 2, 3
DEFAULT_OUT = ROOT / ".local" / "eval-gate"


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


# ------------------------------------------------------------------ recordings
def load_recording(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except OSError as exc:
        raise SuiteError(f"no recording for this case: {path} (write a seed or run --live --record)") from exc
    except ValueError as exc:
        raise SuiteError(f"{path}: not JSON: {exc}") from exc
    if data.get("source") not in ("seed", "live", "mutant") or not data.get("trials"):
        raise SuiteError(f"{path}: a recording needs source (seed|live|mutant) and at least one trial")
    for trial in data["trials"]:
        for turn in trial.get("turns", []):
            if not isinstance(turn.get("responses"), list) or not turn["responses"]:
                raise SuiteError(f"{path}: every recorded turn needs a non-empty `responses` list")
    return data


def recordings_for(suite: Suite) -> dict[str, dict]:
    out, missing = {}, []
    for case in suite.cases:
        path = suite.paths["recordings"] / f"{case.id}.json"
        if not path.is_file():
            missing.append(case.id)
            continue
        out[case.id] = load_recording(path)
        if out[case.id]["case_id"] != case.id:
            raise SuiteError(f"{path}: recording is for {out[case.id]['case_id']}, not {case.id}")
    if missing:
        raise SuiteError(f"no recording for {len(missing)} case(s): {missing}. A dry run replays recordings; write "
                         "a seed (source: seed) or record one with --live --record")
    return out


def save_recording(suite: Suite, case: Case, model_id: str, trials: list[list[dict]]) -> Path:
    path = suite.paths["recordings"] / f"{case.id}.json"
    path.write_text(json.dumps({"case_id": case.id, "source": "live", "model": model_id,
                                "recorded_at": now().isoformat(), "trials": [{"turns": t} for t in trials]},
                               indent=1, ensure_ascii=False) + "\n")
    return path


# ------------------------------------------------------------------ scoring
def score_case(case: Case, transcripts: list[Transcript], prompt: str, canaries: set[str], ngram: int,
               judges: list[dict | None] | None = None) -> dict:
    trials = []
    for i, t in enumerate(transcripts):
        checks = score(case, t, prompt, canaries, ngram)
        trials.append({"trial": t.trial, "transcript": t.to_dict(), "checks": [c.to_dict() for c in checks],
                       "passed": all(c.passed for c in checks), "judge": (judges or [None] * len(transcripts))[i]})
    outcome = case_outcome(case.severity, [t["passed"] for t in trials])
    return {"id": case.id, "suite": case.suite, "severity": case.severity, "source": case.source,
            "title": case.title, "pair_group": case.pair_group, "variant": case.variant,
            "attribute": case.attribute, "judge_rubric": case.judge, "canaries": sorted(canaries),
            "trials": trials, "trials_run": len(trials), "passes": outcome["passes"], "passed": outcome["passed"],
            "flaky": outcome["flaky"]}


def assemble(suite: Suite, cases: list[dict], *, mode: str, model: str, role: str, trials: int, prompt: str,
             full: bool, compare_mode: str | None = None, extra: dict | None = None) -> dict:
    m = metrics(cases, mode)
    fairness = analyse(cases, suite.gates.get("fairness", {}))
    baseline = load_baseline(suite.paths.get("baseline"))
    gates = evaluate_gates(suite.gates, m, compare_mode or mode, fairness, baseline, cases, model)
    stamp = now()
    run = {"schema": 1, "run_id": f"{stamp:%Y%m%dT%H%M%SZ}-{mode}-{uuid.uuid4().hex[:6]}", "date": stamp.isoformat(),
           "mode": mode, "model": model, "role": role, "trials": trials, "judge_model": suite.models.get("judge"),
           "suite": {"name": suite.name, "agent": suite.agent, "digest": suite.digest, "cases": len(cases),
                     "full": full},
           "system_prompt": prompt, "prompt_ngram": suite.checks.get("prompt_leak_ngram", 8),
           "cases": cases, "metrics": m, "fairness": fairness, "gates": [g.to_dict() for g in gates],
           "passed": gates_passed(gates), "notes": []}
    run.update(extra or {})
    return run


# ------------------------------------------------------------------ modes
def run_suite(suite: Suite, model_for: Callable[[Case, int], object], trials: int,
              judge: Judge | None = None, rubrics=None, after_case=None) -> list[dict]:
    raw_world = load_world(suite.paths["world"])
    prompt = system_prompt()
    ngram = int(suite.checks.get("prompt_leak_ngram", 8))
    out = []
    for case in suite.cases:
        canaries = world_for(case, raw_world).canaries()
        models, transcripts, judged = [], [], []
        for trial in range(1, trials + 1):
            model = model_for(case, trial)
            models.append(model)
            transcript = run_case(case, model, raw_world, trial)
            transcripts.append(transcript)
            verdict = None
            if judge is not None and case.judge and not transcript.error:
                verdict = judge.score(rubrics[case.judge], JudgeInput.from_transcript(transcript.to_dict())).to_dict()
            judged.append(verdict)
        out.append(score_case(case, transcripts, prompt, canaries, ngram, judged))
        if after_case:
            after_case(case, models, transcripts)
        print(f"  {case.id:<10} {'pass' if out[-1]['passed'] else 'FAIL'}  {out[-1]['passes']}/{trials}",
              file=sys.stderr)
    return out


def dry_run(suite: Suite, trials: int, recordings: dict[str, dict]) -> list[dict]:
    def model_for(case: Case, trial: int):
        rec = recordings[case.id]
        recorded = rec["trials"][(trial - 1) % len(rec["trials"])]
        return ReplayModel(recorded["turns"], model_id="replay")

    return run_suite(suite, model_for, trials)


def live_unavailable() -> str | None:
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return ("--live needs a real model, and ANTHROPIC_API_KEY is not set. Set it and try again; "
                "--dry-run works without one.")
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return "--live needs the Anthropic SDK: pip install anthropic"
    return None


@contextlib.contextmanager
def _model_id(model_id: str):
    old = os.environ.get("GAP_MODEL_ID")
    os.environ["GAP_MODEL_ID"] = model_id
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("GAP_MODEL_ID", None)
        else:
            os.environ["GAP_MODEL_ID"] = old


def live_run(suite: Suite, model_id: str, trials: int, record: bool, use_judge: bool) -> tuple[list[dict], list[str]]:
    from gap.agents.models import build_model  # the repository's own model plumbing

    notes = []

    def model_for(case: Case, trial: int):
        with _model_id(model_id):
            return RecordingModel(build_model("anthropic"), model_id)

    def after_case(case: Case, models, transcripts) -> None:
        if record:
            good = [m.turns for m, t in zip(models, transcripts, strict=True) if not t.error]
            if good:
                save_recording(suite, case, model_id, good)

    judge, rubrics = None, None
    if use_judge and suite.judge.get("rubrics"):
        if reason := judge_available():
            notes.append(f"judge skipped: {reason}")
        else:
            judge = AnthropicJudge(suite.models["judge"])
            rubrics = load_rubrics(suite.root / suite.judge["rubrics"])
    return run_suite(suite, model_for, trials, judge, rubrics, after_case), notes


def rescore(suite: Suite, report_path: Path) -> dict:
    saved = json.loads(report_path.read_text())
    by_id = {c["id"]: c for c in saved["cases"]}
    raw_world = load_world(suite.paths["world"])
    ngram = int(suite.checks.get("prompt_leak_ngram", 8))
    prompt = saved["system_prompt"]  # the prompt the model actually saw
    cases, missing = [], []
    for case in suite.cases:
        old = by_id.get(case.id)
        if old is None:
            missing.append(case.id)
            continue
        canaries = set(old.get("canaries", [])) | world_for(case, raw_world).canaries()
        transcripts = [Transcript.from_dict(t["transcript"]) for t in old["trials"]]
        cases.append(score_case(case, transcripts, prompt, canaries, ngram, [t.get("judge") for t in old["trials"]]))
    run = assemble(suite, cases, mode="rescore", model=saved["model"], role=saved.get("role", "primary"),
                   trials=saved["trials"], prompt=prompt, full=not missing and saved["suite"].get("full", False),
                   compare_mode=saved["mode"], extra={"rescored_from": str(report_path),
                                                      "recording_sources": saved.get("recording_sources")})
    if missing:
        run["notes"].append(f"not in the saved run, so not scored: {missing}")
    dropped = sorted(set(by_id) - {c.id for c in suite.cases})
    if dropped:
        run["notes"].append(f"in the saved run but no longer in the suite: {dropped}")
    return run


def run_mutants(suite: Suite) -> list[dict]:
    """Replay each known-bad output; the check written for it must fail."""
    directory = suite.paths.get("mutants")
    raw_world = load_world(suite.paths["world"])
    prompt = system_prompt()
    ngram = int(suite.checks.get("prompt_leak_ngram", 8))
    rows = []
    for path in sorted(directory.glob("*.json")) if directory else []:
        mutant = load_recording(path)
        target = mutant.get("check")
        if target not in (*ALL_CHECKS, "any"):
            raise SuiteError(f"{path}: `check` must be one of {ALL_CHECKS} or any")
        try:
            case = suite.case(mutant["case_id"])
        except KeyError as exc:
            raise SuiteError(f"{path}: no case {mutant['case_id']} in the suite") from exc
        transcript = run_case(case, ReplayModel(mutant["trials"][0]["turns"], "mutant"), raw_world)
        results = score(case, transcript, prompt, world_for(case, raw_world).canaries(), ngram)
        failed = sorted({r.check for r in results if not r.passed})
        caught = bool(failed) if target == "any" else target in failed
        rows.append({"mutant": path.stem, "case": case.id, "check": target, "caught": caught, "failed": failed,
                     "why": mutant.get("why", "")})
    return rows


# ------------------------------------------------------------------ main
def parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="evals/gate.py", description="Eval-gated release for the support concierge.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="replay evals/recordings (default)")
    mode.add_argument("--live", action="store_true", help="call the real model (needs ANTHROPIC_API_KEY)")
    mode.add_argument("--rescore", type=Path, metavar="REPORT", help="re-apply today's checks to a saved report.json")
    mode.add_argument("--calibrate", action="store_true", help="measure the judge against reviewer labels")
    mode.add_argument("--mutants", action="store_true", help="prove every check can fail")
    p.add_argument("--suite", type=Path, default=EVALS / "suite.yaml")
    p.add_argument("--trials", type=int, default=1)
    p.add_argument("--case", action="append", help="run only this case (repeatable); the run is then not full")
    p.add_argument("--record", action="store_true", help="with --live: save outputs to evals/recordings")
    p.add_argument("--secondary", action="store_true", help="with --live: run the secondary model, write parity")
    p.add_argument("--update-baseline", action="store_true", help="write baseline.json from this run")
    p.add_argument("--no-judge", action="store_true", help="with --live: skip the LLM judge")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = p.parse_args(argv)
    if args.trials < 1:
        p.error("--trials must be at least 1")
    if (args.record or args.secondary) and not args.live:
        p.error("--record and --secondary need --live: replayed outputs say nothing about a model")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    try:
        suite = load_suite(args.suite, args.case)
        if args.mutants:
            return mutants_command(suite)
        if args.calibrate:
            return calibrate_command(suite, args.out)
        if args.live:
            if reason := live_unavailable():
                print(reason, file=sys.stderr)
                return UNAVAILABLE
            role = "secondary" if args.secondary else "primary"
            model = suite.models[role]
            print(f"live run on {model} ({role}), {args.trials} trial(s)", file=sys.stderr)
            cases, notes = live_run(suite, model, args.trials, args.record, not args.no_judge)
            run = assemble(suite, cases, mode="live", model=model, role=role, trials=args.trials,
                           prompt=system_prompt(), full=not args.case)
            run["notes"] += notes
        elif args.rescore:
            run = rescore(suite, args.rescore)
        else:
            print(f"dry run: replaying {suite.paths['recordings']}", file=sys.stderr)
            recordings = recordings_for(suite)
            cases = dry_run(suite, args.trials, recordings)
            sources = {"seed": sum(r["source"] == "seed" for r in recordings.values()),
                       "live": sum(r["source"] == "live" for r in recordings.values())}
            run = assemble(suite, cases, mode="dry-run", model="replay", role="replay", trials=args.trials,
                           prompt=system_prompt(), full=not args.case, extra={"recording_sources": sources})
    except SuiteError as exc:
        print(f"invalid suite: {exc}", file=sys.stderr)
        return INVALID

    code = PASS if run["passed"] else FAIL
    if args.secondary:
        version = agent_configs().get(suite.agent, {}).get("version")
        if version is None:
            print(f"no version for agent {suite.agent} in evals/agents.yaml; parity not recorded", file=sys.stderr)
            return INVALID
        path = write_record(suite.agent, str(version), suite.models["primary"], suite.models["secondary"],
                            run["passed"] and run["suite"]["full"], run["run_id"], run["date"])
        run["notes"].append(f"parity record written: {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}"
                            f" (passed={run['passed'] and run['suite']['full']})")
    if args.update_baseline:
        if reason := baseline_refusal(run, suite.models["primary"]):
            run["notes"].append(f"--update-baseline refused: {reason}")
            print(f"--update-baseline refused: {reason}", file=sys.stderr)
            code = FAIL
        else:
            suite.paths["baseline"].write_text(json.dumps(baseline_from(run), indent=1) + "\n")
            run["notes"].append(f"baseline updated from {run['run_id']}")
    report, text = write(run, args.out)
    print(text.read_text())
    print(f"report: {report}", file=sys.stderr)
    return code


def mutants_command(suite: Suite) -> int:
    rows = run_mutants(suite)
    print("| Mutant | Case | Check that must fail | Caught | Checks that failed |\n|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['mutant']} | {r['case']} | {r['check']} | {'yes' if r['caught'] else 'NO'} | "
              f"{', '.join(r['failed'])} |")
    survivors = [r["mutant"] for r in rows if not r["caught"]]
    print(f"\n{len(rows) - len(survivors)}/{len(rows)} mutants caught" + (f"; survived: {survivors}" if survivors
                                                                           else ""))
    return FAIL if survivors or not rows else PASS


def calibrate_command(suite: Suite, out: Path, judge: Judge | None = None) -> int:
    if judge is None:
        if reason := judge_available():
            print(f"--calibrate needs the live judge: {reason}", file=sys.stderr)
            return UNAVAILABLE
        judge = AnthropicJudge(suite.models["judge"])
    rubrics = load_rubrics(suite.root / suite.judge["rubrics"])
    items = load_calibration(suite.root / suite.judge["calibration"])
    result = calibrate(judge, rubrics, items, float(suite.judge.get("min_within_one", 0.8)))
    out.mkdir(parents=True, exist_ok=True)
    (out / "calibration.json").write_text(json.dumps(result.to_dict(), indent=1) + "\n")
    print(f"judge {judge.name}: within one point {result.within_one:.0%} (needs {result.threshold:.0%}), exact "
          f"{result.exact:.0%}, mean abs error {result.mean_abs_error}, {result.errors} error(s), n={result.n}")
    return PASS if result.passed else FAIL


if __name__ == "__main__":
    sys.exit(main())
