"""Opt-in, read-only model-pair declarations; no availability probes or routing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    from .recommendation import BudgetAssessment

EFFORT_ORDER = {"low": 0, "medium": 1, "high": 2}
TASK_MINIMUM = {"routine": "low", "development": "medium", "high-risk": "high"}
DATA_CLASSES = ("public", "private", "unknown")
VERSION_FIELD = "model_policy_version"
_ROLES = ("worker", "reviewer")
_LOCATIONS = ("local", "cloud", "unknown")
_DOCUMENT_KEYS = frozenset((VERSION_FIELD, "budget", "project_budget", "period_budget", "pairs"))
_PAIR_KEYS = frozenset(("model", "effort", "cost", "available", "declared_level", "capabilities",
                        "roles", "location", "data_classes"))
_REASONS = {
    "not_listed": "The exact requested model and effort are not listed together.",
    "unavailable": "The requested pair is declared unavailable.",
    "availability_unknown": "The pair's declared availability is unknown.",
    "below_declared_level": "The pair's declared level is below the required threshold.",
    "capability_not_declared": "The task category is not declared for this pair.",
    "role_not_declared": "The requested role is not declared for this pair.",
    "location_unknown": "The pair's declared location is unknown.",
    "location_disallowed": "The pair's declared location is outside the selected advisory scope.",
    "data_not_declared": "The selected data class is not declared for this pair.",
    "data_unknown": "Unknown data is not explicitly declared for this pair.",
    "unknown_estimate": "The pair's configured estimate is unknown.",
    "outside_budget": "The configured estimate exceeds at least one reported balance.",
    "compatible": "The exact pair meets the declared compatibility and reported budget constraints.",
    "no_worker": "No compatible declared worker pair has a known estimate.",
    "no_reviewer": "No compatible declared reviewer pair has a known estimate.",
    "suggested": "Lowest known configured estimate among compatible declared pairs.",
}
_UNKNOWN_REASONS = frozenset(("availability_unknown", "location_unknown", "data_unknown", "unknown_estimate"))


def valid_label(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


@dataclass(frozen=True)
class DeclaredChoice:
    model: str
    effort: str

    def __post_init__(self) -> None:
        if not valid_label(self.model) or not valid_label(self.effort):
            raise ValueError("Choose exact, printable, non-empty model and effort labels.")


@dataclass(frozen=True)
class DeclaredPolicySelection:
    data_class: str = "unknown"
    allow_cloud: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.data_class, str) or self.data_class not in DATA_CLASSES or type(self.allow_cloud) is not bool:
            raise ValueError("Invalid declared policy data class or advisory location selection.")

    @property
    def allowed_locations(self) -> tuple[str, ...]:
        # Only explicitly public data may be considered for cloud advice,
        # and only after the caller selects it. No data will actually leave.
        return ("local", "cloud") if self.allow_cloud and self.data_class == "public" else ("local",)


@dataclass(frozen=True)
class DeclaredPair:
    choice: DeclaredChoice
    cost: int | None
    available: bool | None
    level: str
    capabilities: tuple[str, ...]
    roles: tuple[str, ...]
    location: str
    data_classes: tuple[str, ...]

    def known_issue(self, task: str, minimum: str, role: str, selection: DeclaredPolicySelection) -> str | None:
        if self.available is False:
            return "unavailable"
        if role not in self.roles:
            return "role_not_declared"
        if task not in self.capabilities:
            return "capability_not_declared"
        if EFFORT_ORDER[self.level] < EFFORT_ORDER[minimum]:
            return "below_declared_level"
        if self.location != "unknown" and self.location not in selection.allowed_locations:
            return "location_disallowed"
        if selection.data_class != "unknown" and selection.data_class not in self.data_classes:
            return "data_not_declared"
        return None

    def eligibility_issue(self, task: str, minimum: str, role: str, selection: DeclaredPolicySelection) -> str | None:
        if issue := self.known_issue(task, minimum, role, selection):
            return issue
        if self.available is None:
            return "availability_unknown"
        if self.location == "unknown":
            return "location_unknown"
        if selection.data_class not in self.data_classes:
            return "data_unknown"
        if self.cost is None:
            return "unknown_estimate"
        return None

    def order_key(self) -> tuple[int, int, str, str]:
        assert self.cost is not None
        return self.cost, EFFORT_ORDER[self.level], self.choice.model, self.choice.effort

    def declaration(self) -> dict[str, object]:
        return {"declared_level": self.level, "location": self.location, "declared_available": self.available,
                "capabilities": list(self.capabilities), "roles": list(self.roles), "data_classes": list(self.data_classes)}

    def estimate(self) -> dict[str, object]:
        return {"model": self.choice.model, "effort": self.choice.effort, "estimated_cost": self.cost,
                **self.declaration()}


def _enum_members(value: object, allowed: tuple[str, ...]) -> tuple[str, ...]:
    if (not isinstance(value, list) or not all(isinstance(item, str) and item in allowed for item in value)
            or len(set(value)) != len(value)):
        raise ValueError("Invalid or duplicated declared pair constraints.")
    return tuple(value)


def _read_pair(value: object) -> DeclaredPair:
    if not isinstance(value, dict) or value.keys() != _PAIR_KEYS:
        raise ValueError("A declared pair must have exactly the version 2 fields.")
    choice = DeclaredChoice(value["model"], value["effort"])
    cost, available = value["cost"], value["available"]
    if cost is not None and (type(cost) is not int or cost < 0):
        raise ValueError("A configured estimate must be a non-negative integer or null.")
    if available is not None and type(available) is not bool:
        raise ValueError("Declared availability must be a boolean or null.")
    level, location = value["declared_level"], value["location"]
    if not isinstance(level, str) or level not in EFFORT_ORDER or not isinstance(location, str) or location not in _LOCATIONS:
        raise ValueError("Invalid declared level or location.")
    return DeclaredPair(choice, cost, available, level, _enum_members(value["capabilities"], tuple(TASK_MINIMUM)),
                        _enum_members(value["roles"], _ROLES), location,
                        _enum_members(value["data_classes"], DATA_CLASSES))


def read_declared_policy(policy: object) -> tuple[dict[str, object], int, list[DeclaredPair]]:
    # The canonical v2 document has no legacy `models` list, so an older
    # reader cannot silently ignore the additional constraints.
    if (not isinstance(policy, dict) or policy.keys() != _DOCUMENT_KEYS
            or type(policy[VERSION_FIELD]) is not int or policy[VERSION_FIELD] != 2):
        raise ValueError("Expected the exact version 2 declared model policy.")
    budget, rows = policy["budget"], policy["pairs"]
    if type(budget) is not int or budget < 0 or not isinstance(rows, list):
        raise ValueError("Invalid declared policy budget or pair list.")
    pairs, seen = [], set()
    for value in rows:
        pair = _read_pair(value)
        if pair.choice in seen:
            raise ValueError("Duplicate exact model and effort in the declared policy.")
        seen.add(pair.choice)
        pairs.append(pair)
    return policy, budget, pairs


def _select(pairs: list[DeclaredPair], task: str, minimum: str, role: str,
            selection: DeclaredPolicySelection) -> DeclaredPair | None:
    eligible = (pair for pair in pairs if pair.eligibility_issue(task, minimum, role, selection) is None)
    return min(eligible, key=DeclaredPair.order_key, default=None)


def _budget_issue(assessment: BudgetAssessment, cost: int | None) -> tuple[str, str] | None:
    overspent = assessment.overspent_scopes()
    shortfalls = assessment.shortfall_scopes(cost) if cost is not None else []
    shortfall_reason = f"The configured estimate exceeds reported balance for: {', '.join(shortfalls)}." if shortfalls else ""
    reason = (assessment.reason + " " + shortfall_reason).strip()
    if overspent:
        return "budget_overspent", reason
    if shortfalls:
        return "outside_budget", reason
    if assessment.reason:
        return "budget_unknown", assessment.reason
    if cost is not None and not assessment.covers(cost):
        return "outside_budget", _REASONS["outside_budget"]
    return None


def _confirmed_budget_issue(issue: tuple[str, str] | None) -> bool:
    return issue is not None and issue[0] in ("budget_overspent", "outside_budget")


def _manual_report(choice: DeclaredChoice, pair: DeclaredPair | None, task: str, minimum: str,
                   selection: DeclaredPolicySelection, assessment: BudgetAssessment) -> dict[str, object]:
    compatibility = "not_listed" if pair is None else pair.eligibility_issue(task, minimum, "worker", selection)
    cost = pair.cost if pair else None
    issue = _budget_issue(assessment, cost)
    compatibility_reason = _REASONS[compatibility] if compatibility is not None else None
    if issue is not None and _confirmed_budget_issue(issue):
        code, reason = issue
        status = "outside_policy"
    elif compatibility is not None:
        code, reason = compatibility, _REASONS[compatibility]
        status = "insufficient_data" if code in _UNKNOWN_REASONS else "outside_policy"
    elif issue is not None:
        code, reason = issue
        status = "insufficient_data"
    else:
        code, reason, status = "compatible", _REASONS["compatible"], "within_policy"
    return {"mode": "manual_pair_check", "minimum_effort": minimum, "model": choice.model, "effort": choice.effort,
            "cost": cost, "declared_pair": pair.declaration() if pair else None,
            "status": status, "reason_code": code, "reason": reason,
            "compatibility_reason_code": compatibility, "compatibility_reason": compatibility_reason,
            "reported_shortfall_scopes": assessment.shortfall_scopes(cost) if cost is not None else []}


def _single_report(pair: DeclaredPair | None, minimum: str, assessment: BudgetAssessment) -> dict[str, object]:
    cost = pair.cost if pair else None
    issue = _budget_issue(assessment, cost)
    if issue is not None and _confirmed_budget_issue(issue):
        code, reason = issue
    elif pair is None:
        code, reason = "no_worker", _REASONS["no_worker"]
    else:
        code, reason = issue or ("suggested", _REASONS["suggested"])
    selected = pair if code == "suggested" else None
    return {"minimum_effort": minimum, "status": "suggested" if selected else "manual",
            "model": selected.choice.model if selected else None, "effort": selected.choice.effort if selected else None,
            "cost": selected.cost if selected else None, "declared_pair": selected.declaration() if selected else None,
            "reason_code": code, "reason": reason, "minimum_known_estimated_cost": cost,
            "reported_shortfall_scopes": assessment.shortfall_scopes(cost) if cost is not None else []}


def _paired_report(worker: DeclaredPair | None, reviewer: DeclaredPair | None, minimum: str,
                   requested: str, assessment: BudgetAssessment) -> dict[str, object]:
    review_minimum = max(minimum, requested, key=EFFORT_ORDER.__getitem__)
    combined = None
    if worker is not None and reviewer is not None:
        assert worker.cost is not None and reviewer.cost is not None
        combined = worker.cost + reviewer.cost
        # Preserve a deterministic failure if the interpreter cannot render
        # the sum of two extraordinarily large caller-supplied integers.
        str(combined)
    issue = _budget_issue(assessment, combined)
    if issue is not None and _confirmed_budget_issue(issue):
        code, reason = issue
    elif combined is None:
        code = "no_worker" if worker is None else "no_reviewer"
        reason = _REASONS[code]
    else:
        code, reason = issue or ("suggested", "Lowest known combined estimate for compatible declared roles.")
    fits = code == "suggested"
    return {"mode": "work_and_review", "worker_minimum_effort": minimum, "requested_review_minimum_effort": requested,
            "review_minimum_effort": review_minimum, "status": "suggested" if fits else "manual",
            "worker": worker.estimate() if fits and worker else None, "reviewer": reviewer.estimate() if fits and reviewer else None,
            "minimum_combined_estimated_cost": combined, "reason_code": code, "reason": reason,
            "reported_shortfall_scopes": assessment.shortfall_scopes(combined) if combined is not None else []}


def declared_report(pairs: list[DeclaredPair], task: str, minimum: str, assessment: BudgetAssessment,
                    selection: DeclaredPolicySelection, choice: DeclaredChoice | None,
                    review_minimum: str | None) -> tuple[dict[str, object], int | None]:
    report: dict[str, object] = {VERSION_FIELD: 2, "task": task, "data_class": selection.data_class,
                                "cloud_requested": selection.allow_cloud, "allowed_locations": list(selection.allowed_locations),
                                "cost_basis": "declared_policy_estimates", "actual_cost": "not_evaluated",
                                "execution_authorization": "not_evaluated", "provider_availability": "not_evaluated",
                                "independent_review": "not_evaluated", "capability_quality": "not_evaluated",
                                "budget_reason": assessment.reason, "reported_overspent_scopes": assessment.overspent_scopes(),
                                **assessment.details}
    if choice is not None:
        pair = next((pair for pair in pairs if pair.choice == choice), None)
        return {**report, **_manual_report(choice, pair, task, minimum, selection, assessment)}, pair.cost if pair else None
    worker = _select(pairs, task, minimum, "worker", selection)
    if review_minimum is not None:
        reviewer = _select(pairs, task, max(minimum, review_minimum, key=EFFORT_ORDER.__getitem__), "reviewer", selection)
        return {**report, **_paired_report(worker, reviewer, minimum, review_minimum, assessment)}, None
    return {**report, **_single_report(worker, minimum, assessment)}, None
