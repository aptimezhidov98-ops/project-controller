"""Choose an available model and reasoning level from a local policy."""

EFFORT_ORDER = {"low": 0, "medium": 1, "high": 2}
TASK_MINIMUM = {"routine": "low", "development": "medium", "high-risk": "high"}


def recommend(task, policy, minimum_effort=None):
    task_minimum = TASK_MINIMUM[task]
    required_effort = max(task_minimum, minimum_effort or task_minimum, key=EFFORT_ORDER.__getitem__)

    if not isinstance(policy, dict):
        raise ValueError("policy must be an object")
    budget = policy.get("budget")
    if type(budget) is not int or budget < 0:
        raise ValueError("budget must be a non-negative integer")
    models = policy.get("models")
    if not isinstance(models, list):
        raise ValueError("models must be a list of model and effort pairs")

    eligible = []
    seen = set()
    for index, pair in enumerate(models, start=1):
        if not isinstance(pair, dict):
            raise ValueError(f"model pair {index} must be an object")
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
        if (model, effort) in seen:
            raise ValueError(f"duplicate model and effort pair at entry {index}")
        seen.add((model, effort))
        if available and EFFORT_ORDER[effort] >= EFFORT_ORDER[required_effort]:
            eligible.append((cost, EFFORT_ORDER[effort], model, effort))

    result = {
        "task": task,
        "minimum_effort": required_effort,
        "budget": budget,
        "status": "manual",
        "model": None,
        "effort": None,
        "cost": None,
    }
    if not eligible:
        return {**result, "reason": "No available pair meets the minimum effort."}

    cost, _, model, effort = min(eligible)
    if cost > budget:
        return {**result, "reason": "No available pair meets the minimum effort within budget."}
    return {
        **result,
        "status": "suggested",
        "model": model,
        "effort": effort,
        "cost": cost,
        "reason": "Lowest configured cost among available pairs meeting the minimum effort and budget.",
    }
