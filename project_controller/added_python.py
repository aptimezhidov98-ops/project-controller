"""Observe one pinned forbidden-import rule on a file absent from the base tree."""

import argparse
import hashlib
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, NoReturn, TypedDict

from .file_evidence_inventory import CommitPair, ReviewedFilePlan
from .git_change_inventory import (
    ChangedPath,
    LocalChangeSet,
    LocalGit,
    exact_oid,
    git_blob_digest,
)
from .handoff import looks_sensitive
from .import_rule import evaluate_import_rule
from .local_file import validate_local_path
from .manual_draft import compact_json
from .quality import MAX_SOURCE_BYTES, read_quality_rule
from .quality_report import is_source_label
from .source_paths import bounded_label, permitted_manifest_path
from .task_plan import is_input_revision, is_task_id

_MAX_LINES = 32


@dataclass(frozen=True)
class AddedRuleSelection:
    task: str
    input_revision: str
    label: str
    policy: str
    policy_sha256: str

    def __post_init__(self) -> None:
        if not (is_source_label(self.label) and permitted_manifest_path(self.label)
                and is_task_id(self.task) and not looks_sensitive(self.task)
                and is_input_revision(self.input_revision) and is_input_revision(self.policy_sha256)):
            raise ValueError("Invalid selected file or input pins.")
        _local_path(self.policy)


def _local_path(path: str) -> None:
    if not bounded_label(path, 4096):
        raise ValueError("Invalid local path.")
    validate_local_path(path)


@dataclass(frozen=True)
class _Request:
    repository: str
    pair: CommitPair
    plan: str
    reviewed_plan_sha256: str
    selection: AddedRuleSelection


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error("Invalid observe-added-python arguments; see --help.")


def _arguments(argv: list[str]) -> _Request:
    parser = _Parser(prog="project_controller observe-added-python", allow_abbrev=False,
                     description="Observe one static rule for one new file between pinned local commits.")
    for key in ("repository", "base", "result", "plan", "reviewed-plan-sha256", "task",
                "input-revision", "label", "policy", "policy-sha256"):
        parser.add_argument("--"+key, required=True, action="append")
    args = vars(parser.parse_args(argv))
    if any(len(value) != 1 for value in args.values()):
        parser.error("ambiguous argument")
    values = {key: items[0] for key, items in args.items()}
    if not (exact_oid(values["base"]) and exact_oid(values["result"]) and is_input_revision(values["reviewed_plan_sha256"])):
        parser.error("invalid pin")
    try:
        _local_path(values["repository"])
        _local_path(values["plan"])
        selection = AddedRuleSelection(*(values[k] for k in ("task", "input_revision", "label", "policy", "policy_sha256")))
    except ValueError:
        parser.error("invalid selection or local path")
    return _Request(values["repository"], CommitPair(values["base"], values["result"]), values["plan"],
                    values["reviewed_plan_sha256"], selection)


class _Unverified(ValueError):
    """Fixed local reason code, never source text or an external diagnostic."""


def _bound_result(req: AddedRuleSelection, plan: ReviewedFilePlan, pair: CommitPair) -> dict | None:
    row = plan.rows.get(req.task)
    if row is None or row["input_revision"] != req.input_revision:
        raise _Unverified("task_revision_unconfirmed")
    task = plan.tasks[req.task]
    inputs = task["inputs"]
    if task["scope"] != [req.label] or "quality_original" in inputs:
        raise _Unverified("new_file_scope_unconfirmed")
    if (inputs.get("review_base_commit"), inputs.get("review_result_commit"), inputs.get("quality_policy")) != (
            pair.base, pair.result, req.policy_sha256):
        raise _Unverified("task_pins_unconfirmed")
    if row["result_status"] not in ("applicable", "none") or row["issues"]:
        raise _Unverified("task_record_unconfirmed")
    return task.get("result")


def _new_entry(changes: list[ChangedPath], label: str) -> ChangedPath:
    # --no-renames represents a move as D + A. No guess about similarity,
    # even when the deleted or type-changed entry has an unrelated name.
    if any(change.status in ("deleted", "type_changed") for change in changes):
        raise _Unverified("possible_move")
    change = next((entry for entry in changes if entry.path == label), None)
    if change is None or change.status != "added" or change.result_mode not in ("100644", "100755"):
        raise _Unverified("not_new_regular_file")
    return change


