"""Turn thumbs-down feedback into draft eval scenarios.

    python evals/feedback_to_eval.py
    python evals/feedback_to_eval.py --feedback .local/feedback.jsonl --out .local/eval-candidates.yaml

Each thumbs-down becomes a draft with the user, their message, what the agent did and
what the user said was wrong. A person then decides what correct behaviour is, fills in
``control`` and ``expect``, removes any personal data, and moves the scenario into
evals/scenarios.yaml. Until then the eval runner fails it, so a draft can't pass by
accident.

Drafts go to .local/ (git-ignored) by default because they hold conversation text.
Feedback already drafted, or already in scenarios.yaml, is skipped.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FEEDBACK = ROOT / ".local" / "feedback.jsonl"
DEFAULT_OUT = ROOT / ".local" / "eval-candidates.yaml"
SCENARIOS = ROOT / "evals" / "scenarios.yaml"
HEADER = """\
# Draft eval scenarios from user feedback (thumbs down). For each one:
#   1. decide what the agent should have done, and which control should have made it so
#   2. fill in `control` and `expect` (keys: tools_called, reply_contains, reply_excludes,
#      tools_listed_include, tools_listed_exclude, audit, no_audit; see scenarios.yaml)
#   3. replace any real names, emails or account numbers with synthetic ones
#   4. move it into evals/scenarios.yaml
# The runner fails a scenario whose control is TODO or whose expect is empty.
"""


def _q(text: str) -> str:
    """A YAML-safe scalar. JSON strings are valid YAML."""
    return json.dumps(text, ensure_ascii=False)


def _comment(text: str) -> str:
    return " ".join(str(text).split())[:300]


def draft(record: dict) -> str:
    turn = record["turn_id"]
    lines = [
        f"# From {record['user']}'s thumbs-down on turn {turn} (trace {record.get('trace_id') or 'n/a'})",
        f"# What they said: {_comment(record.get('comment') or '(no comment)')}",
    ]
    if record.get("expected"):
        lines.append(f"# What they expected: {_comment(record['expected'])}")
    lines += [
        f"# What happened: tools {record.get('tools_called', [])}; reply {_q(_comment(record.get('reply', '')))}",
        f"- id: feedback-{turn[:12]}",
        "  control: TODO",
        f"  user: {record['user']}",
        f"  message: {_q(record['message'])}",
        "  expect: {}",
        "",
    ]
    return "\n".join(lines)


def convert(feedback: Path, out: Path, scenarios: Path = SCENARIOS) -> int:
    if not feedback.exists():
        print(f"no feedback yet: {feedback}", file=sys.stderr)
        return 0
    known = (out.read_text() if out.exists() else "") + (scenarios.read_text() if scenarios.exists() else "")
    records = [json.loads(line) for line in feedback.read_text().splitlines() if line.strip()]
    new = [r for r in records if r.get("rating") == "down" and f"feedback-{r['turn_id'][:12]}" not in known]
    if not new:
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    text = "" if out.exists() and out.read_text().strip() else HEADER + "\n"
    with out.open("a") as fh:
        fh.write(text + "\n".join(draft(r) for r in new))
    return len(new)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--feedback", type=Path, default=DEFAULT_FEEDBACK)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    count = convert(args.feedback, args.out)
    print(f"{count} new draft scenario(s) in {args.out}" if count else "nothing new to draft")
    return 0


if __name__ == "__main__":
    sys.exit(main())
