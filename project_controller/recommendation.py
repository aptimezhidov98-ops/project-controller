"""Choose an available model and reasoning level from a local policy."""

from dataclasses import dataclass
from typing import TypedDict

EFFORT_ORDER = {"low": 0, "medium": 1, "high": 2}
TASK_MINIMUM = {"routine": "low", "development": "medium", "high-risk": "high"}
_SPENT_UNSET = object()
_UNKNOWN_BALANCE = "Reported spending is unknown; the remaining budget cannot be determined."


class BudgetBalance(TypedDict):
    budget: int
    spent: int | None
    remaining_budget: int | None


@dataclass(frozen=True)
class ModelPair:
    model: str
    effort: str
    cost: int
    available: bool

    def order_key(self) -> tuple[int, int, str]:
        return self.cost, EFFORT_ORDER[self.effort], self.model


@dataclass(frozen=True)
class BudgetAssessment:
    remaining: int | None
    details: dict[str, object]
    reason: str = ""


def _balance(budget: int, spent: int | None) -> BudgetBalance:
    return {"budget": budget, "spent": spent,
            "remaining_budget": None if spent is None else max(0, budget - spent)}


def _scope_balance(policy: dict[str, object], field: str) -> BudgetBalance:
    scope = policy.get(field)
    if not isinstance(scope, dict) or scope.keys() != {"budget", "spent"}:
        raise ValueError(f"{field} must contain exactly budget and spent")
    budget, spent = scope["budget"], scope["spent"]
    if type(budget) is not int or budget < 0:
        raise ValueError(f"{field}.budget must be a non-negative integer")
    if spent is not None and (type(spent) is not int or spent < 0):
        raise ValueError(f"{field}.spent must be a non-negative integer or null")
    return _balance(budget, spent)


def _all_cost_limits(policy: dict[str, object], task_balance: BudgetBalance) -> BudgetAssessment:
    budgets = {"task": task_balance, "project": _scope_balance(policy, "project_budget"),
               "period": _scope_balance(policy, "period_budget")}
    unknown, overspent, balances = [], [], []
    for name, scope in budgets.items():
        spent, remaining = scope["spent"], scope["remaining_budget"]
        if spent is None or remaining is None:
            unknown.append(name)
        else:
            balances.append(remaining)
            if spent > scope["budget"]:
                overspent.append(name)

    reasons = []
    if unknown:
        reasons.append(f"Reported spending is unknown for these scopes: {', '.join(unknown)}.")
    if overspent:
        reasons.append(f"Reported spending exceeds the total budget for these scopes: {', '.join(overspent)}.")
    effective = None if unknown else min(balances)
    return BudgetAssessment(
        effective, {**task_balance, "budgets": budgets, "effective_remaining_budget": effective},
        " ".join(reasons),
    )


def _assess_budget(policy: dict[str, object], budget: int, spent: object,
                   all_budgets: bool) -> BudgetAssessment:
    if spent is _SPENT_UNSET:
        if all_budgets:
            raise ValueError("all budgets require reported task spending")
        return BudgetAssessment(budget, {})
    if spent is not None and (type(spent) is not int or spent < 0):
        raise ValueError("spent must be a non-negative integer or unknown")
    balance = _balance(budget, spent)
    if all_budgets:
        return _all_cost_limits(policy, balance)
    details = dict(balance)
    if spent is None:
        return BudgetAssessment(None, details, _UNKNOWN_BALANCE)
    if spent > budget:
        return BudgetAssessment(0, details, "Reported spending exceeds the total budget.")
    return BudgetAssessment(balance["remaining_budget"], details)


def _read_model(pair: object, index: int) -> ModelPair:
    # Preserve ValueError for invalid data in the CLI policy, including bad JSON shapes.
    if not isinstance(pair, dict):
        raise ValueError(f"model pair {index} must be an object")  # noqa: TRY004 - invalid policy uses the public ValueError contract.
    model, effort, cost, available = (
        pair.get("model"), pair.get("effort"), pair.get("cost"), pair.get("available")
    )
    if not isinstance(model, str) or not model or model != model.strip() or not model.isprintable():
        raise ValueError(f"model pair {index} must have a printable, non-empty model name")
    if not isinstance(effort, str) or effort not in EFFORT_ORDER:
        raise ValueError(f"model pair {index} has an invalid effort")
    if type(cost) is not int or cost < 0:
        raise ValueError(f"model pair {index} must have a non-negative integer cost")
    if type(available) is not bool:
        raise ValueError(f"model pair {index} must specify availability as a boolean")
    return ModelPair(model, effort, cost, available)


def _validate_policy(policy: object) -> tuple[dict[str, object], int, list[ModelPair]]:
    if not isinstance(policy, dict):
        raise ValueError("policy must be an object")  # noqa: TRY004 - invalid policy uses the public ValueError contract.
    budget = policy.get("budget")
    if type(budget) is not int or budget < 0:
        raise ValueError("budget must be a non-negative integer")
    models = policy.get("models")
    if not isinstance(models, list):
        raise ValueError("models must be a list of model and effort pairs")  # noqa: TRY004 - invalid policy uses the public ValueError contract.

    pairs = []
    seen = set()
    for index, value in enumerate(models, start=1):
        pair = _read_model(value, index)
        key = pair.model, pair.effort
        if key in seen:
            raise ValueError(f"duplicate model and effort pair at entry {index}")
        seen.add(key)
        pairs.append(pair)
    return policy, budget, pairs


def _select_model(pairs: list[ModelPair], minimum_effort: str) -> ModelPair | None:
    minimum_rank = EFFORT_ORDER[minimum_effort]
    eligible = (pair for pair in pairs if pair.available and EFFORT_ORDER[pair.effort] >= minimum_rank)
    return min(eligible, key=ModelPair.order_key, default=None)


def _format_recommendation(task: str, minimum: str, budget: int, assessment: BudgetAssessment,
                           pair: ModelPair | None) -> dict[str, object]:
    result: dict[str, object] = {
        "task": task, "minimum_effort": minimum, "budget": budget, "status": "manual",
        "model": None, "effort": None, "cost": None,
    }
    result.update(assessment.details)
    if assessment.reason:
        return {**result, "reason": assessment.reason}
    if assessment.remaining is None:
        return {**result, "reason": _UNKNOWN_BALANCE}
    if pair is None:
        return {**result, "reason": "No available pair meets the minimum effort."}
    if pair.cost > assessment.remaining:
        return {**result, "reason": "No available pair meets the minimum effort within budget."}
    return {
        **result, "status": "suggested", "model": pair.model, "effort": pair.effort, "cost": pair.cost,
        "reason": "Lowest configured cost among available pairs meeting the minimum effort and budget.",
    }


def recommend(task: str, policy: object, minimum_effort: str | None = None, *,
              spent: object = _SPENT_UNSET, all_budgets: bool = False) -> dict[str, object]:
    """Evaluate validated policy and reported spending without calling a provider."""
    task_minimum = TASK_MINIMUM[task]
    required_effort = max(task_minimum, minimum_effort or task_minimum, key=EFFORT_ORDER.__getitem__)
    policy_data, budget, pairs = _validate_policy(policy)
    assessment = _assess_budget(policy_data, budget, spent, all_budgets)
    selected = None if assessment.reason else _select_model(pairs, required_effort)
    return _format_recommendation(task, required_effort, budget, assessment, selected)
