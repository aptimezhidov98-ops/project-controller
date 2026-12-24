"""Combine one local import check with a pinned review of the same file."""

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass

from .local_file import EvidenceReader
from .quality import (
    QualityError,
    _check_files,
    _parse_file_args,
    _quality_pins,
    _trusted_task,
    _validate_file_args,
)
from .quality_report import QualityReport
from .repair_draft import (
    PREVIOUS_REPAIR_OPTIONS,
    PreviousRepair,
    build_repair_draft,
    compare_pinned_repair,
    previous_repair_request,
)
from .task_plan import (
    PlanError,
    coordination_advice,
    is_input_revision,
    is_tree_sha,
    read_snapshot,
)


@dataclass(frozen=True)
class FileGateEvidence:
    """Identity and local paths for checking the exact result in an inspected plan."""

    task: str
    input_revision: str
    label: str
    policy: str
    original: str
    candidate: str
    candidate_sha256: str
    tree: str


def _review_status(task, row, args):
    # Plan v1 does not name a reviewed file. Only a singleton scope binds the
    # result to an unambiguous logical file, not just to matching bytes.
    if task["scope"] != [args.label] or row["stage"] not in ("accepted", "changes_requested", "reviewed"):
        return "unverified"
    result = task["result"]
    if result["artifact_sha256"] != args.candidate_sha256 or result["tree"] != args.tree:
        return "unverified"
    return row["stage"]


def _dependent_tasks(plan, task_id):
    dependents = defaultdict(list)
    for task in plan["tasks"]:
        for dependency in task["depends_on"]:
            dependents[dependency].append(task["id"])
    found, pending = {task_id}, [task_id]
    while pending:
        for dependent in dependents[pending.pop()]:
            if dependent not in found:
                found.add(dependent)
                pending.append(dependent)
    return sorted(found - {task_id})


def scoped_review_verdict(rule_verdict: str, review: str) -> str:
    """Fold an independently observed scoped rule verdict and matching review."""
    if rule_verdict == "rejected" or review == "changes_requested":
        return "blocked"
    if rule_verdict == "clear" and review == "accepted":
        return "verified_for_scope"
    return "unverified"


def evaluate_file_gate(task: dict[str, object], row: dict[str, object],
                       evidence: FileGateEvidence, *, reader: EvidenceReader | None = None) -> tuple[QualityReport, str, str]:
    """Evaluate one scoped file against a task from the same inspected snapshot."""
    _validate_file_args(evidence)
    if (task["id"] != evidence.task or evidence.input_revision != row["input_revision"]
            or not isinstance(task["scope"], list) or evidence.label not in task["scope"]
            or not is_tree_sha(evidence.tree)):
        raise QualityError("File evidence does not match the inspected task.")
    quality = _check_files(evidence, *_quality_pins(task), reader=reader)
    review = _review_status(task, row, evidence)
    return quality, review, scoped_review_verdict(quality["verdict"], review)


def _gate_report(args, previous: PreviousRepair | None = None):
    _validate_file_args(args)
    if not is_input_revision(args.reviewed_plan_sha256) or not is_tree_sha(args.tree):
        raise QualityError("Invalid reviewed plan SHA-256 pin or tree SHA.")
    plan = read_snapshot(args.plan, expected_sha256=args.reviewed_plan_sha256)
    task, row, plan_report = _trusted_task(plan, args.task, args.input_revision, args.label)
    evidence = FileGateEvidence(args.task, args.input_revision, args.label, args.policy,
                                args.original, args.candidate, args.candidate_sha256, args.tree)
    quality, review, verdict = evaluate_file_gate(task, row, evidence)
    report = {"schema_version": 1, "task": args.task, "input_revision": args.input_revision,
              "file": args.label, "tree": args.tree, "reviewed_plan_sha256": args.reviewed_plan_sha256,
              "quality": quality, "review_status": review, "verdict": verdict,
              "acceptance": "not_evaluated"}
    if args.draft_fix:
        repair = build_repair_draft(task, row, report)
        report["repair_draft"] = repair
        if previous is not None:
            report["repair_progress"] = compare_pinned_repair(repair, previous)
    if args.with_dependents or args.with_coordination:
        status = {"blocked": "stop", "unverified": "recheck", "verified_for_scope": "no_local_veto"}[verdict]
        scope = "evaluated_task_only"
        dependents = []
        if status != "no_local_veto" or args.with_coordination:
            dependents = _dependent_tasks(plan, args.task)
        if args.with_dependents:
            report["dependency_impact"] = {
                "scope": scope, "status": status,
                "affected_task_ids": dependents if status != "no_local_veto" else [],
            }
        if args.with_coordination:
            impact_ids = {args.task, *dependents}
            report["coordination"] = {"scope": scope, "tasks": [
                {"id": plan_row["id"], **coordination_advice(plan_row),
                 "quality_impact": status if plan_row["id"] in impact_ids else "not_evaluated"}
                for plan_row in plan_report["tasks"]
            ]}
    return report


def gate_command(argv):
    args = _parse_file_args(
        argv, "gate", "Check one pinned Python file and its exact local review.",
        ("reviewed-plan-sha256", "tree"),
        flags=(("with-dependents", "show downstream impact for this evaluated task only"),
               ("with-coordination", argparse.SUPPRESS), ("draft-fix", argparse.SUPPRESS)),
        optional_options=PREVIOUS_REPAIR_OPTIONS,
    )
    if args.draft_fix and (args.with_dependents or args.with_coordination):
        print("project-controller: A correction draft cannot be combined with coordination reports.", file=sys.stderr)
        return 2
    try:
        previous = previous_repair_request(getattr(args, "previous_repair", None),
                                           getattr(args, "previous_repair_sha256", None), enabled=args.draft_fix)
    except ValueError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 2
    try:
        report = _gate_report(args, previous)
    except (PlanError, QualityError) as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local gate input.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(json.dumps(report, indent=2))
    return {"verified_for_scope": 0, "blocked": 3, "unverified": 4}[report["verdict"]]
