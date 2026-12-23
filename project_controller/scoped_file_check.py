"""Bind one local file gate to original and candidate Git blobs from a changed path."""

import hashlib
import subprocess
from dataclasses import dataclass

from .admission import CheckFiles
from .gate import FileGateEvidence, evaluate_file_gate
from .git_change_inventory import ChangedPath, LocalGit
from .quality import MAX_SOURCE_BYTES
from .quality_report import QualityReport
from .repair_draft import RepairReport, build_repair_draft


@dataclass(frozen=True)
class ScopedProof:
    task: dict[str, object]
    row: dict[str, object]
    files: CheckFiles


def _blob_sha(repository: LocalGit, oid: str) -> str:
    return hashlib.sha256(repository.blob(oid, MAX_SOURCE_BYTES)).hexdigest()


@dataclass(frozen=True)
class ScopedCheck:
    proof: ScopedProof
    evidence: FileGateEvidence
    quality: QualityReport
    review_status: str
    verdict: str

    def repair(self, plan_pin: str) -> RepairReport:
        return build_repair_draft(self.proof.task, self.proof.row, {
            "file": self.evidence.label, "tree": self.evidence.tree,
            "reviewed_plan_sha256": plan_pin, "quality": self.quality,
        })


def _verify_candidate(repository: LocalGit, change: ChangedPath, tree: str, proof: ScopedProof,
                      *, assessing: bool) -> tuple[str, ScopedCheck | None]:
    task, row, files = proof.task, proof.row, proof.files
    result, inputs = task.get("result"), task.get("inputs")
    task_id, revision = task.get("id"), row.get("input_revision")
    if (not isinstance(task_id, str) or not isinstance(revision, str)
            or not isinstance(result, dict) or not isinstance(inputs, dict)
            or result.get("tree") != tree or row.get("result_status") != "applicable"):
        return "review_not_current", None
    if not assessing and row.get("stage") != "accepted":
        return "review_not_current", None
    if assessing and task.get("scope") != [change.path]:
        return "file_scope_not_exact", None
    original_pin = _blob_sha(repository, change.base_blob)
    candidate_pin = _blob_sha(repository, change.result_blob)
    if (inputs.get("quality_original") != original_pin
            or result.get("artifact_sha256") != candidate_pin):
        return "git_blob_mismatch", None
    evidence = FileGateEvidence(task_id, revision, change.path, files["policy"], files["original"],
                                files["candidate"], candidate_pin, tree)
    quality, review, verdict = evaluate_file_gate(task, row, evidence)
    reason = verdict if verdict in ("verified_for_scope", "blocked") else "quality_not_verified"
    return reason, ScopedCheck(proof, evidence, quality, review, verdict)


def check_scoped_file(repository: LocalGit, change: ChangedPath, tree: str, proof: ScopedProof,
                      *, assessing: bool) -> tuple[str, ScopedCheck | None]:
    """Only supported regular-file edits may be evaluated; unavailable evidence never passes."""
    if not change.supports_file_review:
        return "change_outside_single_file_gate", None
    try:
        return _verify_candidate(repository, change, tree, proof, assessing=assessing)
    except (OSError, ValueError, subprocess.SubprocessError, TimeoutError):
        return "file_evidence_unavailable", None
