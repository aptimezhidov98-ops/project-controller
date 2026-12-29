"""Inspect a caller-managed task snapshot without dispatching or saving anything."""

import argparse
import json
import sys
from functools import partial
from typing import TYPE_CHECKING, Any, NoReturn

from .draft_context import (
    PreviewRequest,
    add_preview_arguments,
    context_preview,
    preview_denial,
    preview_request,
)
from .manual_draft import compact_json as _compact_json
from .manual_draft import prepare_manual_draft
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
    from .manual_review import ReviewTarget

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


def _add_result_arguments(parser: _PlanParser, argv: list[str]) -> None:
    present = {arg.partition("=")[0] for arg in argv}
    for flag in ("--change-repository", "--assess-result", "--accept-result"):
        if flag in present:
            parser.add_argument(flag, action="append")
    for flag in ("--acceptance-preview", "--result-preview", "--assignment-preview", "--review-preview", "--attest-review-source", "--repair-preview"):
        if flag in present:
            parser.add_argument(flag, action="count")
    for flag in ("--record-result", "--result-author", "--confirm-result", "--confirm-acceptance", "--output-plan",
                 "--declare-assignment", "--assignment-id", "--confirm-assignment",
                 "--review-card", "--record-review", "--review-response", "--confirm-review",
                 "--declare-repair", "--confirm-repair", "--repair-handoff", "--record-repaired-result"):
        if flag in present:
            parser.add_argument(flag, action="append")


def _add_ci_card_arguments(parser: _PlanParser, argv: list[str]) -> None:
    present = {arg.partition("=")[0] for arg in argv}
    flags = {"--ci-card", "--ci-check-id"}
    if not flags & present:
        return
    allowed = flags | set(_QUALITY_DRAFT_FLAGS) | {"--file", "--input-revision", "--change-repository", "--help"}
    if any(arg.startswith("--") and arg not in allowed for arg in present):
        parser.error("CI card is a separate read-only mode")
    parser.add_argument("--ci-card", action="append", required=True, metavar="TASK")
    parser.add_argument("--ci-check-id", action="append", required=True, metavar="CHECK_ID",
                        help="each exact required check ID, with no claimed conclusion")


def _add_assignment_exception_arguments(parser: _PlanParser, argv: list[str]) -> None:
    present = {arg.partition("=")[0] for arg in argv}
    flags = {"--ack-original-issues", "--exception-reason"}
    if not flags & present:
        return
    allowed = flags | set(_QUALITY_DRAFT_FLAGS) | set(_CI_FLAGS) | {
        "--file", "--input-revision", "--change-repository", "--declare-assignment", "--assignment-id",
        "--output-plan", "--assignment-preview", "--confirm-assignment", "--help",
    }
    if "--declare-assignment" not in present or any(arg.startswith("--") and arg not in allowed for arg in present):
        parser.error("original applicability exception requires an explicit assignment")
    parser.add_argument("--ack-original-issues", action="append", metavar="SHA256",
                        help="exact observed original applicability issue digest for this assignment")
    parser.add_argument("--exception-reason", action="append", metavar="TEXT",
                        help="local explicit reason, never an acceptance or execution permission")


def _plan_parser(argv: list[str]) -> _PlanParser:
    parser = _PlanParser(prog="project_controller plan", allow_abbrev=False,
                         description="Inspect a local plan snapshot without executing or saving anything.")
    parser.add_argument("--file", metavar="PATH", required=True, action="append")
    # Keep the existing help and error usage unchanged for ordinary plan calls.
    parser.add_argument("--coordination", action="count", default=0, help=argparse.SUPPRESS)
    _add_ci_card_arguments(parser, argv)
    _add_result_arguments(parser, argv)
    _add_assignment_exception_arguments(parser, argv)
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
    if any(arg.partition("=")[0] == "--readiness-report" for arg in argv):
        parser.add_argument("--readiness-report", action="count", default=0)
    add_preview_arguments(parser, argv)
    return parser


