"""Eval-gated releases for the support concierge.

Cases (evals/cases/*.yaml) describe conversations and what must and must not happen
in them. Each case runs through the concierge's own prompt, tools and agent loop, with
the model either replayed from evals/recordings/ (dry run, no secrets) or called live.
Deterministic checks score every turn; trials, gates, a baseline and an optional LLM
judge decide whether a build may ship. Entry point: ``python evals/gate.py``.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVALS = ROOT / "evals"
