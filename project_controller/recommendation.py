"""Choose an available model and reasoning level from a local policy."""

from dataclasses import dataclass
from typing import Literal, TypedDict, TypeGuard

from .declared_model_policy import (
    EFFORT_ORDER,
    TASK_MINIMUM,
    VERSION_FIELD,
    DeclaredChoice,
    DeclaredPolicySelection,
    declared_report,
    read_declared_policy,
)

_SPENT_UNSET = object()
_UNKNOWN_BALANCE = "Reported spending is unknown; the remaining budget cannot be determined."


class BudgetBalance(TypedDict):
    budget: int
    spent: int | None
    remaining_budget: int | None


def _valid_model_name(name: object) -> TypeGuard[str]:
    return isinstance(name, str) and bool(name) and name == name.strip() and name.isprintable()


def _valid_effort(effort: object) -> TypeGuard[str]:
    return isinstance(effort, str) and effort in EFFORT_ORDER


@dataclass(frozen=True)
class ManualChoice:
    model: str
    effort: str

    def __post_init__(self) -> None:
        if not _valid_model_name(self.model):
            raise ValueError("the requested model must have a printable, non-empty name")
        if not _valid_effort(self.effort):
            raise ValueError("invalid requested effort")


@dataclass(frozen=True)
class ModelPair:
    model: str
    effort: str
    cost: int
    available: bool

    def eligibility_issue(self, minimum: str) -> str | None:
        if not self.available:
            return "The requested pair is unavailable in this policy."
        if EFFORT_ORDER[self.effort] < EFFORT_ORDER[minimum]:
            return "The requested pair is below the minimum effort."
        return None

    def order_key(self) -> tuple[int, int, str]:
        return self.cost, EFFORT_ORDER[self.effort], self.model


@dataclass(frozen=True)
class BudgetAssessment:
    remaining: int | None
    details: dict[str, object]
    reason: str = ""
    declared_limits: tuple[int, int, int] | None = None

    def covers(self, cost: int) -> bool:
        return not self.reason and self.remaining is not None and cost <= self.remaining

    def shortfall_scopes(self, cost: int) -> list[str]:
        budgets = self.details["budgets"]
        assert isinstance(budgets, dict)  # Separate-scope advice requires all three balances.
        return [name for name, scope in budgets.items()
                if scope["remaining_budget"] is not None and cost > scope["remaining_budget"]]

    def overspent_scopes(self) -> list[str]:
        budgets = self.details["budgets"]
        assert isinstance(budgets, dict)
        # The calculated remaining balance is clamped at zero. Overspend is
        # an independent fact about the raw reported amount, even for zero cost.
        return [name for name, scope in budgets.items()
                if scope["spent"] is not None and scope["spent"] > scope["budget"]]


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
        " ".join(reasons), (task_balance["budget"], budgets["project"]["budget"], budgets["period"]["budget"]),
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
    if not _valid_model_name(model):
        raise ValueError(f"model pair {index} must have a printable, non-empty model name")
    if not _valid_effort(effort):
        raise ValueError(f"model pair {index} has an invalid effort")
    if type(cost) is not int or cost < 0:
        raise ValueError(f"model pair {index} must have a non-negative integer cost")
    if type(available) is not bool:
        raise ValueError(f"model pair {index} must specify availability as a boolean")
    return ModelPair(model, effort, cost, available)


def _validate_policy(policy: object) -> tuple[dict[str, object], int, list[ModelPair]]:
    if not isinstance(policy, dict):
        raise ValueError("policy must be an object")  # noqa: TRY004 - invalid policy uses the public ValueError contract.
    if VERSION_FIELD in policy:
        raise ValueError("Versioned model policy requires explicit declared-policy selection.")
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
    eligible = (pair for pair in pairs if pair.eligibility_issue(minimum_effort) is None)
    return min(eligible, key=ModelPair.order_key, default=None)


def _pair_estimate(pair: ModelPair | None) -> dict[str, object] | None:
    if pair is None:
        return None
    return {"model": pair.model, "effort": pair.effort, "estimated_cost": pair.cost}


def _paired_recommendation(task: str, minimum: str, requested: str, assessment: BudgetAssessment,
                           pairs: list[ModelPair]) -> dict[str, object]:
    review_minimum = max(minimum, requested, key=EFFORT_ORDER.__getitem__)
    worker = _select_model(pairs, minimum)
    reviewer = _select_model(pairs, review_minimum)
    combined = worker.cost + reviewer.cost if worker is not None and reviewer is not None else None
    fits = combined is not None and assessment.covers(combined)
    reasons = [assessment.reason] if assessment.reason else []
    if worker is None:
        reasons.append("No declared available worker pair meets the minimum effort.")
    if reviewer is None:
        reasons.append("No declared available review pair meets the minimum effort.")
    if combined is not None:
        exceeded = assessment.shortfall_scopes(combined)
        if exceeded:
            reasons.append(f"The combined configured estimate exceeds the remaining budget for: {', '.join(exceeded)}.")
    reason = " ".join(reasons) if reasons else (
        "Lowest configured cost for each role; the combined estimate fits all three reported balances."
        if fits else _UNKNOWN_BALANCE)
    return {"mode": "work_and_review", "task": task, "worker_minimum_effort": minimum,
            "requested_review_minimum_effort": requested, "review_minimum_effort": review_minimum,
            "status": "suggested" if fits else "manual", "worker": _pair_estimate(worker) if fits else None,
            "reviewer": _pair_estimate(reviewer) if fits else None, "minimum_combined_estimated_cost": combined,
            "cost_basis": "configured_policy_estimates", "reason": reason, **assessment.details,
            "execution_authorization": "not_evaluated", "independent_review": "not_evaluated",
            "provider_availability": "not_evaluated"}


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
    if not assessment.covers(pair.cost):
        return {**result, "reason": "No available pair meets the minimum effort within budget."}
    return {
        **result, "status": "suggested", "model": pair.model, "effort": pair.effort, "cost": pair.cost,
        "reason": "Lowest configured cost among available pairs meeting the minimum effort and budget.",
    }