def plan_command(argv: list[str]) -> int:
    parser = _plan_parser(argv)
    args = parser.parse_args(argv)
    if len(args.file) != 1:
        parser.error("ambiguous plan path")
    if args.coordination > 1:
        parser.error("ambiguous coordination flag")
    change_repository = _change_request(args, parser)
    if getattr(args, "ci_card", None) is not None:
        return _ci_card_command(args, parser, change_repository)
    transition = _transition_command(args, parser, change_repository)
    if transition is not None:
        return transition
    if getattr(args, "assess_result", None) is not None:
        return _assess_result_command(args, parser, change_repository)
    if getattr(args, "readiness_report", 0):
        return _readiness_command(args, parser, change_repository=change_repository)
    draft_request = _draft_request(args, parser)
    strict_request = _strict_request(args, parser, enabled=draft_request is not None)
    before_dispatch = _preparation_requested(args, parser, has_strict_request=strict_request is not None)
    preview = preview_request(args, parser, before_dispatch=before_dispatch)
    ci_proof = _ci_request(args, parser, strict=strict_request is not None)
    if change_repository is not None and (strict_request is None or preview is not None):
        parser.error("change repository requires strict inputs without context preview")
    if strict_request is not None and draft_request is not None:
        return _strict_draft(args.file[0], *draft_request, *strict_request, before_dispatch=before_dispatch,
                             ci_proof=ci_proof, preview=preview, change_repository=change_repository)
    return _ordinary_plan(args.file[0], draft_request, coordination=bool(args.coordination))


def _transition_command(args: argparse.Namespace, parser: _PlanParser, repository: str | None) -> int | None:
    modes = (
        (("declare_repair", "confirm_repair", "repair_preview", "repair_handoff"), _manual_repair_command),
        (("review_card", "record_review", "review_response", "review_preview", "confirm_review", "attest_review_source"),
         _manual_review_command),
        (("declare_assignment", "assignment_preview", "confirm_assignment", "assignment_id"), _manual_assignment_command),
        (("record_result", "record_repaired_result", "result_preview", "confirm_result", "result_author"), _manual_result_command),
        (("accept_result", "acceptance_preview", "confirm_acceptance", "output_plan"), _manual_acceptance_command),
    )
    for names, command in modes:
        if any(getattr(args, name, None) is not None for name in names):
            return command(args, parser, repository)
    return None


def _change_request(args: argparse.Namespace, parser: _PlanParser) -> str | None:
    paths = getattr(args, "change_repository", None)
    if paths is None:
        return None
    if len(paths) != 1:
        parser.error("select one change repository")
    return paths[0]


def _assess_result_command(args: argparse.Namespace, parser: _PlanParser, change_repository: str | None) -> int:
    from .change_set_report import assess_result

    tasks, revisions = args.assess_result, getattr(args, "input_revision", None)
    exclusive = ("draft_task", "coordination", "before_dispatch", "readiness_report", "preview_context_file", "context_repository")
    if (change_repository is None or len(tasks) != 1 or not is_task_id(tasks[0]) or revisions is None
            or len(revisions) != 1 or not is_input_revision(revisions[0])
            or any(getattr(args, name, None) for name in exclusive)):
        parser.error("assess-result requires one task revision and change repository, without other modes")
    pins = _strict_request(args, parser, enabled=True)
    if pins is None:
        parser.error("assess-result requires reviewed inputs")
    ci = _ci_request(args, parser, strict=True)
    try:
        report, code = assess_result(args.file[0], tasks[0], revisions[0], *pins, change_repository, ci)
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(_compact_json(report))
    return code


