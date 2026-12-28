"""One pinned local recovery observation, never resume or execute a task."""

import argparse
import json
import sys
from dataclasses import dataclass
from typing import Any, NoReturn

from .activity import inspect_activity, parse_activity_time
from .dispatch import inspect_dispatch
from .journal import read_journal_observation
from .local_file import LocalFileError
from .resume import index_resume_snapshot, inspect_resume
from .task_plan import inspect_plan, is_input_revision, is_task_id, read_snapshot


@dataclass(frozen=True)
class SourcePin:
    path: str
    sha256: str


@dataclass(frozen=True)
class RecoveryRequest:
    plan: SourcePin
    project: str
    task: str
    input_revision: str
    execution_attempt: str
    resume: tuple[SourcePin, SourcePin] | None = None
    activity: SourcePin | None = None
    as_of: int | None = None
    dispatch: SourcePin | None = None
    journal: SourcePin | None = None


def _read_failure(error: Exception) -> tuple[str, str]:
    local = error if isinstance(error, LocalFileError) else error.__cause__
    if isinstance(local, LocalFileError):
        if local.reason == "digest_mismatch":
            return "pin_mismatch", "digest_mismatch"
        if local.reason == "changed":
            return "unconfirmed", "source_changed"
        return "unreadable", "source_unavailable"
    if isinstance(error, OSError):
        return "unreadable", "source_unavailable"
    return "invalid", "invalid_snapshot"


def _read(source: SourcePin | None, *, journal: bool = False) -> tuple[dict, Any]:
    report = {"status": "not_supplied", "reason": None,
              "expected_sha256": source.sha256 if source is not None else None, "sha256": None}
    if source is None:
        return report, None
    try:
        reader = read_journal_observation if journal else read_snapshot
        value = reader(source.path, expected_sha256=source.sha256)
    except (OSError, ValueError) as error:
        report["status"], report["reason"] = _read_failure(error)
        return report, None
    report.update(status="read", sha256=source.sha256)
    return report, value


def _plan(request: RecoveryRequest) -> dict:
    report, document = _read(request.plan)
    report.update(assignment_id=None, computed_input_revision=None, definition_revision=None, stage=None, result_status=None)
    if report["status"] != "read":
        return report
    try:
        plan = inspect_plan(document)
    except ValueError:
        return {**report, "status": "invalid", "reason": "invalid_plan"}
    if document["project"] != request.project:
        return {**report, "status": "stale", "reason": "project_mismatch"}
    task = next((item for item in document["tasks"] if item["id"] == request.task), None)
    row = next((item for item in plan["tasks"] if item["id"] == request.task), None)
    if task is None or row is None:
        return {**report, "status": "unconfirmed", "reason": "task_not_in_plan"}
    report.update(assignment_id=task.get("assignment_id"), computed_input_revision=row["input_revision"],
                  definition_revision=row["definition_revision"], stage=row["stage"], result_status=row["result_status"])
    if row["input_revision"] is None:
        return {**report, "status": "unconfirmed", "reason": "input_revision_unavailable"}
    if row["input_revision"] != request.input_revision:
        return {**report, "status": "stale", "reason": "input_revision_mismatch"}
    if "assignment_id" not in task:
        return {**report, "status": "unconfirmed", "reason": "assignment_missing"}
    return {**report, "status": "observed"}


def _alignment(request: RecoveryRequest, plan_current: bool, revision: str, *, project: str | None = None,
               task: str | None = None, attempt: str | None = None) -> tuple[str, str | None]:
    if project is not None and project != request.project:
        return "stale", "project_mismatch"
    if task is not None and task != request.task:
        return "stale", "task_mismatch"
    if revision != request.input_revision:
        return "stale", "input_revision_mismatch"
    if attempt is not None and attempt != request.execution_attempt:
        return "stale", "attempt_mismatch"
    if not plan_current:
        return "unconfirmed", "plan_unconfirmed"
    return "observed", None


