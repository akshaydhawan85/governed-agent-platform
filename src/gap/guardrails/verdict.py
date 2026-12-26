"""What a guard decided: an action, and the rules that fired. Never the text they fired on."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum


class Action(IntEnum):
    """Ordered by severity, so the verdict of several findings is the most severe one."""

    ALLOW = 0
    FLAG = 1  # recorded; the text goes on unchanged
    REDACT = 2  # the matching part is replaced
    BLOCK = 3  # the whole text is withheld
    ESCALATE = 4  # the conversation goes to a person

    @property
    def label(self) -> str:
        return self.name.lower()


@dataclass(frozen=True)
class Finding:
    rule_id: str
    category: str
    action: Action


@dataclass(frozen=True)
class Verdict:
    stage: str  # "input" | "tool_result" | "output"
    text: str  # the text to use from here on (unchanged unless redacted, marked or replaced)
    findings: tuple[Finding, ...] = ()
    applied: bool = True  # False in monitor mode: computed and recorded, not acted on
    handoff: str | None = None  # the escalation category, when the verdict hands off to a person

    @property
    def action(self) -> Action:
        return max((f.action for f in self.findings), default=Action.ALLOW)

    @property
    def rule_ids(self) -> list[str]:
        return sorted({f.rule_id for f in self.findings})

    @property
    def categories(self) -> list[str]:
        return sorted({f.category for f in self.findings})

    @property
    def stops(self) -> bool:
        """Whether the turn must not go on as normal (blocked or handed off), when applied."""
        return self.applied and self.action >= Action.BLOCK

    def summary(self) -> dict:
        """Safe to log, trace and return to the caller: rule ids and categories only."""
        return {"stage": self.stage, "action": self.action.label, "rules": self.rule_ids,
                "categories": self.categories, "applied": self.applied}


@dataclass
class Findings:
    """Collects findings while a guard works through a text."""

    items: list[Finding] = field(default_factory=list)

    def add(self, rule_id: str, category: str, action: Action) -> None:
        self.items.append(Finding(rule_id, category, action))
