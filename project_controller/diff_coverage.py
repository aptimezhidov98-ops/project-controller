"""Report local Git change coverage without accepting or executing a result."""

import argparse
import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass
from typing import TypedDict

from .admission import CheckFiles, read_quality_manifest
from .gate import FileGateEvidence, evaluate_file_gate
from .git_change_inventory import ChangedPath, InventoryError, LocalGit, exact_oid
from .quality import MAX_SOURCE_BYTES
from .task_plan import inspect_plan, is_input_revision, read_snapshot

_MAX_REPORT_BYTES = 192 * 1024
_EVIDENCE_FLAGS = ("reviewed-plan", "reviewed-plan-sha256", "required-quality", "required-quality-sha256")


class ChangeReport(TypedDict):
    path: str
    status: str
    coverage: str
    reason: str


@dataclass(frozen=True)
class ScopedProof:
    task: dict[str, object]
    row: dict[str, object]
    files: CheckFiles


def _proofs(path: str, pin: str, manifest: str, manifest_pin: str) -> dict[str, list[ScopedProof]]:
    plan = read_snapshot(path, expected_sha256=pin)
    tasks = {item["id"]: item for item in plan["tasks"]}
    checks = read_quality_manifest(manifest, manifest_pin, plan["project"])
    if checks.keys() - tasks.keys():
        raise ValueError("Quality manifest contains an unknown task.")
    rows = {item["id"]: item for item in inspect_plan(plan)["tasks"]}
    by_path: dict[str, list[ScopedProof]] = {}
    for task_id, files in checks.items():
        if files is not None:
            by_path.setdefault(files["label"], []).append(ScopedProof(tasks[task_id], rows[task_id], files))
    return by_path


def _blob_sha(repository: LocalGit, oid: str) -> str:
    return hashlib.sha256(repository.blob(oid, MAX_SOURCE_BYTES)).hexdigest()


def _verify_candidate(repository: LocalGit, change: ChangedPath, tree: str, proof: ScopedProof) -> str:
    task, row, files = proof.task, proof.row, proof.files
    result, inputs = task.get("result"), task.get("inputs")
    task_id, revision = task.get("id"), row.get("input_revision")
    if (not isinstance(task_id, str) or not isinstance(revision, str)
            or not isinstance(result, dict) or not isinstance(inputs, dict)
            or result.get("tree") != tree or row.get("stage") != "accepted"):
        return "review_not_current"
    original_pin = _blob_sha(repository, change.base_blob)
    candidate_pin = _blob_sha(repository, change.result_blob)
    if (inputs.get("quality_original") != original_pin
            or result.get("artifact_sha256") != candidate_pin):
        return "git_blob_mismatch"
    evidence = FileGateEvidence(task_id, revision, change.path, files["policy"], files["original"],
                                files["candidate"], candidate_pin, tree)
    _, _, verdict = evaluate_file_gate(task, row, evidence)
    return verdict if verdict in ("verified_for_scope", "blocked") else "quality_not_verified"


def _coverage_reason(repository: LocalGit, change: ChangedPath, tree: str,
                     options: list[ScopedProof]) -> str:
    if not change.supports_file_review:
        return "change_outside_single_file_gate"
    if not options:
        return "missing_file_evidence"
    if len(options) != 1:
        return "ambiguous_file_evidence"
    try:
        return _verify_candidate(repository, change, tree, options[0])
    except (OSError, ValueError, subprocess.SubprocessError, TimeoutError):
        return "file_evidence_unavailable"


def _report_change(repository: LocalGit, change: ChangedPath, tree: str,
                   proofs: dict[str, list[ScopedProof]]) -> ChangeReport:
    reason = _coverage_reason(repository, change, tree, proofs.get(change.path, []))
    coverage = "verified_for_scope" if reason == "verified_for_scope" else "unverified"
    return {"path": change.path, "status": change.status, "coverage": coverage, "reason": reason}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="project_controller diff-coverage", allow_abbrev=False,
                                     description="List coverage of exact local Git changes without acceptance.")
    for name in ("repository", "base", "result"):
        parser.add_argument("--" + name, required=True, action="append")
    for flag in _EVIDENCE_FLAGS:
        parser.add_argument("--" + flag, action="append")
    return parser


def _arguments(parser: argparse.ArgumentParser, argv: list[str]) -> tuple[str, str, str, list[str]]:
    args = parser.parse_args(argv)
    required: list[list[str]] = [args.repository, args.base, args.result]
    optional = [getattr(args, key.replace("-", "_")) for key in _EVIDENCE_FLAGS]
    if any(len(value) != 1 for value in required):
        parser.error("Provide exactly one repository and pair of commit IDs.")
    base, result = args.base[0], args.result[0]
    if not exact_oid(base) or not exact_oid(result):
        parser.error("Provide full lowercase Git commit IDs.")
    evidence: list[str] = []
    if any(value is not None for value in optional):
        if any(value is None or len(value) != 1 for value in optional):
            parser.error("Provide both evidence files with their exact SHA-256 pins.")
        evidence = [value[0] for value in optional]
        if not is_input_revision(evidence[1]) or not is_input_revision(evidence[3]):
            parser.error("Provide exact evidence SHA-256 pins.")
    return args.repository[0], base, result, evidence


def diff_coverage_command(argv: list[str]) -> int:
    path, base, result, evidence = _arguments(_parser(), argv)
    try:
        repository = LocalGit(path)
        base_tree, result_tree = repository.tree(base), repository.tree(result)
        changes = repository.changes(base_tree, result_tree)
        proofs = _proofs(*evidence) if evidence else {}
        report = {"schema_version": 1, "base_commit": base, "result_commit": result,
                  "base_tree": base_tree, "result_tree": result_tree,
                  "changes": [_report_change(repository, change, result_tree, proofs) for change in changes],
                  "acceptance": "not_evaluated", "authorization": "not_evaluated"}
        encoded = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
        if len(encoded) + 1 > _MAX_REPORT_BYTES:
            raise InventoryError("Local coverage report exceeds its output limit.")
    except InventoryError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError, TimeoutError):
        print("project-controller: Incomplete local change inventory or invalid pinned evidence.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(encoded)
    return 0