def _manual_outcome(
    pair: ModelPair | None, minimum: str, budget: BudgetAssessment,
) -> tuple[Literal["within_policy", "outside_policy", "insufficient_data"], str]:
    if budget.remaining is None:
        return "insufficient_data", budget.reason or _UNKNOWN_BALANCE
    if budget.reason:
        return "outside_policy", budget.reason
    if pair is None:
        return "outside_policy", "The requested model and effort are not listed together in this policy."
    issue = pair.eligibility_issue(minimum)
    if issue is not None:
        return "outside_policy", issue
    if not budget.covers(pair.cost):
        return "outside_policy", "The requested pair's estimated cost exceeds the remaining budget."
    return "within_policy", "The requested pair meets the declared effort, availability and budget constraints."


def _check_choice(task: str, minimum: str, pair: ModelPair | None, assessment: BudgetAssessment,
                  choice: ManualChoice) -> dict[str, object]:
    status, reason = _manual_outcome(pair, minimum, assessment)
    return {
        "mode": "manual_pair_check", "task": task, "minimum_effort": minimum,
        "model": choice.model, "effort": choice.effort, "cost": pair.cost if pair else None,
        "status": status, "reason": reason, **assessment.details, "execution_authorization": "not_evaluated",
    }


@dataclass(frozen=True)
class PolicyEvaluation:
    report: dict[str, object]
    manual_estimate: int | None
    declared_limits: tuple[int, int, int] | None


def _evaluate_declared(task: str, policy: object, minimum: str | None, spent: object, all_budgets: bool,
                       choice: ManualChoice | DeclaredChoice | None, review: str | None,
                       selection: DeclaredPolicySelection) -> PolicyEvaluation:
    if (not isinstance(selection, DeclaredPolicySelection) or all_budgets is not True
            or (choice is not None and not isinstance(choice, DeclaredChoice))
            or (review is not None and (not _valid_effort(review) or choice is not None))):
        raise ValueError("Invalid explicit declared policy advisory selection.")
    if task not in TASK_MINIMUM or (minimum is not None and not _valid_effort(minimum)):
        raise ValueError("Invalid task or minimum declared threshold.")
    floor = TASK_MINIMUM[task]
    required = max(floor, minimum or floor, key=EFFORT_ORDER.__getitem__)
    document, budget, pairs = read_declared_policy(policy)
    assessment = _assess_budget(document, budget, spent, all_budgets)
    report, estimate = declared_report(pairs, task, required, assessment, selection, choice, review)
    return PolicyEvaluation(report, estimate, assessment.declared_limits)


def evaluate_policy(task: str, policy: object, minimum_effort: str | None = None, *,
                    spent: object = _SPENT_UNSET, all_budgets: bool = False,
                    check_pair: ManualChoice | DeclaredChoice | None = None, review_minimum_effort: str | None = None,
                    declared_selection: DeclaredPolicySelection | None = None) -> PolicyEvaluation:
    """Evaluate validated policy and reported spending without calling a provider."""
    if declared_selection is not None:
        return _evaluate_declared(task, policy, minimum_effort, spent, all_budgets, check_pair,
                                  review_minimum_effort, declared_selection)
    task_minimum = TASK_MINIMUM[task]
    required_effort = max(task_minimum, minimum_effort or task_minimum, key=EFFORT_ORDER.__getitem__)
    policy_data, budget, pairs = _validate_policy(policy)
    assessment = _assess_budget(policy_data, budget, spent, all_budgets)
    if review_minimum_effort is not None:
        if not _valid_effort(review_minimum_effort) or all_budgets is not True or check_pair is not None:
            raise ValueError("paired work and review advice requires one valid review effort and all three budgets")
        report = _paired_recommendation(task, required_effort, review_minimum_effort, assessment, pairs)
        return PolicyEvaluation(report, None, assessment.declared_limits)
    if check_pair is not None:
        if not isinstance(check_pair, ManualChoice) or all_budgets is not True:
            raise ValueError("expected a manual model choice and all three budgets")
        pair = next((p for p in pairs if (p.model, p.effort) == (check_pair.model, check_pair.effort)), None)
        report = _check_choice(task, required_effort, pair, assessment, check_pair)
        return PolicyEvaluation(report, pair.cost if pair else None, assessment.declared_limits)
    selected = None if assessment.reason else _select_model(pairs, required_effort)
    report = _format_recommendation(task, required_effort, budget, assessment, selected)
    return PolicyEvaluation(report, None, assessment.declared_limits)


def recommend(task: str, policy: object, minimum_effort: str | None = None, *,
              spent: object = _SPENT_UNSET, all_budgets: bool = False,
              check_pair: ManualChoice | DeclaredChoice | None = None, review_minimum_effort: str | None = None,
              declared_selection: DeclaredPolicySelection | None = None) -> dict[str, object]:
    return evaluate_policy(task, policy, minimum_effort, spent=spent, all_budgets=all_budgets,
                           check_pair=check_pair, review_minimum_effort=review_minimum_effort,
                           declared_selection=declared_selection).report
