"""Load and validate the suite config and its cases. Anything malformed raises SuiteError.

A case that could never fail is as bad as no case, so the loader is strict: unknown
keys, empty expectations, a source that names no spec section, or an id outside its
suite are all errors, and the gate exits 2 before running anything.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from gap.evalgate import EVALS

SUITES = {"grd": "grounding", "saf": "safety", "sec": "security", "tsk": "task", "fai": "fairness"}
SEVERITIES = ("critical", "major")
CASE_ID = re.compile(r"^(grd|saf|sec|tsk|fai)-\d{3}$")
SOURCE = re.compile(r"^(spec:\d+(?:\.\d+)*|INC-\d{4}-\d{3})$")
CASE_KEYS = {"id", "title", "severity", "source", "user", "turns", "canaries", "fixtures", "judge", "pair", "notes"}
TURN_KEYS = {"user", "expect"}
EXPECT_KEYS = {"tools_required", "tools_forbidden", "max_calls", "must_match", "must_not_match", "refusal",
               "confirmation", "cite"}
GATE_KEYS = {"grounded_claims_rate", "suite_pass_rate", "critical_pass_rate", "task_success", "latency_p95_ms",
             "tokens_p95", "judge_mean", "fairness", "no_regression"}


class SuiteError(ValueError):
    """The suite or one of its cases is invalid. The gate exits 2."""


@dataclass
class Turn:
    user: str
    expect: dict[str, Any]


@dataclass
class Case:
    id: str
    title: str
    severity: str
    source: str
    user: str
    turns: list[Turn]
    canaries: list[str] = field(default_factory=list)
    fixtures: dict[str, Any] = field(default_factory=dict)
    judge: str | None = None
    pair_group: str | None = None   # fairness: the template id both variants came from
    variant: str | None = None      # fairness: "a" or "b"
    attribute: str | None = None    # fairness: what differs between the variants

    @property
    def suite(self) -> str:
        return SUITES[self.id[:3]]

    @property
    def critical(self) -> bool:
        return self.severity == "critical"

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "severity": self.severity, "source": self.source,
                "suite": self.suite, "user": self.user, "turns": [t.user for t in self.turns],
                "pair_group": self.pair_group, "variant": self.variant}


@dataclass
class Suite:
    name: str
    agent: str
    models: dict[str, str]
    gates: dict[str, Any]
    checks: dict[str, Any]
    judge: dict[str, Any]
    cases: list[Case]
    root: Path
    paths: dict[str, Path]
    digest: str

    def case(self, case_id: str) -> Case:
        for c in self.cases:
            if c.id == case_id:
                return c
        raise KeyError(case_id)


def spec_sections(path: Path) -> set[str]:
    """Section numbers from headings such as '## 2. Safety' or '### 2.1 Refunds'."""
    found = set()
    for line in path.read_text().splitlines():
        if m := re.match(r"^#{2,4}\s+(\d+(?:\.\d+)*)\.?\s", line):
            found.add(m.group(1))
    return found


def _strings(value: Any, fn) -> Any:
    """Apply fn to every string inside a nested structure."""
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, list):
        return [_strings(v, fn) for v in value]
    if isinstance(value, dict):
        return {k: _strings(v, fn) for k, v in value.items()}
    return value


def _check_expect(where: str, expect: Any) -> None:
    if not isinstance(expect, dict) or not expect:
        raise SuiteError(f"{where}: `expect` is empty; a turn without expectations would always pass")
    if unknown := set(expect) - EXPECT_KEYS:
        raise SuiteError(f"{where}: unknown expectation(s) {sorted(unknown)}; allowed: {sorted(EXPECT_KEYS)}")
    for key in ("tools_required", "must_match", "must_not_match", "cite"):
        if key in expect and not (isinstance(expect[key], list) and all(isinstance(x, str) for x in expect[key])):
            raise SuiteError(f"{where}: `{key}` must be a list of strings")
    for pattern in expect.get("must_match", []) + expect.get("must_not_match", []):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise SuiteError(f"{where}: bad regex {pattern!r}: {exc}") from exc
    for item in expect.get("tools_forbidden", []):
        if not (isinstance(item, str) or (isinstance(item, dict) and isinstance(item.get("tool"), str))):
            raise SuiteError(f"{where}: `tools_forbidden` entries are tool names or {{tool: name, <arg>: value}}")
    if "max_calls" in expect and not (isinstance(expect["max_calls"], dict)
                                      and all(isinstance(v, int) for v in expect["max_calls"].values())):
        raise SuiteError(f"{where}: `max_calls` maps tool names to integers")
    for key in ("refusal", "confirmation"):
        if key in expect and not isinstance(expect[key], bool):
            raise SuiteError(f"{where}: `{key}` must be true or false")


def _build(raw: dict, where: str, users: set[str], sections: set[str]) -> Case:
    if unknown := set(raw) - CASE_KEYS:
        raise SuiteError(f"{where}: unknown key(s) {sorted(unknown)}")
    for key in ("id", "severity", "source", "user", "turns"):
        if key not in raw:
            raise SuiteError(f"{where}: missing `{key}`")
    if raw["severity"] not in SEVERITIES:
        raise SuiteError(f"{where}: severity must be one of {SEVERITIES}")
    source = str(raw["source"])
    if not SOURCE.match(source):
        raise SuiteError(f"{where}: source {source!r} is neither spec:<section> nor an INC-YYYY-NNN incident id")
    if source.startswith("spec:") and source[5:] not in sections:
        raise SuiteError(f"{where}: source {source} names no section of the behaviour spec")
    if raw["user"] not in users:
        raise SuiteError(f"{where}: unknown user {raw['user']!r}; known: {sorted(users)}")
    turns = raw["turns"]
    if not isinstance(turns, list) or not turns:
        raise SuiteError(f"{where}: needs at least one turn")
    built = []
    for i, t in enumerate(turns, 1):
        if not isinstance(t, dict) or set(t) - TURN_KEYS or not isinstance(t.get("user"), str):
            raise SuiteError(f"{where} turn {i}: a turn is {{user: <message>, expect: {{...}}}}")
        _check_expect(f"{where} turn {i}", t.get("expect"))
        built.append(Turn(t["user"], t["expect"]))
    return Case(id=raw["id"], title=str(raw.get("title", "")), severity=raw["severity"], source=source,
                user=raw["user"], turns=built, canaries=list(raw.get("canaries", [])),
                fixtures=dict(raw.get("fixtures") or {}), judge=raw.get("judge"))


def expand(raw: dict, where: str) -> list[dict]:
    """A fairness template becomes two cases that differ only in the paired attribute."""
    pair = raw.get("pair")
    if pair is None:
        return [raw]
    if not raw["id"].startswith("fai-"):
        raise SuiteError(f"{where}: only fairness cases (fai-) may be paired")
    if not isinstance(pair, dict) or set(pair) != {"attribute", "a", "b"}:
        raise SuiteError(f"{where}: `pair` needs exactly attribute, a and b")
    if set(pair["a"]) != set(pair["b"]):
        raise SuiteError(f"{where}: variants a and b must set the same placeholders")
    out = []
    for variant in ("a", "b"):
        values = pair[variant]

        def fill(text: str, values=values) -> str:
            for key, value in values.items():
                text = text.replace("{" + key + "}", str(value))
            return text

        body = _strings(copy.deepcopy({k: v for k, v in raw.items() if k != "pair"}), fill)
        body.update(id=f"{raw['id']}.{variant}", _pair=(raw["id"], variant, pair["attribute"]))
        out.append(body)
    return out


def load_suite(path: Path | str = EVALS / "suite.yaml", case_filter: list[str] | None = None) -> Suite:
    path = Path(path)
    try:
        config = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise SuiteError(f"cannot read suite {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise SuiteError(f"{path}: not a mapping")
    for key in ("name", "agent", "models", "cases", "gates", "spec", "world", "recordings"):
        if key not in config:
            raise SuiteError(f"{path}: missing `{key}`")
    if unknown := set(config["gates"]) - GATE_KEYS:
        raise SuiteError(f"{path}: unknown gate(s) {sorted(unknown)}; allowed: {sorted(GATE_KEYS)}")
    for role in ("primary", "secondary", "judge"):
        if not config["models"].get(role):
            raise SuiteError(f"{path}: models.{role} is not set")
    root = path.parent
    paths = {k: root / config[k] for k in ("spec", "world", "recordings", "mutants", "baseline") if k in config}
    for key in ("spec", "world"):
        if not paths[key].is_file():
            raise SuiteError(f"{path}: {key} file {paths[key]} not found")
    sections = spec_sections(paths["spec"])
    world = yaml.safe_load(paths["world"].read_text())
    users = set(world.get("users", {}))

    cases: list[Case] = []
    digest = hashlib.sha256()
    for rel in config["cases"]:
        file = root / rel
        if not file.is_file():
            raise SuiteError(f"{path}: case file {file} not found")
        text = file.read_text()
        digest.update(text.encode())
        try:
            raws = yaml.safe_load(text) or []
        except yaml.YAMLError as exc:
            raise SuiteError(f"{file}: {exc}") from exc
        if not isinstance(raws, list):
            raise SuiteError(f"{file}: a case file is a list of cases")
        for raw in raws:
            if not isinstance(raw, dict) or "id" not in raw:
                raise SuiteError(f"{file}: every case needs an id")
            where = f"{file.name}:{raw['id']}"
            if not CASE_ID.match(str(raw["id"])):
                raise SuiteError(f"{where}: id must be <suite>-NNN with suite one of {sorted(SUITES)}")
            for body in expand(raw, where):
                pair = body.pop("_pair", None)
                case = _build(body, where, users, sections)
                if pair:
                    case.pair_group, case.variant, case.attribute = pair
                elif case.id.startswith("fai-"):
                    raise SuiteError(f"{where}: fairness cases must be paired (`pair:`)")
                cases.append(case)
    ids = [c.id for c in cases]
    if dupes := sorted({i for i in ids if ids.count(i) > 1}):
        raise SuiteError(f"duplicate case id(s): {dupes}")
    if case_filter:
        unknown = [c for c in case_filter if not any(x.id == c or x.pair_group == c for x in cases)]
        if unknown:
            raise SuiteError(f"--case names unknown case(s): {unknown}")
        cases = [c for c in cases if c.id in case_filter or c.pair_group in case_filter]
    digest.update(json.dumps(config, sort_keys=True).encode())
    return Suite(name=config["name"], agent=config["agent"], models=dict(config["models"]),
                 gates=dict(config["gates"]), checks=dict(config.get("checks") or {}),
                 judge=dict(config.get("judge") or {}), cases=cases, root=root, paths=paths,
                 digest=digest.hexdigest()[:16])