def _activity(request: RecoveryRequest, plan_current: bool) -> dict:
    report, document = _read(request.activity)
    report.update(association="input_revision_only", as_of=request.as_of, reported_status=None,
                  reported_reason=None, reported_input_revision=None)
    if report["status"] != "read":
        return report
    try:
        observed = inspect_activity(document, request.as_of)
    except ValueError:
        return {**report, "status": "invalid", "reason": "invalid_activity"}
    task = next((item for item in document["tasks"] if item["id"] == request.task), None)
    row = next((item for item in observed["tasks"] if item["id"] == request.task), None)
    if task is None or row is None:
        return {**report, "status": "unconfirmed", "reason": "task_not_in_activity"}
    revision = task["revision"]
    report.update(reported_status=row["status"], reported_reason=row["reason"],
                  reported_input_revision=revision if is_input_revision(revision) else None)
    report["status"], report["reason"] = _alignment(request, plan_current, revision, project=document["project"])
    if report["status"] == "observed" and row["status"] == "unknown":
        report.update(status="unconfirmed", reason="reported_status_unknown")
    return report


def _dispatch(request: RecoveryRequest, plan_current: bool, *, journal: bool = False) -> dict:
    report, document = _read(request.journal if journal else request.dispatch, journal=journal)
    report.update(association="task_input_revision_execution_attempt_only", reported_status=None,
                  reported_reason=None, evidence_source=None, reported_task=None,
                  reported_input_revision=None, reported_execution_attempt=None)
    if report["status"] != "read":
        return report
    try:
        observed = document if journal else inspect_dispatch(document)
    except ValueError:
        return {**report, "status": "invalid", "reason": "invalid_dispatch"}
    target = observed["target"]
    report.update(reported_status=observed["status"], reported_reason=observed["reason"], evidence_source=observed["evidence_source"],
                  reported_task=target["task_id"], reported_input_revision=target["input_revision"], reported_execution_attempt=target["attempt_id"])
    report["status"], report["reason"] = _alignment(request, plan_current, target["input_revision"],
                                                  task=target["task_id"], attempt=target["attempt_id"])
    if report["status"] == "observed" and observed["status"] == "unknown":
        report.update(status="unconfirmed", reason="reported_status_unknown")
    return report


def _resume_part(source: SourcePin | None, request: RecoveryRequest, plan_current: bool, *,
                 checkpoint: bool) -> tuple[dict, dict | None]:
    report, document = _read(source)
    report["ci"] = None
    if report["status"] != "read":
        return report, None
    try:
        indexed = index_resume_snapshot(document, checkpoint=checkpoint)
    except ValueError:
        return {**report, "status": "invalid", "reason": "invalid_resume_snapshot"}, None
    selected = indexed.get(request.task)
    if selected is None:
        return {**report, "status": "unconfirmed", "reason": "task_not_in_resume_snapshot"}, document
    ci = {key: selected[key] for key in ("pull_request", "head_sha", "run_id", "run_attempt", "input_revision")}
    if checkpoint:
        ci["completed"] = selected["completed"]
    report["ci"] = ci
    report["status"], report["reason"] = _alignment(request, plan_current, selected["input_revision"], project=document["project"])
    return report, document


def _comparison(checkpoint: dict | None, observation: dict | None, task: str) -> dict | None:
    if checkpoint is None or observation is None or checkpoint["project"] != observation["project"]:
        return None
    try:
        report = inspect_resume(checkpoint, observation)
    except ValueError:
        return None
    return next((row for row in report["tasks"] if row["id"] == task), None)


def _resume_state(checkpoint: dict, observation: dict, comparison: dict | None) -> tuple[str, str | None]:
    statuses = checkpoint["status"], observation["status"]
    if statuses == ("not_supplied", "not_supplied"):
        return "not_supplied", None
    if any(status not in ("observed", "stale") for status in statuses):
        return "unconfirmed", "resume_sources_unconfirmed"
    for source in (checkpoint, observation):
        if source["status"] == "stale":
            return "stale", source["reason"]
    if comparison is None:
        return "unconfirmed", "resume_comparison_unconfirmed"
    if comparison["evidence"] == "matched":
        return "observed", None
    if comparison["evidence"] == "stale":
        return "stale", comparison["reason"]
    return "unconfirmed", comparison["reason"]


