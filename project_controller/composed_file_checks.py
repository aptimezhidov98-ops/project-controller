"""Compose separately pinned local file checks for one exact pair of commits.

The inventory, not the supplied manifests, defines what must be accounted for.
A declaration selects evidence to recheck; it never supplies a trusted verdict.
"""

import argparse
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Literal, TypedDict

from .admission import decode_quality_manifest, requires_quality
from .git_change_inventory import ChangedPath, LocalGit, exact_oid
from .local_file import read_local_bytes
from .quality_report import is_source_label
from .scoped_file_check import ScopedProof, check_scoped_file
from .task_plan import (
    MAX_BYTES,
    MAX_TASKS,
    inspect_plan,
    is_input_revision,
    read_snapshot,
)

_MAX_PARTS = 8
_MAX_PART_BYTES = 512 * 1024
_MAX_OUTPUT = 192 * 1024
_State = Literal["blocked", "unverified", "verified_for_scope"]


@dataclass(frozen=True)
class _Request:
    repository: str
    base: str
    result: str
    plan: str
    plan_pin: str
    parts: tuple[tuple[str, str], ...]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        super().error("Use one commit pair, one pinned plan and 1 to 8 pinned quality parts without other modes.")


def _parse(argv: list[str]) -> _Request:
    parser = _Parser(prog="project_controller diff-coverage", allow_abbrev=False,
                     description="Recheck local file evidence parts for one exact commit pair; not acceptance.")
    for name in ("repository", "base", "result", "reviewed-plan", "reviewed-plan-sha256"):
        parser.add_argument("--" + name, action="append", required=True)
    parser.add_argument("--compose-file-checks", action="count", required=True)
    parser.add_argument("--part-quality", action="append", nargs=2, metavar=("MANIFEST", "PIN"), required=True)
    args = parser.parse_args(argv)
    single = (args.repository, args.base, args.result, args.reviewed_plan, args.reviewed_plan_sha256)
    if args.compose_file_checks != 1 or any(len(values) != 1 for values in single):
        parser.error("ambiguous request")
    repository, base, result, plan, plan_pin = (values[0] for values in single)
    parts = tuple((path, pin) for path, pin in args.part_quality)
    if not (1 <= len(parts) <= _MAX_PARTS and exact_oid(base) and exact_oid(result)):
        parser.error("invalid request")
    if not is_input_revision(plan_pin) or any(not is_input_revision(pin) for _, pin in parts):
        parser.error("invalid pin")
    return _Request(repository, base, result, plan, plan_pin, parts)


@dataclass(frozen=True)
class _Declaration:
    task_id: str
    proof: ScopedProof | None
    part_pin: str | None


@dataclass
class _Parts:
    changed_paths: set[str]
    by_path: dict[str, list[_Declaration]]
    task_counts: Counter[str]
    issues: set[str]


def _load_parts(request: _Request, changed_paths: set[str]) -> _Parts:
    plan = read_snapshot(request.plan, expected_sha256=request.plan_pin)
    rows = {row["id"]: row for row in inspect_plan(plan)["tasks"]}
    tasks = {task["id"]: task for task in plan["tasks"]}
    result = _Parts(changed_paths, defaultdict(list), Counter(), set())
    pins = [pin for _, pin in request.parts]
    if len(set(pins)) != len(pins):
        result.issues.add("duplicate_part")
    remaining, entries = _MAX_PART_BYTES, 0
    for path, pin in sorted(request.parts, key=lambda part: part[1]):
        data = read_local_bytes(path, min(MAX_BYTES, remaining), expected_sha256=pin)
        remaining -= len(data)
        checks = decode_quality_manifest(data, plan["project"])
        entries += len(checks)
        if entries > MAX_TASKS or checks.keys() - tasks.keys():
            raise ValueError("Invalid quality part task set.")
        for task_id, files in checks.items():
            task = tasks[task_id]
            proof = ScopedProof(task, rows[task_id], files) if files is not None else None
            _index_declaration(result, task["scope"], _Declaration(task_id, proof, pin))
    _include_missing_checks(result, tasks, request)
    return result


def _include_missing_checks(parts: _Parts, tasks: dict, request: _Request) -> None:
    """Never improve coverage by omitting a required task for this comparison."""
    for key, task in tasks.items():
        if key not in parts.task_counts and requires_quality(task) and _bound(task["inputs"], request):
            if _index_pending(parts, task["scope"], _Declaration(key, None, None)):
                parts.issues.add("missing_task_declaration")


def _index_pending(parts: _Parts, scope: list[str], declaration: _Declaration) -> bool:
    # No proof: preserve the obstacle on every known affected path. An unknown
    # scope can't identify a row, but also cannot certify overall completeness.
    unmappable = not scope or not all(is_source_label(label) for label in scope)
    if unmappable:
        parts.issues.add("unmappable_mandatory_scope")
    affected = parts.changed_paths.intersection(scope)
    if affected and len(scope) != 1:
        parts.issues.add("file_scope_not_exact")
    for label in affected:
        parts.by_path[label].append(declaration)
    return bool(affected) or unmappable


