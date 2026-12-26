"""Guardrails: an input guard, a guard on every tool result, and an output guard.

See ``docs/guardrails.md``. The guards are heuristics and sit behind the controls that do
not depend on text (token audiences, gateway rules, the policy service). Verdicts carry
rule ids and categories; logs and spans never carry the text.
"""

from gap.guardrails.guards import Clearance, GuardConfig, GuardContext, InputGuard, OutputGuard, ResultGuard
from gap.guardrails.verdict import Action, Finding, Verdict

__all__ = ["Action", "Clearance", "Finding", "GuardConfig", "GuardContext", "InputGuard", "OutputGuard",
           "ResultGuard", "Verdict"]