def _resume(request: RecoveryRequest, plan_current: bool) -> dict:
    saved, seen = request.resume if request.resume is not None else (None, None)
    checkpoint, old = _resume_part(saved, request, plan_current, checkpoint=True)
    observation, current = _resume_part(seen, request, plan_current, checkpoint=False)
    comparison = _comparison(old, current, request.task)
    status, reason = _resume_state(checkpoint, observation, comparison)
    ci = checkpoint["ci"]
    return {"status": status, "reason": reason, "association": "input_revision_only",
            "checkpoint": checkpoint, "observation": observation,
            "evidence": comparison["evidence"] if comparison is not None else None,
            "disposition": comparison["disposition"] if comparison is not None else None,
            "recorded_completion": ci["completed"] if isinstance(ci, dict) else None,
            "completion_scope": "historical_checkpoint_only"}


def recovery_view(request: RecoveryRequest) -> dict[str, object]:
    """Compose selected pinned observations; no authorization, action or acceptance."""
    plan = _plan(request)
    current = plan["status"] == "observed"
    sources = {"plan": plan, "resume": _resume(request, current), "activity": _activity(request, current),
               "dispatch": _dispatch(request, current), "journal": _dispatch(request, current, journal=True)}
    observed = current and sources["dispatch"]["status"] == "observed" and all(
        source["status"] in ("observed", "not_supplied") for source in sources.values())
    return {"schema_version": 1, "kind": "local_recovery_view_v1", "status": "observed" if observed else "recheck",
            "reason": "supplied_sources_associated" if observed else "sources_require_recheck",
            "target": {"project": request.project, "task": request.task, "input_revision": request.input_revision,
                       "execution_attempt": request.execution_attempt},
            "sources": sources, "execution": "not_evaluated", "authorization": "not_evaluated",
            "acceptance": "not_evaluated", "transmission": "not_performed"}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error("Invalid recovery-view arguments; see recovery-view --help.")


def _pin(parser: _Parser, values: list[str]) -> SourcePin:
    path, pin = values
    if not path or not is_input_revision(pin):
        parser.error("Expected one explicit local path and SHA-256 pin.")
    return SourcePin(path, pin)


def _optional_pin(parser: _Parser, values: list[list[str]] | None) -> SourcePin | None:
    return None if values is None else _pin(parser, values[0])


def _arguments(argv: list[str]) -> RecoveryRequest:
    parser = _Parser(prog="project_controller recovery-view", allow_abbrev=False,
                     description="Observe explicitly pinned local recovery snapshots without executing a task.")
    parser.add_argument("--plan", nargs=2, action="append", required=True, metavar=("PLAN", "SHA256"))
    for argument in ("--project", "--task", "--input-revision", "--execution-attempt"):
        parser.add_argument(argument, action="append", required=True)
    parser.add_argument("--resume", nargs=4, action="append", metavar=("CHECKPOINT", "PIN", "OBSERVATION", "PIN"))
    for argument in ("--activity", "--dispatch", "--journal"):
        parser.add_argument(argument, nargs=2, action="append", metavar=("FILE", "PIN"))
    parser.add_argument("--as-of", action="append", type=parse_activity_time, metavar="UNIX_SECONDS")
    args = parser.parse_args(argv)
    required = (args.plan, args.project, args.task, args.input_revision, args.execution_attempt)
    optional = (args.resume, args.activity, args.as_of, args.dispatch, args.journal)
    if any(len(value) != 1 for value in required) or any(value is not None and len(value) != 1 for value in optional):
        parser.error("Each option must be supplied at most once.")
    if (args.activity is None) != (args.as_of is None):
        parser.error("Activity and reference time must be supplied together.")
    if not all(is_task_id(value[0]) for value in (args.project, args.task, args.execution_attempt)) or not is_input_revision(args.input_revision[0]):
        parser.error("Expected exact selected task identity.")
    resume = None if args.resume is None else (_pin(parser, args.resume[0][:2]), _pin(parser, args.resume[0][2:]))
    return RecoveryRequest(_pin(parser, args.plan[0]), args.project[0], args.task[0], args.input_revision[0],
                           args.execution_attempt[0], resume, _optional_pin(parser, args.activity),
                           args.as_of[0] if args.as_of is not None else None,
                           _optional_pin(parser, args.dispatch), _optional_pin(parser, args.journal))


def recovery_view_command(argv: list[str]) -> int:
    try:
        report = recovery_view(_arguments(argv))
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "observed" else 4
