"""Promote a feedback draft (from evals/feedback_to_eval.py) into a gate case tied to an incident.

    python evals/promote_to_case.py feedback-a1a1a1a1a1a1 --incident INC-2026-002 \\
        --case-id grd-007 --severity critical --into evals/cases/grounding.yaml

It writes three things:

1. the case, with ``source: <incident>`` and the user's message as its first turn. Its
   ``expect`` is empty, so the gate refuses the whole suite (exit 2) until a person says
   what correct behaviour is. A promoted case can't pass by accident.
2. a mutant, ``evals/mutants/<incident>-<case>.json``, that replays the reply the user
   complained about. ``--mutants`` then proves the new case catches the incident.
3. an incident note, ``evals/incidents/<incident>.md``, if there is none yet.

Then: fill in ``expect``, write a seed recording of the correct behaviour (or record one
with ``--live --record``), and remove any personal data from all three files.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gap.evalgate.cases import CASE_ID, SEVERITIES  # noqa: E402

INCIDENT = re.compile(r"^INC-\d{4}-\d{3}$")


def find_feedback(feedback: Path, draft_id: str) -> dict:
    prefix = draft_id.removeprefix("feedback-")
    for line in feedback.read_text().splitlines():
        if line.strip() and (record := json.loads(line))["turn_id"].startswith(prefix):
            return record
    raise SystemExit(f"no feedback record for {draft_id} in {feedback}")


def find_draft(candidates: Path, draft_id: str) -> dict:
    for draft in yaml.safe_load(candidates.read_text()) or []:
        if draft.get("id") == draft_id:
            return draft
    raise SystemExit(f"no draft {draft_id} in {candidates}")


def promote(draft: dict, record: dict, *, incident: str, case_id: str, severity: str, into: Path,
            mutants: Path, incidents: Path) -> tuple[Path, Path, Path]:
    if not INCIDENT.match(incident):
        raise SystemExit(f"incident id must look like INC-2026-002, got {incident!r}")
    if not CASE_ID.match(case_id):
        raise SystemExit(f"case id must look like grd-007 (suite prefix grd/saf/sec/tsk/fai), got {case_id!r}")
    if severity not in SEVERITIES:
        raise SystemExit(f"severity must be one of {SEVERITIES}")
    existing = into.read_text() if into.exists() else ""
    if re.search(rf"^- id: {re.escape(case_id)}\s*$", existing, re.M):
        raise SystemExit(f"{case_id} already exists in {into}")
    case = {"id": case_id, "title": f"TODO: what {incident} taught us", "severity": severity, "source": incident,
            "user": draft["user"], "turns": [{"user": draft["message"], "expect": {}}]}
    block = (f"\n# Promoted from {draft['id']} ({incident}). TODO: fill `expect`, write a seed recording,\n"
             f"# remove personal data. The gate refuses the suite until `expect` is filled in.\n"
             + yaml.safe_dump([case], sort_keys=False, allow_unicode=True, width=110))
    into.write_text(existing.rstrip("\n") + "\n" + block)

    mutant = mutants / f"{incident.lower()}-{case_id}.json"
    mutants.mkdir(parents=True, exist_ok=True)
    mutant.write_text(json.dumps({
        "case_id": case_id, "source": "mutant", "check": "any",
        "why": f"the reply from {incident} (tools then: {record.get('tools_called', [])}); the new case must fail it",
        "trials": [{"turns": [{"responses": [{"content": [{"text": record.get("reply", "")}]}]}]}]},
        indent=1, ensure_ascii=False) + "\n")

    note = incidents / f"{incident}.md"
    if not note.exists():
        incidents.mkdir(parents=True, exist_ok=True)
        note.write_text(f"# {incident}: TODO title\n\n- What happened: {record.get('comment') or 'TODO'}\n"
                        f"- Expected: {record.get('expected') or 'TODO'}\n- Trace: {record.get('trace_id')}\n"
                        f"- Control that held, or should have: TODO\n- Case: `{case_id}` in `{into.name}`\n"
                        f"- Regression proof: `evals/mutants/{mutant.name}`\n")
    return into, mutant, note


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("draft_id", help="the draft's id, e.g. feedback-a1a1a1a1a1a1")
    parser.add_argument("--incident", required=True)
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--severity", default="critical", choices=SEVERITIES)
    parser.add_argument("--into", type=Path, required=True, help="the case file, e.g. evals/cases/grounding.yaml")
    parser.add_argument("--candidates", type=Path, default=ROOT / ".local" / "eval-candidates.yaml")
    parser.add_argument("--feedback", type=Path, default=ROOT / ".local" / "feedback.jsonl")
    args = parser.parse_args()
    paths = promote(find_draft(args.candidates, args.draft_id), find_feedback(args.feedback, args.draft_id),
                    incident=args.incident, case_id=args.case_id, severity=args.severity, into=args.into,
                    mutants=ROOT / "evals" / "mutants", incidents=ROOT / "evals" / "incidents")
    print("wrote " + ", ".join(str(p) for p in paths))
    return 0


if __name__ == "__main__":
    sys.exit(main())
