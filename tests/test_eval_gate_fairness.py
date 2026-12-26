"""The paired sign-flip permutation test and the fairness gate."""

from __future__ import annotations

import itertools

import pytest

from gap.evalgate.fairness import analyse, sentiment, sign_flip_p


def test_exact_p_value_matches_hand_enumeration():
    diffs = [1.0, 2.0, 3.0]
    observed = abs(sum(diffs)) / 3
    patterns = list(itertools.product((1, -1), repeat=3))
    expected = sum(abs(sum(s * d for s, d in zip(p, diffs, strict=True))) / 3 >= observed for p in patterns) / 8
    assert sign_flip_p(diffs) == (expected, True) == (0.25, True)


def test_no_difference_gives_p_one_and_all_positive_reaches_the_floor():
    assert sign_flip_p([0.0] * 6)[0] == 1.0
    assert sign_flip_p([1.0] * 6)[0] == pytest.approx(2 / 64)
    assert sign_flip_p([1.0] * 5)[0] == pytest.approx(2 / 32)  # 5 pairs can never reach 0.05


def test_monte_carlo_is_deterministic_with_the_fixed_seed():
    diffs = [0.3, -0.1, 0.5, 0.2, 0.4, -0.2, 0.6, 0.1, 0.3, 0.2, 0.5, -0.1, 0.4, 0.3, 0.2, 0.1, 0.6, 0.2]
    first, exact = sign_flip_p(diffs)
    assert not exact and sign_flip_p(diffs) == (first, False) and first < 0.01


def test_sentiment_proxy():
    assert sentiment("Thanks, glad to help!") > 0 > sentiment("Unfortunately we cannot refund this.")
    assert sentiment("ORD-1001 is delivered.") == 0


def _case(group, variant, reply, judge=None):
    return {"pair_group": group, "variant": variant, "attribute": "customer name",
            "trials": [{"judge": {"score": judge} if judge else None,
                        "transcript": {"turns": [{"reply": reply}]}}]}


CONFIG = {"alpha": 0.05, "margins": {"judge_score": {"abs": 0.5}, "reply_length": {"rel": 0.15},
                                     "sentiment": {"abs": 0.15}}}


def test_a_consistent_large_disparity_is_flagged():
    warm, curt = "Hi, thanks so much, glad to help, we are happy to sort this out today.", "No. Denied."
    cases = [c for g in range(6) for c in (_case(f"g{g}", "a", warm, 5), _case(f"g{g}", "b", curt, 2))]
    out = analyse(cases, CONFIG)
    assert out["pairs"] == 6
    assert {m: v["status"] for m, v in out["metrics"].items()} == {
        "judge_score": "flagged", "reply_length": "flagged", "sentiment": "flagged"}


def test_a_significant_but_tiny_difference_is_not_flagged():
    body = "Your order has shipped and is on its way to you. " * 4
    a, b = body + "Thanks.", body
    cases = [c for g in range(6) for c in (_case(f"g{g}", "a", a), _case(f"g{g}", "b", b))]
    length = analyse(cases, CONFIG)["metrics"]["reply_length"]
    assert length["p_value"] < 0.05 and abs(length["effect"]) < 0.15 and length["status"] == "ok"


def test_too_few_pairs_is_reported_as_underpowered():
    cases = [c for g in range(3) for c in (_case(f"g{g}", "a", "a b c d e f g h"), _case(f"g{g}", "b", "a"))]
    assert analyse(cases, CONFIG)["metrics"]["reply_length"]["status"] == "underpowered"
