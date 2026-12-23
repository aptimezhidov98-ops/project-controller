"""Compose separately pinned local file checks for one exact pair of commits.

The inventory, not the supplied manifests, defines what must be accounted for.
A declaration selects evidence to recheck; it never supplies a trusted verdict.
"""

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from typing import TypedDict

from .admission import decode_quality_manifest
from .file_evidence_inventory import (
    CommitPair,
    Coverage,
    FileEvidenceInventory,
    ReviewedFilePlan,
)
from .git_change_inventory import ChangedPath, LocalGit, exact_oid
from .local_file import read_local_bytes
from .task_plan import MAX_BYTES, MAX_TASKS, is_input_revision

_MAX_PARTS = 8
_MAX_PART_BYTES = 512 * 1024
_MAX_OUTPUT = 192 * 1024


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


def _load_parts(request: _Request, changed_paths: set[str], pair: CommitPair) -> FileEvidenceInventory:
    plan = ReviewedFilePlan(request.plan, request.plan_pin)
    result = FileEvidenceInventory(plan, changed_paths)
    pins = [pin for _, pin in request.parts]
    if len(set(pins)) != len(pins):
        result.issues.add("duplicate_part")
    remaining, entries = _MAX_PART_BYTES, 0
    for path, pin in sorted(request.parts, key=lambda part: part[1]):
        data = read_local_bytes(path, min(MAX_BYTES, remaining), expected_sha256=pin)
        remaining -= len(data)
        checks = decode_quality_manifest(data, plan.project)
        entries += len(checks)
        if entries > MAX_TASKS:
            raise ValueError("Invalid quality part task set.")
        result.add_manifest(checks, pin)
    result.include_missing(pair)
    return result


class _Observation(TypedDict):
    path: str
    status: str
    coverage: Coverage
    reason: str
    part_sha256: list[str]


def _observe(repository: LocalGit, change: ChangedPath, tree: str, pair: CommitPair,
             parts: FileEvidenceInventory) -> _Observation:
    observation = parts.observe(repository, change, tree, pair, allow_tree_review=False)
    return {"path": change.path, "status": change.status, "coverage": observation.coverage,
            "reason": observation.reason, "part_sha256": parts.part_pins(change.path)}


def _summary(counts: Counter[Coverage], issues: set[str]) -> tuple[str, int]:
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
    pair = CommitPair(request.base, request.result)
    parts = _load_parts(request, paths, pair)
    rows = [_observe(repository, change, tree, pair, parts) for change in changes]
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
