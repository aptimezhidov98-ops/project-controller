"""Inspect a caller-managed task snapshot without dispatching or saving anything."""

import argparse
import json
import sys
from typing import TYPE_CHECKING, NoReturn

from .task_plan import (
    PlanError,
    coordination_advice,
    inspect_plan,
    is_input_revision,
    is_task_id,
    read_snapshot,
)

if TYPE_CHECKING:
    from .ci_admission import CIProof

_DRAFT_MAX_BYTES = 8192
_DRAFT_FIELDS = ("id", "role", "goal", "criteria", "scope", "constraints")


def _compact_json(value):
    # Keeping ASCII escapes makes these exact UTF-8 bytes independent of the
    # terminal encoding; a reader of the JSON still gets the original Unicode.
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _manual_draft(document, plan_report, task_id, expected_revision):
    report = {"schema_version": 1, "status": "not_prepared", "task": task_id,
              "authorization": "not_evaluated", "reason": "task_not_found", "draft": None}
    row = next((item for item in plan_report["tasks"] if item["id"] == task_id), None)
    if row is None:
        return report
    advice = coordination_advice(row)
    if advice["action"] != "prepare":
        return {**report, "reason": advice["reason"]}
    if row["input_revision"] != expected_revision:
        return {**report, "reason": "input_revision_mismatch"}

    task = next(item for item in document["tasks"] if item["id"] == task_id)
    if row["stage"] != "ready" or {"assignment_id", "result", "review"} & task.keys():
        return {**report, "reason": "plan_state_unverified"}
    copy_text = (task["goal"], *task["criteria"], *task["scope"], *task["constraints"])
    if not all(text.isprintable() for text in copy_text):
        return {**report, "reason": "unsafe_copy_content"}

    draft = {"project": document["project"], **{key: task[key] for key in _DRAFT_FIELDS},
             "input_revision": row["input_revision"]}
    if len(_compact_json(draft).encode("utf-8")) > _DRAFT_MAX_BYTES:
        return {**report, "reason": "draft_too_large"}
    return {**report, "status": "prepared", "reason": "local_plan_for_manual_copy", "draft": draft}


_QUALITY_DRAFT_FLAGS = ("--required-quality", "--required-quality-sha256", "--reviewed-plan-sha256")


class _PlanParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error("Invalid plan arguments; see plan --help.")


_CI_FLAGS = ("--reviewed-ci", "--reviewed-ci-sha256", "--ci-repository")


def _ci_request(args: argparse.Namespace, parser: _PlanParser, *, strict: bool) -> "CIProof | None":
    paths, pins, repos = (getattr(args, flag[2:].replace("-", "_"), None) for flag in _CI_FLAGS)
    if paths is pins is repos is None:
        return None
    if (not strict or paths is None or pins is None or repos is None
            or len(paths) != 1 or len(pins) != 1 or len(repos) != 1 or not is_input_revision(pins[0])):
        parser.error("reviewed CI requires a strict draft, one snapshot, one pin and one repository")
    from .ci_admission import CIProof
    return CIProof(paths[0], pins[0], repos[0])


def _plan_parser(argv: list[str]) -> _PlanParser:
    parser = _PlanParser(prog="project_controller plan", allow_abbrev=False,
                         description="Inspect a local plan snapshot without executing or saving anything.")
    parser.add_argument("--file", metavar="PATH", required=True, action="append")
    # Keep the existing help and error usage unchanged for ordinary plan calls.
    parser.add_argument("--coordination", action="count", default=0, help=argparse.SUPPRESS)
    draft_flags = ("--draft-task", "--input-revision")
    if any(arg.partition("=")[0] in draft_flags for arg in argv):
        parser.add_argument("--draft-task", metavar="ID", action="append",
                            help="prepare text for manually copying one ready task")
        parser.add_argument("--input-revision", metavar="SHA256", action="append",
                            help="expected input revision for the selected draft task")
    if any(arg.partition("=")[0] in _QUALITY_DRAFT_FLAGS for arg in argv):
        for flag in _QUALITY_DRAFT_FLAGS:
            parser.add_argument(flag, action="append")
    if any(arg.partition("=")[0] == "--before-dispatch" for arg in argv):
        parser.add_argument("--before-dispatch", action="count", default=0,
                            help="verify prerequisites before preparing the first manual draft")
    if any(arg.partition("=")[0] in _CI_FLAGS for arg in argv):
        for flag in _CI_FLAGS:
            parser.add_argument(flag, action="append")
    return parser


