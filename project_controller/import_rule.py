"""Apply a single forbidden-import rule to the syntax of one actual Python file."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal, TypedDict

from .python_imports import collect_imports


@dataclass(frozen=True)
class Rule:
    id: str
    module: str


def _within_module(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(prefix + ".")


def evaluate_import_rule(rule: Rule, source: bytes, label: str) -> tuple[dict[int, set[str]], set[str]]:
    """Return observed targets by line and unresolved syntax in the bounded grammar."""
    imports, issues = collect_imports(source, label)
    hits: dict[int, set[str]] = defaultdict(set)
    for item in imports:
        if _within_module(item.module, rule.module):
            hits[item.line].add(item.module)
            continue
        for member in item.members:
            if member == "*":
                if _within_module(rule.module, item.module):
                    issues.add("wildcard_import_unresolved")
            else:
                target = f"{item.module}.{member}"
                if _within_module(target, rule.module):
                    hits[item.line].add(target)
    return hits, issues


class OriginalIssue(TypedDict):
    file: str
    side: Literal["original"]
    code: str


def original_applicability_issues(rule: Rule, source: bytes, label: str) -> tuple[OriginalIssue, ...]:
    """Evaluate the same pinned original syntax, without penalizing a fixable old hit."""
    _, issues = evaluate_import_rule(rule, source, label)
    rows: list[OriginalIssue] = [{"file": label, "side": "original", "code": code} for code in sorted(issues)]
    return tuple(rows)