def _manual_repair_command(args: argparse.Namespace, parser: _PlanParser, change_repository: str | None) -> int:
    from .manual_repair import (
        RepairRequest,
        RepairTarget,
        execute_repair,
        observe_repair_handoff,
        preview_repair,
    )

    declarations, resumes = getattr(args, "declare_repair", None), getattr(args, "repair_handoff", None)
    tasks = resumes if resumes is not None else declarations
    revisions, outputs = getattr(args, "input_revision", None), getattr(args, "output_plan", None)
    preview, confirmations = getattr(args, "repair_preview", None), getattr(args, "confirm_repair", None)
    exclusive = ("assess_result", "accept_result", "acceptance_preview", "confirm_acceptance",
                 "record_result", "record_repaired_result", "result_preview", "confirm_result", "result_author",
                 "declare_assignment", "assignment_preview", "confirm_assignment", "assignment_id",
                 "review_card", "record_review", "review_response", "review_preview", "confirm_review", "attest_review_source",
                 "draft_task", "coordination", "before_dispatch", "readiness_report", "preview_context_file", "context_repository")
    if (change_repository is None or tasks is None or len(tasks) != 1 or not is_task_id(tasks[0])
            or revisions is None or len(revisions) != 1 or not is_input_revision(revisions[0])
            or any(getattr(args, name, None) for name in exclusive)):
        parser.error("repair requires one task revision and repository")
    pins = _strict_request(args, parser, enabled=True)
    if pins is None:
        parser.error("repair requires pinned inputs")
    ci = _ci_request(args, parser, strict=True)
    target = RepairTarget(args.file[0], tasks[0], revisions[0], *pins, change_repository, ci)
    try:
        if resumes is not None:
            if declarations is not None or any(value is not None for value in (outputs, preview, confirmations)):
                parser.error("repair handoff is read-only")
            report, code = observe_repair_handoff(target)
        else:
            if outputs is None or len(outputs) != 1:
                parser.error("repair declaration requires one destination")
            request = RepairRequest(target, outputs[0])
            if preview == 1 and confirmations is None:
                report, code = preview_repair(request)
            else:
                if preview is not None or confirmations is None or len(confirmations) != 1 or not is_input_revision(confirmations[0]):
                    parser.error("repair requires one exact confirmation")
                outcome = execute_repair(request, confirmations[0])
                report, code = outcome.report, outcome.code
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(_compact_json(report))
    return code


def _ci_card_command(args: argparse.Namespace, parser: _PlanParser, change_repository: str | None) -> int:
    from .ci_admission import ci_policy_digest
    from .manual_review import ReviewTarget, ci_card

    tasks, revisions, ids = args.ci_card, getattr(args, "input_revision", None), args.ci_check_id
    if (change_repository is None or len(tasks) != 1 or not is_task_id(tasks[0])
            or revisions is None or len(revisions) != 1 or not is_input_revision(revisions[0])):
        parser.error("CI card requires one task revision and repository")
    pins = _strict_request(args, parser, enabled=True)
    if pins is None:
        parser.error("CI card requires pinned inputs")
    try:
        ci_policy_digest(ids)
    except ValueError:
        parser.error("CI card requires distinct exact check IDs")
    target = ReviewTarget(args.file[0], tasks[0], revisions[0], *pins, change_repository, None)
    try:
        text, code = ci_card(target, ids)
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(text)
    return code


def _manual_review_command(args: argparse.Namespace, parser: _PlanParser, change_repository: str | None) -> int:
    from .manual_review import ReviewTarget, review_card

    cards, records = getattr(args, "review_card", None), getattr(args, "record_review", None)
    tasks = cards if cards is not None else records
    revisions = getattr(args, "input_revision", None)
    responses, outputs = getattr(args, "review_response", None), getattr(args, "output_plan", None)
    preview, confirmations = getattr(args, "review_preview", None), getattr(args, "confirm_review", None)
    attested = getattr(args, "attest_review_source", None)
    exclusive = ("assess_result", "accept_result", "acceptance_preview", "confirm_acceptance",
                 "record_result", "record_repaired_result", "result_preview", "confirm_result", "result_author",
                 "declare_assignment", "assignment_preview", "confirm_assignment", "assignment_id",
                 "draft_task", "coordination", "before_dispatch", "readiness_report",
                 "preview_context_file", "context_repository")
    if (change_repository is None or tasks is None or len(tasks) != 1 or not is_task_id(tasks[0])
            or revisions is None or len(revisions) != 1 or not is_input_revision(revisions[0])
            or any(getattr(args, name, None) for name in exclusive)):
        parser.error("review receipt requires one task revision and repository")
    pins = _strict_request(args, parser, enabled=True)
    if pins is None:
        parser.error("review receipt requires pinned inputs")
    ci = _ci_request(args, parser, strict=True)
    target = ReviewTarget(args.file[0], tasks[0], revisions[0], *pins, change_repository, ci)
    try:
        if cards is not None:
            if records is not None or any(value is not None for value in (responses, outputs, preview, confirmations, attested)):
                parser.error("review card is read-only")
            report, code = review_card(target)
        else:
            report, code = _review_receipt(parser, target, responses, outputs, preview, confirmations, attested)
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(_compact_json(report))
    return code


