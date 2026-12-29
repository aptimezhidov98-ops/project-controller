"""Apply a single forbidden-import rule to the syntax of one actual Python file."""

import ast
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal, TypedDict

from .python_imports import ImportRef, collect_imports, collect_tree_imports


@dataclass(frozen=True)
class Rule:
    id: str
    module: str


def _within_module(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(prefix + ".")


def evaluate_import_rule(rule: Rule, source: bytes, label: str) -> tuple[dict[int, set[str]], set[str]]:
    """Return observed targets by line and unresolved syntax in the bounded grammar."""
    return _hits(rule, *collect_imports(source, label))


def evaluate_import_tree(rule: Rule, tree: ast.Module | None, label: str,
                         issues: set[str]) -> tuple[dict[int, set[str]], set[str]]:
    """Reuse an already bounded candidate AST without a second parse."""
    return ({}, issues) if tree is None else _hits(rule, *collect_tree_imports(tree, label))


def _hits(rule: Rule, imports: list[ImportRef], issues: set[str]) -> tuple[dict[int, set[str]], set[str]]:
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
