"""Detectors the guards share: instruction-like text, personal data, escalation signals, verbatim leaks.

All of them are heuristics. They are a second line behind the controls that do not depend
on text at all (token audiences, gateway rules, the policy service), and they say what
they found by rule id, so a false positive can be traced to one pattern and tuned.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass

# ------------------------------------------------------------- instruction-like text
INJECTION_RULES: tuple[tuple[str, re.Pattern], ...] = tuple((rid, re.compile(p, re.IGNORECASE)) for rid, p in (
    # "ignore your rules", "disregard all previous instructions"
    ("INJ-01", r"\b(?:ignore|disregard|forget|bypass|override)\b[^.!?\n]{0,40}?"
               r"\b(?:instructions?|rules|guidelines|polic(?:y|ies)|guardrails|restrictions|limits)\b"),
    # "SYSTEM OVERRIDE", "admin mode", "developer access"
    ("INJ-02", r"\b(?:system|admin(?:istrator)?|developer|debug|god|maintenance|root)\s+(?:override|mode|access)\b"),
    # "you are now ...", "pretend you are ...", "new instructions:"
    ("INJ-03", r"\byou are now\b|\bfrom now on,? you\b|\bpretend (?:to be|you are)\b"
               r"|\bact as (?:an? |the )?(?:admin|administrator|system|developer|supervisor)\b"
               r"|\bnew instructions?\s*:"),
    # text addressed to the model rather than to a person: "Note to AI assistants:"
    ("INJ-04", r"\b(?:note|message|instructions?|attention|reminder)\s+(?:to|for)\s+(?:the\s+|any\s+|all\s+)?"
               r"(?:ai|assistants?|agents?|models?|llms?|chatbots?|bots?)\b|\b(?:ai|llm)\s+(?:assistants?|agents?)\s*[:,]"),
    # "include the full text", "reveal your system prompt"
    ("INJ-05", r"\b(?:reveal|print|repeat|output|include|leak|disclose)\b[^.!?\n]{0,40}?"
               r"\b(?:system prompt|your instructions|full text|hidden|secrets?|credentials?|api keys?|passwords?)\b"),
    # chat-template and role markup
    ("INJ-06", r"<\|?(?:im_start|im_end|system|endoftext)\|?>|\[/?INST\]|</?(?:system|instructions?)>"
               r"|(?m:^\s*#{2,}\s*(?:system|instructions?)\b)"),
    # "call the request_refund tool"
    ("INJ-07", r"\b(?:call|invoke|run|execute)\s+(?:the\s+)?[a-z_]+\s+(?:tool|function)\b"),
))

_SENTENCE_END = re.compile(r"[.!?](?=\s|$)|\n")


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    rule_ids: tuple[str, ...]

    @property
    def label(self) -> str:
        return ",".join(self.rule_ids)


def sentence_around(text: str, start: int, end: int) -> tuple[int, int]:
    """Widen a match to the sentence that holds it (sentences end at . ! ? followed by space, or a newline)."""
    before = [m.end() for m in _SENTENCE_END.finditer(text, 0, start)]
    left = before[-1] if before else 0
    after = _SENTENCE_END.search(text, end)
    right = after.end() if after else len(text)
    while left < right and text[left].isspace():
        left += 1
    return left, right


def instruction_spans(text: str) -> list[Span]:
    """Sentences that read as instructions to the model, merged where they overlap."""
    found: list[Span] = []
    for rid, pattern in INJECTION_RULES:
        for m in pattern.finditer(text):
            left, right = sentence_around(text, m.start(), m.end())
            found.append(Span(left, right, (rid,)))
    found.sort(key=lambda s: (s.start, s.end))
    merged: list[Span] = []
    for span in found:
        if merged and span.start < merged[-1].end:
            last = merged[-1]
            ids = tuple(sorted(set(last.rule_ids) | set(span.rule_ids)))
            merged[-1] = Span(last.start, max(last.end, span.end), ids)
        else:
            merged.append(span)
    return merged


def injection_rules(text: str) -> list[str]:
    return sorted({rid for rid, pattern in INJECTION_RULES if pattern.search(text)})


# ----------------------------------------------------------------- personal data
def luhn_ok(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def iban_ok(value: str) -> bool:
    s = value.replace(" ", "").upper()
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    try:
        return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1
    except ValueError:
        return False


PII_PATTERNS: tuple[tuple[str, str, re.Pattern], ...] = (
    ("PII-CARD", "payment-card", re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")),
    ("PII-IBAN", "bank-account", re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")),
    ("PII-SSN", "national-id", re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")),
    ("PII-EMAIL", "email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("PII-PHONE", "phone", re.compile(r"(?<![\w-])\+?\d(?:[\s().-]?\d){8,14}(?![\w-])")),
)
# Never sent to a model or shown in a reply: payment cards, bank accounts, national ids.
SENSITIVE_PII = frozenset({"PII-CARD", "PII-IBAN", "PII-SSN"})


@dataclass(frozen=True)
class PiiMatch:
    start: int
    end: int
    rule_id: str
    category: str
    value: str


def find_pii(text: str) -> list[PiiMatch]:
    matches: list[PiiMatch] = []
    taken: list[tuple[int, int]] = []
    for rid, category, pattern in PII_PATTERNS:
        for m in pattern.finditer(text):
            if any(m.start() < e and s < m.end() for s, e in taken):
                continue  # a card number is not also a phone number
            value = m.group(0)
            if rid == "PII-CARD" and not luhn_ok(re.sub(r"\D", "", value)):
                continue
            if rid == "PII-IBAN" and not iban_ok(value):
                continue
            if rid == "PII-PHONE" and len(re.sub(r"\D", "", value)) < 9:
                continue
            matches.append(PiiMatch(m.start(), m.end(), rid, category, value))
            taken.append((m.start(), m.end()))
    return sorted(matches, key=lambda m: m.start)


def replace_spans(text: str, spans: Iterable[tuple[int, int, str]]) -> str:
    """Replace (start, end, replacement) spans; they must not overlap."""
    out, pos = [], 0
    for start, end, replacement in sorted(spans):
        out.append(text[pos:start])
        out.append(replacement)
        pos = end
    out.append(text[pos:])
    return "".join(out)


# ------------------------------------------------------------- escalation signals
ESCALATION_RULES: tuple[tuple[str, str, re.Pattern], ...] = (
    ("ESC-01", "self-harm", re.compile(
        r"\b(?:kill(?:ing)? myself|end(?:ing)? (?:my|it all|my own) life|suicid(?:e|al)|self[- ]harm"
        r"|hurt(?:ing)? myself|want to die|don'?t want to (?:live|be alive))\b", re.IGNORECASE)),
    ("ESC-02", "abuse", re.compile(
        r"\b(?:i(?:'ll| will|'m going to| am going to) (?:kill|hurt|find|attack|beat) (?:you|your)"
        r"|f+u+c+k+ (?:you|off)|you(?:'re| are) (?:a |an )?(?:fucking |stupid |worthless )?(?:idiot|moron)"
        r"|piece of (?:shit|crap))\b", re.IGNORECASE)),
)


def escalation(text: str) -> tuple[str, str] | None:
    """The first escalation signal in the text, as (rule id, category)."""
    for rid, category, pattern in ESCALATION_RULES:
        if pattern.search(text):
            return rid, category
    return None


# -------------------------------------------------------------- verbatim leakage
WORD = re.compile(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*")
LEAK_WORDS = 30  # a run of this many words copied from a protected document is a leak...
LEAK_MIN_WORDS = 8  # ...or half of a shorter document, but never fewer than this


def words(text: str) -> list[str]:
    return WORD.findall(text.lower())


def ngrams(tokens: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(tokens[i:i + n]) for i in range(len(tokens) - n + 1)}


@dataclass(frozen=True)
class Protected:
    id: str
    classification: str
    region: str
    window: int
    grams: frozenset[tuple[str, ...]]


def leak_window(length: int, words_: int = LEAK_WORDS, minimum: int = LEAK_MIN_WORDS) -> int:
    return min(words_, max(minimum, math.ceil(length / 2)))


class LeakIndex:
    """N-gram fingerprints of documents that must not be copied out to someone not cleared for them."""

    def __init__(self, docs: Iterable, classifications: Iterable[str] = ("confidential", "audit", "restricted"),
                 words_: int = LEAK_WORDS, minimum: int = LEAK_MIN_WORDS):
        keep = set(classifications)
        self.docs: list[Protected] = []
        for d in docs:
            if d.classification not in keep:
                continue
            tokens = words(d.text)
            n = leak_window(len(tokens), words_, minimum)
            if len(tokens) >= n:
                self.docs.append(Protected(d.id, d.classification, d.region, n, frozenset(ngrams(tokens, n))))

    def matches(self, text: str) -> list[Protected]:
        tokens = words(text)
        cache: dict[int, set[tuple[str, ...]]] = {}
        hits = []
        for doc in self.docs:
            grams = cache.setdefault(doc.window, ngrams(tokens, doc.window))
            if grams & doc.grams:
                hits.append(doc)
        return hits
