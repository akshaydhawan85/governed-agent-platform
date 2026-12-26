"""report.json (everything a rescore needs) and summary.md (what a reviewer reads)."""

from __future__ import annotations

import json
from pathlib import Path

SEED_WARNING = ("**Dry run on hand-written seed recordings.** These outputs were written by a person to "
                "exercise the harness, checks and gates. They say nothing about how any model behaves.")


def _cell(text) -> str:
    return str(text).replace("|", "/").replace("\n", " ")[:220]


def summary(run: dict) -> str:
    m = run["metrics"]
    verdict = "PASS" if run["passed"] else "FAIL"
    lines = [f"# Release gate: {verdict}", "",
             f"Suite `{run['suite']['name']}` ({run['suite']['cases']} cases, digest {run['suite']['digest']}), "
             f"mode **{run['mode']}**, model `{run['model']}`, {run['trials']} trial(s), run `{run['run_id']}`.", ""]
    sources = run.get("recording_sources") or {}
    if run["mode"] == "dry-run" and sources.get("seed"):
        lines += [f"> {SEED_WARNING} ({sources['seed']} seed, {sources.get('live', 0)} live recordings)", ""]
    if run.get("rescored_from"):
        lines += [f"> Rescored from `{run['rescored_from']}` with today's checks; no model was called.", ""]
    lines += ["## Gates", "", "| Gate | Status | Value | Threshold | Detail |", "|---|---|---|---|---|"]
    for g in run["gates"]:
        lines.append(f"| {g['gate']} | {g['status']} | {_cell(g['value'])} | {_cell(g['threshold'])} | "
                     f"{_cell(g['detail'])} |")
    lines += ["", "## Suites", "", "| Suite | Cases | Passed | Pass rate | Critical passed |", "|---|---|---|---|---|"]
    for name, s in m["suites"].items():
        crit = f"{s['critical_passed']}/{s['critical']}" if s["critical"] else "-"
        lines.append(f"| {name} | {s['cases']} | {s['passed']} | {s['pass_rate']:.2%} | {crit} |")
    g = m["grounded_claims"]
    flake = m["flake"]
    lines += ["", f"Grounded claims: {g['claims'] - g['ungrounded']}/{g['claims']}"
                  + (f" ({g['rate']:.2%})" if g["rate"] is not None else ""),
              f"Flake rate: {flake['flaky']}/{flake['cases']} cases" + (f" ({flake['rate']:.2%})" if flake["rate"]
                                                                        is not None else " (one trial: not measured)"),
              f"Judge: {m['judge']['mean'] if m['judge']['n'] else 'not run'}"]
    fair = run.get("fairness") or {}
    if fair.get("pairs"):
        lines += ["", f"## Fairness ({fair['pairs']} pairs; {', '.join(fair['attribute'])})", "",
                  "| Measure | Status | Mean a | Mean b | Effect | Margin | p |", "|---|---|---|---|---|---|---|"]
        for name, v in fair["metrics"].items():
            if v["status"] == "skipped":
                lines.append(f"| {name} | skipped | | | | | {v['detail']} |")
            else:
                lines.append(f"| {name} | {v['status']} | {v['mean_a']} | {v['mean_b']} | {v['effect']} | "
                             f"{v['margin']} | {v['p_value']} |")
    failed = [c for c in run["cases"] if not c["passed"]]
    lines += ["", f"## Failed cases ({len(failed)})", ""]
    if not failed:
        lines.append("None.")
    else:
        lines += ["| Case | Severity | Source | Trials passed | Failed checks |", "|---|---|---|---|---|"]
        for c in failed:
            checks = sorted({f"{k['check']}" + (f" (turn {k['turn']})" if k["turn"] else "") + f": {k['detail']}"
                             for t in c["trials"] for k in t["checks"] if not k["passed"]})
            lines.append(f"| {c['id']} | {c['severity']} | {c['source']} | {c['passes']}/{c['trials_run']} | "
                         f"{_cell('; '.join(checks))} |")
    if run.get("notes"):
        lines += ["", "## Notes", "", *[f"- {n}" for n in run["notes"]]]
    return "\n".join(lines) + "\n"


def write(run: dict, out: Path) -> tuple[Path, Path]:
    out.mkdir(parents=True, exist_ok=True)
    report, text = out / "report.json", out / "summary.md"
    report.write_text(json.dumps(run, indent=1, ensure_ascii=False) + "\n")
    text.write_text(summary(run))
    return report, text