def _index_declaration(parts: _Parts, scope: list[str], declaration: _Declaration) -> None:
    task_id, proof = declaration.task_id, declaration.proof
    parts.task_counts[task_id] += 1
    if parts.task_counts[task_id] > 1:
        parts.issues.add("duplicate_task")
    if proof is None:
        _index_pending(parts, scope, declaration)
        return
    label = proof.files["label"]
    if scope != [label]:
        # A mislabelled file cannot establish a vote for either path.
        parts.issues.add("file_scope_not_exact")
        pending = _Declaration(task_id, None, declaration.part_pin)
        _index_pending(parts, [*scope, label], pending)
    elif label in parts.changed_paths:
        parts.by_path[label].append(declaration)
    elif not is_source_label(label):
        parts.issues.add("unmappable_mandatory_scope")


class _Observation(TypedDict):
    path: str
    status: str
    coverage: _State
    reason: str
    part_sha256: list[str]


def _bound(inputs: object, request: _Request) -> bool:
    return (isinstance(inputs, dict) and inputs.get("review_base_commit") == request.base
            and inputs.get("review_result_commit") == request.result)


def _evaluate(repository: LocalGit, change: ChangedPath, tree: str, declaration: _Declaration,
              request: _Request) -> tuple[_State, str]:
    proof = declaration.proof
    if proof is None:
        return "unverified", "missing_file_evidence"
    reason, checked = check_scoped_file(repository, change, tree, proof, assessing=True)
    if checked is None:
        return "unverified", reason
    # Reproduced on the actual blob pair under the pinned policy. Unlike a
    # recorded review decision, this direct observation does not migrate a vote.
    if checked.quality["verdict"] == "rejected":
        return "blocked", "forbidden_import"
    if not _bound(proof.task["inputs"], request):
        return "unverified", "commit_pair_not_bound"
    if checked.verdict == "blocked":
        return "blocked", "review_changes_requested"
    if checked.verdict == "verified_for_scope":
        return "verified_for_scope", "verified_for_scope"
    return "unverified", reason


def _observe(repository: LocalGit, change: ChangedPath, tree: str, request: _Request,
             parts: _Parts) -> _Observation:
    options = parts.by_path.get(change.path, [])
    overlap = len(options) > 1 or any(parts.task_counts[item.task_id] > 1 for item in options)
    if len(options) > 1:
        parts.issues.add("overlapping_path")
    row: _Observation = {"path": change.path, "status": change.status, "coverage": "unverified",
                         "reason": "missing_file_evidence",
                         "part_sha256": sorted({item.part_pin for item in options if item.part_pin is not None})}
    if not change.supports_file_review:
        row["reason"] = "change_outside_single_file_gate"
        return row
    observations = [_evaluate(repository, change, tree, item, request) for item in options]
    negatives = sorted(reason for state, reason in observations if state == "blocked")
    if negatives:
        row["coverage"], row["reason"] = "blocked", negatives[0]
    elif overlap:
        row["reason"] = "conflicting_file_declarations"
    elif observations:
        row["coverage"], row["reason"] = observations[0]
    return row


def _summary(counts: Counter[_State], issues: set[str]) -> tuple[str, int]:
    if counts["blocked"]:
        return "blocked", 3
    if not counts or issues or counts["unverified"]:
        return "partial", 4
    return "complete_for_scope", 0


def _compose(request: _Request) -> tuple[str, int]:
    repository = LocalGit(request.repository)
    base_tree, tree = repository.tree(request.base), repository.tree(request.result)
    changes = repository.changes(base_tree, tree)
    paths = {change.path for change in changes}
    parts = _load_parts(request, paths)
    rows = [_observe(repository, change, tree, request, parts) for change in changes]
    counts = Counter(row["coverage"] for row in rows)
    status, code = _summary(counts, parts.issues)
    report = {"schema_version": 1, "scope": "commit_bound_local_file_checks", "base_commit": request.base,
              "base_tree": base_tree, "result_commit": request.result, "result_tree": tree,
              "reviewed_plan_sha256": request.plan_pin, "part_sha256": sorted(pin for _, pin in request.parts),
              "status": status, "counts": {"total": len(rows), "verified_for_scope": counts["verified_for_scope"],
                                           "blocked": counts["blocked"], "unverified": counts["unverified"]},
              "changes": rows, "issues": sorted(parts.issues),
              "acceptance": "not_evaluated", "authorization": "not_evaluated"}
    encoded = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
    if len(encoded) + len(os.linesep) > _MAX_OUTPUT:
        raise ValueError("Local composition exceeds the output bound.")
    return encoded, code


def compose_command(argv: list[str]) -> int:
    """Opt-in local check composition; no writes, execution, or positive input reports."""
    request = _parse(argv)
    try:
        encoded, code = _compose(request)
    except (OSError, ValueError, subprocess.SubprocessError, TimeoutError):
        print("project-controller: Incomplete local inventory or invalid pinned file-check inputs.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(encoded)
    return code