def _review_receipt(parser: _PlanParser, target: "ReviewTarget", responses: list[str] | None,
                    outputs: list[str] | None, preview: int | None, confirmations: list[str] | None,
                    attested: int | None) -> tuple[dict, int]:
    from .manual_review import ReviewRequest, execute_review, preview_review

    if responses is None or len(responses) != 1 or outputs is None or len(outputs) != 1:
        parser.error("review receipt requires one received response and destination")
    request = ReviewRequest(target, responses[0], outputs[0])
    if preview == 1 and confirmations is None and attested is None:
        return preview_review(request)
    if (preview is not None or confirmations is None or len(confirmations) != 1
            or not is_input_revision(confirmations[0]) or attested != 1):
        parser.error("review receipt requires one confirmation and explicit source attestation")
    outcome = execute_review(request, confirmations[0], attested_source=True)
    return outcome.report, outcome.code


def _assignment_exception(args: argparse.Namespace, parser: _PlanParser):
    from .manual_assignment import OriginalException, valid_exception_reason

    issues, reasons = getattr(args, "ack_original_issues", None), getattr(args, "exception_reason", None)
    if issues is reasons is None:
        return None
    if (issues is None or reasons is None or len(issues) != 1 or len(reasons) != 1
            or not is_input_revision(issues[0]) or not valid_exception_reason(reasons[0])):
        parser.error("an original applicability exception requires one exact digest and one bounded reason")
    return OriginalException(issues[0], reasons[0])


def _manual_assignment_command(args: argparse.Namespace, parser: _PlanParser, change_repository: str | None) -> int:
    from .manual_assignment import (
        AssignmentRequest,
        execute_assignment,
        preview_assignment,
    )

    tasks, assignments = getattr(args, "declare_assignment", None), getattr(args, "assignment_id", None)
    preview, confirmations = getattr(args, "assignment_preview", None), getattr(args, "confirm_assignment", None)
    revisions, outputs = getattr(args, "input_revision", None), getattr(args, "output_plan", None)
    exclusive = ("assess_result", "accept_result", "acceptance_preview", "confirm_acceptance",
                 "record_result", "record_repaired_result", "result_preview", "confirm_result", "result_author",
                 "draft_task", "coordination", "before_dispatch", "readiness_report",
                 "preview_context_file", "context_repository")
    if (change_repository is None or tasks is None or len(tasks) != 1 or not is_task_id(tasks[0])
            or assignments is None or len(assignments) != 1 or not is_task_id(assignments[0])
            or revisions is None or len(revisions) != 1 or not is_input_revision(revisions[0])
            or outputs is None or len(outputs) != 1 or any(getattr(args, name, None) for name in exclusive)):
        parser.error("declare-assignment requires one task revision, assignment ID, repository and destination")
    confirmation = None
    if preview == 1:
        if confirmations is not None:
            parser.error("assignment preview cannot confirm or publish")
    else:
        if preview is not None or confirmations is None or len(confirmations) != 1 or not is_input_revision(confirmations[0]):
            parser.error("declare-assignment requires one explicit confirmation pin")
        confirmation = confirmations[0]
    pins = _strict_request(args, parser, enabled=True)
    if pins is None:
        parser.error("declare-assignment requires pinned inputs")
    ci = _ci_request(args, parser, strict=True)
    exception = _assignment_exception(args, parser)
    request = AssignmentRequest(args.file[0], tasks[0], revisions[0], *pins, change_repository, ci,
                                assignments[0], outputs[0], exception)
    try:
        if confirmation is None:
            report, code = preview_assignment(request)
        else:
            outcome = execute_assignment(request, confirmation)
            report, code = outcome.report, outcome.code
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(_compact_json(report))
    return code


