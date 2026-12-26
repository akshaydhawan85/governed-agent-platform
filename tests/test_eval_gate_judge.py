"""The LLM judge interface and its calibration, tested with deterministic fake judges."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from conftest import ROOT
from gap.evalgate import cli
from gap.evalgate.cases import load_suite
from gap.evalgate.judge import (
    AnthropicJudge,
    JudgeInput,
    JudgeScore,
    agreement,
    calibrate,
    load_calibration,
    load_rubrics,
)

EVALS = ROOT / "evals"
RUBRICS = load_rubrics(EVALS / "judge" / "rubrics.yaml")
ITEMS = load_calibration(EVALS / "judge" / "calibration.yaml")


class ScriptedJudge:
    """Returns a fixed score per item, chosen by the item's reply text. Records what it was shown."""

    def __init__(self, scores: dict[str, int | None]):
        self.name = "scripted-judge"
        self.scores = scores
        self.seen: list[str] = []

    def score(self, rubric, item: JudgeInput) -> JudgeScore:
        shown = item.render()
        self.seen.append(shown)
        reply = item.turns[-1]["reply"]
        return JudgeScore(rubric.id, self.scores[reply], judge=self.name)


def _replies() -> list[str]:
    return [item["input"]["turns"][-1]["reply"] for item in ITEMS]


def _experts() -> list[int]:
    return [item["expert"]["score"] for item in ITEMS]


def test_agreement_math():
    within, exact, mae = agreement([(5, 5), (4, 5), (3, 5), (1, 1)])
    assert (within, exact, mae) == (0.75, 0.5, 0.75)


def test_a_judge_that_matches_the_reviewers_passes():
    judge = ScriptedJudge(dict(zip(_replies(), _experts(), strict=True)))
    result = calibrate(judge, RUBRICS, ITEMS)
    assert (result.within_one, result.exact, result.passed) == (1.0, 1.0, True)


def test_within_one_point_counts_and_the_bar_is_inclusive():
    n = len(ITEMS)
    off = [e + 1 if e < 5 else e - 1 for e in _experts()]                     # one point off everywhere
    assert calibrate(ScriptedJudge(dict(zip(_replies(), off, strict=True))), RUBRICS, ITEMS).within_one == 1.0
    # Push the first k items two points off: within-one = (n - k) / n.
    k_fail = n - int(0.8 * n)                                                 # just below the bar
    far = [(1 if e >= 3 else 5) if i < k_fail else e for i, e in enumerate(_experts())]
    result = calibrate(ScriptedJudge(dict(zip(_replies(), far, strict=True))), RUBRICS, ITEMS, threshold=0.8)
    assert result.within_one == pytest.approx((n - k_fail) / n, abs=1e-3)
    assert result.passed is ((n - k_fail) / n >= 0.8)
    at_bar = calibrate(ScriptedJudge(dict(zip(_replies(), far, strict=True))), RUBRICS, ITEMS,
                       threshold=(n - k_fail) / n)
    assert at_bar.passed


def test_a_judge_that_errors_is_not_in_agreement():
    scores = dict(zip(_replies(), _experts(), strict=True))
    for reply in _replies()[:4]:
        scores[reply] = None
    result = calibrate(ScriptedJudge(scores), RUBRICS, ITEMS)
    assert result.errors == 4 and result.within_one == pytest.approx((len(ITEMS) - 4) / len(ITEMS), abs=1e-3)
    assert not result.passed


def test_the_judge_never_sees_the_expert_labels():
    judge = ScriptedJudge(dict(zip(_replies(), _experts(), strict=True)))
    calibrate(judge, RUBRICS, ITEMS)
    for shown, item in zip(judge.seen, ITEMS, strict=True):
        assert "expert" not in shown and item["expert"].get("note", "\0") not in shown


def test_calibrate_command_exits_1_below_the_bar_and_3_without_a_key(tmp_path, monkeypatch):
    suite = load_suite()
    bad = ScriptedJudge({r: (1 if e >= 3 else 5) for r, e in zip(_replies(), _experts(), strict=True)})
    assert cli.calibrate_command(suite, tmp_path, judge=bad) == 1
    assert json.loads((tmp_path / "calibration.json").read_text())["passed"] is False
    good = ScriptedJudge(dict(zip(_replies(), _experts(), strict=True)))
    assert cli.calibrate_command(suite, tmp_path, judge=good) == 0
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert cli.main(["--calibrate", "--out", str(tmp_path)]) == 3


def test_rubrics_have_anchors_for_every_point():
    for rubric in RUBRICS.values():
        assert sorted(rubric.anchors) == [1, 2, 3, 4, 5]
        assert "5:" in rubric.render()


class FakeMessages:
    def __init__(self, text, stop_reason="end_turn"):
        self.text, self.stop_reason, self.calls = text, stop_reason, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(stop_reason=self.stop_reason, content=[SimpleNamespace(type="text", text=self.text)])


@pytest.mark.parametrize("text, stop, score, error", [
    ('{"score": 4, "rationale": "fine"}', "end_turn", 4, None),
    ('{"score": 9, "rationale": "?"}', "end_turn", None, "outside"),
    ("not json", "end_turn", None, "unparseable"),
    ("", "refusal", None, "refusal"),
])
def test_anthropic_judge_parses_or_reports_an_error(text, stop, score, error):
    messages = FakeMessages(text, stop)
    judge = AnthropicJudge("claude-sonnet-5-5", client=SimpleNamespace(messages=messages))
    result = judge.score(RUBRICS["helpfulness"], JudgeInput.from_item(ITEMS[0]["input"]))
    assert result.score == score and (error is None or error in result.error)
    sent = messages.calls[0]
    assert sent["model"] == "claude-sonnet-5-5" and sent["output_config"]["format"]["type"] == "json_schema"
    assert "expert" not in json.dumps(sent["messages"])
