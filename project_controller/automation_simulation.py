"""Pure bounded visual order simulation; no executor, clock or persistent state."""

from dataclasses import dataclass, field
from threading import Event
from typing import Literal

from .automation_draft import AutomationDraft, CheckedNode, validate_draft

State = Literal["hypothetical_only", "blocked", "skipped_condition"]


@dataclass(frozen=True)
class SimulatedStep:
    task_id: str
    repeat: int


@dataclass(frozen=True)
class SimulationRow:
    task_id: str
    state: State
    blockers: tuple[str, ...]
    blocked_by: tuple[str, ...]
    expected_inputs: tuple[str, ...]
    condition_name: str | None
    condition_value: bool | None
    repeats: int
    interval_seconds: int | None
    actual_inputs: Literal["not_observed"] = field(default="not_observed", init=False)
    actual_output: None = field(default=None, init=False)
    price_estimate: None = field(default=None, init=False)


@dataclass(frozen=True)
class SimulationReport:
    status: Literal["simulation_only", "cancelled"]
    rows: tuple[SimulationRow, ...] = ()
    steps: tuple[SimulatedStep, ...] = ()
    authorization: Literal["not_evaluated"] = field(default="not_evaluated", init=False)
    execution_enabled: Literal[False] = field(default=False, init=False)


def _row(checked: CheckedNode, prior: dict[str, State]) -> SimulationRow:
    node, description = checked.node, checked.description
    task = node.operation.task
    blockers = set(description.blockers if description is not None else ("unsupported_operation_version",))
    if checked.expected_inputs:
        blockers.add("expected_output_not_observed")
    blocked_by = tuple(key for key in task.depends_on if prior[key] != "hypothetical_only")
    if blocked_by:
        blockers.add("dependency_not_simulated")
    condition = node.condition
    if condition is not None and condition.value is None:
        blockers.add("condition_unknown")
    state: State = "hypothetical_only"
    if condition is not None and condition.value is False:
        blockers.add("condition_false")
        state = "skipped_condition"
    elif blockers:
        state = "blocked"
    return SimulationRow(
        task.id,
        state,
        tuple(sorted(blockers)),
        blocked_by,
        checked.expected_inputs,
        condition.name if condition is not None else None,
        condition.value if condition is not None else None,
        node.repeats,
        node.interval_seconds,
    )


def simulate_draft(
    draft: AutomationDraft, *, selected_project: str, allowed_paths: tuple[str, ...], cancel: Event | None = None
) -> SimulationReport:
    """Return hypothetical separate order, never completed tasks or results.

    At most MAX_NODES * MAX_REPEAT steps. Cancellation discards the preview;
    restarting recomputes from declarations, not a fictional execution log.
    """
    if cancel is not None and cancel.is_set():
        return SimulationReport("cancelled")
    checked = validate_draft(draft, selected_project=selected_project, allowed_paths=allowed_paths)
    rows, steps = [], []
    prior: dict[str, State] = {}
    for node in checked.order:
        if cancel is not None and cancel.is_set():
            return SimulationReport("cancelled")
        row = _row(node, prior)
        prior[row.task_id] = row.state
        rows.append(row)
        if row.state == "hypothetical_only":
            for number in range(1, row.repeats + 1):
                if cancel is not None and cancel.is_set():
                    return SimulationReport("cancelled")
                steps.append(SimulatedStep(row.task_id, number))
    if cancel is not None and cancel.is_set():
        return SimulationReport("cancelled")
    return SimulationReport("simulation_only", tuple(rows), tuple(steps))