def _manual_result_command(args: argparse.Namespace, parser: _PlanParser, change_repository: str | None) -> int:
    from .manual_result import ResultRequest, execute_result, preview_result

    ordinary, repaired = getattr(args, "record_result", None), getattr(args, "record_repaired_result", None)
    if ordinary is not None and repaired is not None:
        parser.error("select one result receipt mode")
    tasks, authors = repaired if repaired is not None else ordinary, getattr(args, "result_author", None)
    preview, confirmations = getattr(args, "result_preview", None), getattr(args, "confirm_result", None)
    revisions, outputs = getattr(args, "input_revision", None), getattr(args, "output_plan", None)
    exclusive = ("assess_result", "accept_result", "acceptance_preview", "confirm_acceptance",
                 "draft_task", "coordination", "before_dispatch", "readiness_report",
                 "preview_context_file", "context_repository", "reviewed_ci", "reviewed_ci_sha256", "ci_repository")
    if (change_repository is None or tasks is None or len(tasks) != 1 or not is_task_id(tasks[0])
            or authors is None or len(authors) != 1 or not is_task_id(authors[0])
            or revisions is None or len(revisions) != 1 or not is_input_revision(revisions[0])
            or outputs is None or len(outputs) != 1 or any(getattr(args, name, None) for name in exclusive)):
        parser.error("record-result requires one task revision, author, repository and destination")
    confirmation = None
    if preview == 1:
        if confirmations is not None:
            parser.error("result preview cannot confirm or publish")
    else:
        if (preview is not None or confirmations is None or len(confirmations) != 1
                or not is_input_revision(confirmations[0])):
            parser.error("record-result requires one explicit confirmation pin")
        confirmation = confirmations[0]
    pins = _strict_request(args, parser, enabled=True)
    if pins is None:
        parser.error("record-result requires pinned inputs")
    request = ResultRequest(args.file[0], tasks[0], revisions[0], *pins, change_repository, authors[0], outputs[0],
                            repaired=repaired is not None)
    try:
        if confirmation is None:
            report, code = preview_result(request)
        else:
            outcome = execute_result(request, confirmation)
            report, code = outcome.report, outcome.code
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(_compact_json(report))
    return code


def _manual_acceptance_command(args: argparse.Namespace, parser: _PlanParser, change_repository: str | None) -> int:
    from .manual_acceptance import AcceptanceRequest, accept_result, preview_acceptance

    preview = getattr(args, "acceptance_preview", None)
    confirmations = getattr(args, "confirm_acceptance", None)
    assess, accept = getattr(args, "assess_result", None), getattr(args, "accept_result", None)
    revisions, outputs = getattr(args, "input_revision", None), getattr(args, "output_plan", None)
    tasks = assess if preview == 1 else accept
    exclusive = ("draft_task", "coordination", "before_dispatch", "readiness_report", "preview_context_file", "context_repository")
    if (change_repository is None or tasks is None or len(tasks) != 1 or not is_task_id(tasks[0])
            or revisions is None or len(revisions) != 1 or not is_input_revision(revisions[0])
            or outputs is None or len(outputs) != 1 or any(getattr(args, name, None) for name in exclusive)):
        parser.error("manual acceptance requires one task revision, repository and destination")
    confirmation = None
    if preview == 1:
        if accept is not None or confirmations is not None:
            parser.error("acceptance preview cannot confirm or publish")
    else:
        if (preview is not None or assess is not None or confirmations is None
                or len(confirmations) != 1 or not is_input_revision(confirmations[0])):
            parser.error("accept-result requires one explicit confirmation pin")
        confirmation = confirmations[0]
    pins = _strict_request(args, parser, enabled=True)
    if pins is None:
        parser.error("manual acceptance requires reviewed inputs")
    ci = _ci_request(args, parser, strict=True)
    request = AcceptanceRequest(args.file[0], tasks[0], revisions[0], *pins, change_repository, ci, outputs[0])
    try:
        report, code = preview_acceptance(request) if confirmation is None else accept_result(request, confirmation)
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(_compact_json(report))
    return code