class _Evidence(TypedDict):
    task: str
    input_revision: str
    file: str
    reviewed_plan_sha256: str
    policy_sha256: str
    base_commit: str
    base_tree: str
    base_state: str
    result_commit: str
    result_tree: str
    result_blob: str
    result_sha256: str


def _candidate(req: AddedRuleSelection, recorded: dict | None, diff: LocalChangeSet,
               pair: CommitPair, plan_pin: str) -> tuple[bytes, _Evidence]:
    if (diff.base_commit, diff.result_commit) != (pair.base, pair.result):
        raise _Unverified("task_pins_unconfirmed")
    repository, base_tree, tree = diff.repository, diff.base_tree, diff.tree
    change = _new_entry(diff.changes, req.label)
    if not repository.path_absent(base_tree, req.label):
        raise _Unverified("base_absence_unconfirmed")
    if recorded is not None and recorded["tree"] != tree:
        raise _Unverified("recorded_result_mismatch")
    blob = repository.regular_blob_at(tree, req.label, expected_mode=change.result_mode)
    if blob != change.result_blob:
        raise _Unverified("result_blob_unconfirmed")
    data = repository.blob(blob, MAX_SOURCE_BYTES)
    if len(data) > MAX_SOURCE_BYTES or git_blob_digest(data).hex() != blob:
        raise _Unverified("result_blob_unconfirmed")
    digest = hashlib.sha256(data).hexdigest()
    if recorded is not None and recorded["artifact_sha256"] != digest:
        raise _Unverified("recorded_result_mismatch")
    return data, {"task": req.task, "input_revision": req.input_revision, "file": req.label,
                  "reviewed_plan_sha256": plan_pin, "policy_sha256": req.policy_sha256,
                  "base_commit": pair.base, "base_tree": base_tree, "base_state": "absent",
                  "result_commit": pair.result, "result_tree": tree, "result_blob": blob, "result_sha256": digest}


_Status = Literal["violation_observed", "clear_for_rule_only", "unverified"]


class AddedRuleObservation(TypedDict):
    schema_version: int
    kind: str
    status: _Status
    reason: str
    evidence: _Evidence | None
    lines: list[int]
    omitted_lines: int
    issues: list[str]
    review: str
    acceptance: str
    authorization: str


def _unverified_observation() -> AddedRuleObservation:
    return {"schema_version": 1, "kind": "new_file_forbidden_import_observation",
            "status": "unverified", "reason": "local_inputs_unconfirmed", "evidence": None,
            "lines": [], "omitted_lines": 0, "issues": [], "review": "not_evaluated",
            "acceptance": "not_evaluated", "authorization": "not_evaluated"}


def observe_added_file(req: AddedRuleSelection, plan: ReviewedFilePlan, pair: CommitPair,
                       get_changes: Callable[[], LocalChangeSet]) -> AddedRuleObservation:
    """Check selected inputs before asking for the local Git observation; never execute the candidate."""
    report = _unverified_observation()
    try:
        recorded = _bound_result(req, plan, pair)
        rule = read_quality_rule(req.policy, req.policy_sha256)
        data, evidence = _candidate(req, recorded, get_changes(), pair, plan.pin)
        hits, issues = evaluate_import_rule(rule, data, req.label)
    except _Unverified as error:
        report["reason"] = str(error)
        return report
    except (OSError, ValueError, subprocess.SubprocessError):
        return report
    locations = sorted(hits)
    report["evidence"], report["issues"] = evidence, sorted(issues)
    report["lines"], report["omitted_lines"] = locations[:_MAX_LINES], max(0, len(locations)-_MAX_LINES)
    if hits:
        report["status"], report["reason"] = "violation_observed", "forbidden_import"
    elif issues:
        report["reason"] = "rule_unconfirmed"
    else:
        report["status"], report["reason"] = "clear_for_rule_only", "no_observed_forbidden_import"
    return report


def observe_added_python_command(argv: list[str]) -> int:
    req = _arguments(argv)
    try:
        plan = ReviewedFilePlan(req.plan, req.reviewed_plan_sha256)
        report = observe_added_file(req.selection, plan, req.pair,
                                    lambda: LocalChangeSet.read(LocalGit(req.repository), req.pair.base, req.pair.result))
    except (OSError, ValueError):
        report = _unverified_observation()
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(compact_json(report))
    return {"clear_for_rule_only": 0, "violation_observed": 3, "unverified": 4}[report["status"]]
