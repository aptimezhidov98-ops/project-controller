"""Available project history, separate saved records and untimed plan declarations."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Literal

from .project_plan_view import (
    PlanObservation,
    confirm_bound_file,
    load_plan,
    read_observed_plan,
)
from .task_plan import PlanIssue, decode_snapshot, inspect_plan, is_input_revision
from .workspace_store import Page, Project, ProjectMessage, WorkspaceStore


@dataclass(frozen=True)
class HistoryTask:
    task_id: str
    goal: str
    stage_in_plan: str
    result_status_in_plan: str
    assignment_in_plan: str | None
    result_declared: bool
    artifact_sha256_in_plan: str | None
    review_decision_in_plan: str | None
    issues_in_plan: tuple[PlanIssue, ...]
    event_at: None = None
    actual_execution: Literal["not_observed"] = "not_observed"
    actual_acceptance: Literal["not_verified_here"] = "not_verified_here"


@dataclass(frozen=True)
class HistoryPlan:
    status: Literal["not_selected", "not_observed", "unverified", "observed"]
    reason: str | None = None
    relative_path: str | None = None
    logical_project: str | None = None
    digest: str | None = None
    observed_at: str | None = None
    tasks: tuple[HistoryTask, ...] = ()


@dataclass(frozen=True)
class ProjectHistory:
    project_id: str
    status: Literal["observed", "partial", "cancelled"]
    project_root_status: Literal["available", "missing_or_replaced", "not_observed"]
    saved: Page[ProjectMessage] | None
    plan: HistoryPlan
    archive_complete: Literal[False] = False
    execution: Literal["not_performed"] = "not_performed"
    authorization: Literal["not_evaluated"] = "not_evaluated"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cancelled(cancel: Event | None) -> bool:
    return cancel is not None and cancel.is_set()


def _stopped(project: Project) -> ProjectHistory:
    return ProjectHistory(project.id, "cancelled", "not_observed", None, HistoryPlan("not_observed", "cancelled"))


def _plan_tasks(value) -> tuple[HistoryTask, ...]:
    inspected = inspect_plan(value)
    tasks = {item["id"]: item for item in value["tasks"]}
    return tuple(
        HistoryTask(
            row["id"],
            tasks[row["id"]]["goal"],
            row["stage"],
            row["result_status"],
            tasks[row["id"]].get("assignment_id"),
            "result" in tasks[row["id"]],
            tasks[row["id"]].get("result", {}).get("artifact_sha256"),
            tasks[row["id"]].get("review", {}).get("decision"),
            tuple(row["issues"]),
        )
        for row in inspected["tasks"]
    )


def _observe_plan(
    project: Project, selected: PlanObservation | str, expected_sha256: str | None, cancel: Event | None
) -> HistoryPlan:
    if expected_sha256 is not None and not is_input_revision(expected_sha256):
        return HistoryPlan("unverified", "plan_pin_unconfirmed")
    try:
        # Only the caller's explicit choice. Never discover plans or follow raw references.
        observation = load_plan(project, selected) if isinstance(selected, str) else selected
        if type(observation) is not PlanObservation:
            return HistoryPlan("unverified", "plan_unconfirmed")
        if expected_sha256 is not None and expected_sha256 != observation.digest:
            return HistoryPlan("unverified", "plan_pin_unconfirmed")
        if _cancelled(cancel):
            return HistoryPlan("not_observed", "cancelled")
        value = decode_snapshot(read_observed_plan(project, observation))
        tasks = _plan_tasks(value)
        confirm_bound_file(project, str(Path(project.path) / observation.relative_path), observation.stamp)
    except (ValueError, OSError):
        return HistoryPlan("unverified", "plan_unconfirmed")
    # This is the time of this verified read, never a result/review event time.
    return HistoryPlan(
        "observed",
        relative_path=observation.relative_path,
        logical_project=value["project"],
        digest=observation.digest,
        observed_at=_now(),
        tasks=tasks,
    )


def observe_project_history(
    store: WorkspaceStore,
    project: Project,
    *,
    before: int | None = None,
    limit: int = 20,
    plan: PlanObservation | str | None = None,
    expected_sha256: str | None = None,
    cancel: Event | None = None,
) -> ProjectHistory:
    """Shared, bounded read-only observation. No requirement or result is authorised."""
    if _cancelled(cancel):
        return _stopped(project)
    reader = store.read_only_view()
    saved = reader.project_messages(project.id, before=before, limit=limit, expected_project=project)
    if _cancelled(cancel):
        return _stopped(project)
    available = store.project_available(project)
    result = HistoryPlan("not_selected")
    if plan is not None:
        if _cancelled(cancel):
            return _stopped(project)
        if available:
            result = _observe_plan(project, plan, expected_sha256, cancel)
            available = store.project_available(project)
        if not available:
            result = HistoryPlan("unverified", "project_unavailable")
    if _cancelled(cancel):
        return _stopped(project)
    # Optional plan parsing must not smuggle a stale registry observation into
    # the current view if the bound registry disappeared or was replaced.
    reader.read_only_view()
    if _cancelled(cancel):
        return _stopped(project)
    return ProjectHistory(
        project.id,
        "partial" if result.status == "unverified" else "observed",
        "available" if available else "missing_or_replaced",
        saved,
        result,
    )


def project_history_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="project-controller project-history",
        allow_abbrev=False,
        description="Available saved project history and one optional explicitly selected plan.",
    )
    parser.add_argument("--workspace", required=True, help="Existing private workspace directory")
    parser.add_argument("--project-id", required=True, help="Exact registered project ID")
    parser.add_argument("--before", type=int, help="Previous page's next_before sequence; exclusive")
    parser.add_argument("--limit", type=int, default=20, help="Saved records per page (1–50)")
    parser.add_argument("--plan", help="Explicit local plan file within the selected project")
    parser.add_argument("--plan-sha256", help="Optional independent exact pin for the selected plan")
    args = parser.parse_args(argv)
    if args.plan_sha256 is not None and args.plan is None:
        parser.error("--plan-sha256 requires --plan")
    try:
        workspace = WorkspaceStore(Path(args.workspace), create=False)
        project = workspace.get_project(args.project_id)
        report = observe_project_history(
            workspace, project, before=args.before, limit=args.limit, plan=args.plan, expected_sha256=args.plan_sha256
        )
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError):
        print(
            "project-controller: Project history unavailable or registry unconfirmed; no history inferred.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(asdict(report), ensure_ascii=True))
    return 3 if report.status == "partial" else 0