def _ordinary_plan(path: str, draft_request: tuple[str, str] | None, *, coordination: bool) -> int:
    try:
        document = read_snapshot(path)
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
        draft_report = prepare_manual_draft(document, report, *draft_request)
        print(_compact_json(draft_report))
        return 0 if draft_report["status"] == "prepared" else 4
    if coordination:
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
                    *, enabled: bool) -> tuple[str, str, str] | None:
    manifest: list[str] | None = getattr(args, "required_quality", None)
    manifest_pin: list[str] | None = getattr(args, "required_quality_sha256", None)
    plan_pin: list[str] | None = getattr(args, "reviewed_plan_sha256", None)
    if manifest is None and manifest_pin is None and plan_pin is None:
        return None
    if (not enabled or manifest is None or manifest_pin is None or plan_pin is None
            or len(manifest) != 1 or len(manifest_pin) != 1 or len(plan_pin) != 1
            or not is_input_revision(manifest_pin[0]) or not is_input_revision(plan_pin[0])):
        parser.error("strict draft requires one quality manifest and both pins")
    return manifest[0], manifest_pin[0], plan_pin[0]


def _strict_draft(path: str, task_id: str, expected_revision: str, manifest: str,
                  manifest_pin: str, plan_pin: str, *, before_dispatch: bool = False,
                  ci_proof: "CIProof | None" = None, preview: PreviewRequest | None = None,
                  change_repository: str | None = None) -> int:
    from .admission import evaluate_strict_inputs
    from .strict_draft import strict_manual_draft, unconfirmed_strict_draft

    document = None
    try:
        document = read_snapshot(path, expected_sha256=plan_pin)
        report = inspect_plan(document)
        assess = partial(evaluate_strict_inputs, document, report, task_id, manifest, manifest_pin,
                         before_dispatch=before_dispatch, ci_proof=ci_proof, change_repository=change_repository)
        draft = strict_manual_draft(document, report, task_id, expected_revision, assess, before_dispatch=before_dispatch)
    except (OSError, ValueError):
        draft = unconfirmed_strict_draft(task_id, before_dispatch=before_dispatch)
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    return _print_draft(draft, document, task_id, preview)


def _print_draft(draft: dict[str, Any], document: dict | None, task_id: str, preview: PreviewRequest | None) -> int:
    # Never construct a context reader when canonical preparation rejected the draft.
    if preview is None or draft["status"] != "prepared":
        print(_compact_json(draft if preview is None else preview_denial(draft)))
        return 0 if draft["status"] == "prepared" else 4
    if document is None or draft["admission"]["status"] != "no_local_veto":
        print(_compact_json({"status": "not_prepared", "reason": "strict_preparation_unconfirmed",
                             "draft": None, "context": None, "authorization": "not_evaluated"}))
        return 4
    task = next(item for item in document["tasks"] if item["id"] == task_id)
    try:
        report, code = context_preview(preview, task, draft["draft"])
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(_compact_json(report))
    return code


def _readiness_command(args: argparse.Namespace, parser: _PlanParser, *, change_repository: str | None = None) -> int:
    from .plan_readiness import observe_plan_readiness

    exclusive = ("draft_task", "input_revision", "coordination", "before_dispatch", "preview_context_file", "context_repository")
    if args.readiness_report != 1 or any(getattr(args, name, None) for name in exclusive):
        parser.error("readiness report cannot be combined with draft or coordination modes")
    pins = _strict_request(args, parser, enabled=True)
    if pins is None:
        parser.error("readiness report requires reviewed inputs")
    ci = _ci_request(args, parser, strict=True)
    try:
        result = observe_plan_readiness(args.file[0], *pins, ci_proof=ci, change_repository=change_repository)
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(_compact_json(result))
    return 0 if result["status"] == "observed" else 4