def plan_command(argv: list[str]) -> int:
    parser = _plan_parser(argv)
    args = parser.parse_args(argv)
    if len(args.file) != 1:
        parser.error("ambiguous plan path")
    if args.coordination > 1:
        parser.error("ambiguous coordination flag")
    draft_request = _draft_request(args, parser)
    strict_request = _strict_request(args, parser, draft_request)
    before_dispatch = _preparation_requested(args, parser, has_strict_request=strict_request is not None)
    ci_proof = _ci_request(args, parser, strict=strict_request is not None)
    if strict_request is not None and draft_request is not None:
        return _strict_draft(args.file[0], *draft_request, *strict_request, before_dispatch=before_dispatch, ci_proof=ci_proof)
    try:
        document = read_snapshot(args.file[0])
        report = inspect_plan(document)
    except PlanError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local plan file.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    if draft_request is not None:
        draft_report = _manual_draft(document, report, *draft_request)
        print(_compact_json(draft_report))
        return 0 if draft_report["status"] == "prepared" else 4
    if args.coordination:
        for row in report["tasks"]:
            row["coordination"] = coordination_advice(row)
    print(json.dumps(report, indent=2))
    return 0


def _preparation_requested(args: argparse.Namespace, parser: _PlanParser, *,
                           has_strict_request: bool) -> bool:
    count: int = getattr(args, "before_dispatch", 0)
    if count > 1 or (count and not has_strict_request):
        parser.error("before-dispatch requires an exact strict draft request")
    return bool(count)


def _draft_request(args: argparse.Namespace, parser: _PlanParser) -> tuple[str, str] | None:
    tasks: list[str] | None = getattr(args, "draft_task", None)
    pins: list[str] | None = getattr(args, "input_revision", None)
    if tasks is None and pins is None:
        return None
    if (args.coordination or tasks is None or pins is None or len(tasks) != 1
            or len(pins) != 1 or not is_task_id(tasks[0]) or not is_input_revision(pins[0])):
        parser.error("draft requires one task and revision, without coordination")
    return tasks[0], pins[0]


def _strict_request(args: argparse.Namespace, parser: _PlanParser,
                    draft: tuple[str, str] | None) -> tuple[str, str, str] | None:
    manifest: list[str] | None = getattr(args, "required_quality", None)
    manifest_pin: list[str] | None = getattr(args, "required_quality_sha256", None)
    plan_pin: list[str] | None = getattr(args, "reviewed_plan_sha256", None)
    if manifest is None and manifest_pin is None and plan_pin is None:
        return None
    if (draft is None or manifest is None or manifest_pin is None or plan_pin is None
            or len(manifest) != 1 or len(manifest_pin) != 1 or len(plan_pin) != 1
            or not is_input_revision(manifest_pin[0]) or not is_input_revision(plan_pin[0])):
        parser.error("strict draft requires one quality manifest and both pins")
    return manifest[0], manifest_pin[0], plan_pin[0]


def _strict_draft(path: str, task_id: str, expected_revision: str, manifest: str,
                  manifest_pin: str, plan_pin: str, *, before_dispatch: bool = False,
                  ci_proof: "CIProof | None" = None) -> int:
    from .admission import evaluate_admission, evaluate_preparation, recheck

    deferred = None
    try:
        document = read_snapshot(path, expected_sha256=plan_pin)
        report = inspect_plan(document)
        draft = _manual_draft(document, report, task_id, expected_revision)
        if draft["reason"] == "input_revision_mismatch":
            admission = recheck(task_id, "input_revision_mismatch")
        elif before_dispatch:
            admission, deferred = evaluate_preparation(document, report, task_id, manifest, manifest_pin, ci_proof=ci_proof)
        else:
            admission = evaluate_admission(document, report, task_id, manifest, manifest_pin, ci_proof=ci_proof)
    except (OSError, ValueError):
        admission = recheck(task_id, "reviewed_plan_unconfirmed")
        draft = {"schema_version": 1, "task": task_id, "authorization": "not_evaluated"}
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130

    if admission["status"] != "no_local_veto":
        if draft.get("status") != "not_prepared":
            draft["reason"] = "mandatory_quality_" + admission["status"]
        draft.update(status="not_prepared", draft=None)
    draft["admission"] = admission
    if before_dispatch:
        _mark_preparation(draft, deferred)
    print(_compact_json(draft))
    return 0 if draft["status"] == "prepared" else 4


def _mark_preparation(draft, deferred):
    payload = draft["draft"]
    if payload is not None and deferred is not None:
        payload["quality_after_result"] = deferred
        if len(_compact_json(payload).encode("utf-8")) > _DRAFT_MAX_BYTES:
            draft.update(status="not_prepared", reason="draft_too_large", draft=None)
    draft["mode"] = "before_dispatch"
    draft["next_action"] = _preparation_action(draft)


def _preparation_action(draft) -> str:
    if draft["status"] == "prepared":
        return "review_and_copy"
    admission = draft["admission"]
    if admission["status"] == "stop":
        return "resolve_quality_block"
    if draft["reason"] == "dependency_unaccepted" and all(
            item["reason"] == "current_result_unconfirmed" for item in admission["findings"]):
        return "wait_for_predecessor"
    if draft["reason"] == "accepted_in_plan" and admission["status"] == "no_local_veto":
        return "none"
    return "recheck"
