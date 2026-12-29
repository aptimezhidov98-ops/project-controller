"""An informational ledger observation independent of a manual choice's policy verdict."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypedDict

from .recommendation import PolicyEvaluation

if TYPE_CHECKING:
    from .budget_ledger import Scope

_SCOPES: tuple[Scope, Scope, Scope] = ("task", "project", "period")


@dataclass(frozen=True)
class SnapshotSelection:
    directory: str
    project: str
    task: str
    period: str
    checkpoint_dir: str | None = None


class SnapshotReport(TypedDict):
    scope: Literal["new_simulated_reservation"]
    authorization: Literal["not_evaluated"]
    project: str
    task: str
    period: str
    status: Literal["enough_at_snapshot", "insufficient_at_snapshot", "incomplete"]
    reason: str
    remaining: dict[Scope, int | None]
    shortfall_scopes: list[Scope]
    missing_scopes: list[Scope]
    conflicting_scopes: list[Scope]


def observe_snapshot(selection: SnapshotSelection, policy: PolicyEvaluation) -> SnapshotReport:
    result: SnapshotReport = {
        "scope": "new_simulated_reservation", "authorization": "not_evaluated",
        "project": selection.project, "task": selection.task, "period": selection.period,
        "status": "incomplete", "reason": "ledger_unavailable_or_invalid",
        "remaining": {scope: None for scope in _SCOPES}, "shortfall_scopes": [],
        "missing_scopes": [], "conflicting_scopes": [],
    }
    # Ordinary policy checks work even in a Python distribution without SQLite.
    try:
        import sqlite3

        from .budget_ledger import MAX_BUDGET_UNITS, read_budget_rows, scoped_budgets
    except ImportError:
        return result
    limits, estimate = policy.declared_limits, policy.manual_estimate
    if limits is None or any(n > MAX_BUDGET_UNITS for n in limits) or (estimate is not None and estimate > MAX_BUDGET_UNITS):
        result["reason"] = "unsupported_ledger_amount"
        return result
    budgets = scoped_budgets(selection.project, selection.task, selection.period, limits)
    try:
        rows = read_budget_rows(selection.directory, budgets, checkpoint_dir=selection.checkpoint_dir)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return result
    for budget in budgets:
        row = rows[budget.kind]
        if row is None:
            result["missing_scopes"].append(budget.kind)
        elif row[0] != budget.initial:
            result["conflicting_scopes"].append(budget.kind)
        else:
            result["remaining"][budget.kind] = row[1]
            if estimate is not None and row[1] < estimate:
                result["shortfall_scopes"].append(budget.kind)
    _summarize(result, estimate)
    return result


def _summarize(result: SnapshotReport, estimate: int | None) -> None:
    if result["conflicting_scopes"]:
        result["reason"] = "limit_conflict"
    elif estimate is None:
        result["reason"] = "unknown_estimate"
    elif result["shortfall_scopes"]:
        result["status"], result["reason"] = "insufficient_at_snapshot", "observed_shortfall"
    elif result["missing_scopes"]:
        result["reason"] = "unobserved_scopes"
    else:
        result["status"], result["reason"] = "enough_at_snapshot", "three_observed_balances_cover_estimate"
