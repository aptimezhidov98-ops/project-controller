"""Check an independently reviewed CI attestation against a pinned local result."""

import hashlib
import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Literal, TypedDict

from .change_set_result import ChangeSetIdentity
from .git_change_inventory import LocalGit
from .github import GitHubError, is_literal_branch_ref, validate_repository
from .json_input import decode_local_json
from .local_file import (
    EvidenceReader,
    LocalFileError,
    read_local_bytes,
    validate_local_path,
)
from .quality import MAX_SOURCE_BYTES
from .task_plan import (
    MAX_BYTES,
    MAX_DEPTH,
    MAX_TASKS,
    is_input_revision,
    is_task_id,
    is_tree_sha,
)

CIStatus = Literal["stop", "recheck", "no_local_veto"]
CIDocumentIssue = Literal["unavailable", "pin_mismatch", "invalid_document", "surplus_task_ids"]
_INPUTS = {"ci_repository", "ci_branch", "ci_policy"}
_FIELDS = {"repository", "branch", "commit", "tree", "policy", "input_revision",
           "assignment_id", "artifact_sha256", "checks"}
_CONCLUSIONS = {"success", "failure", "pending", "unknown"}


class CIEvidence(TypedDict):
    repository: str
    branch: str
    commit: str
    tree: str
    policy: str
    input_revision: str
    assignment_id: str
    artifact_sha256: str
    checks: dict[str, str]


@dataclass(frozen=True)
class CIProof:
    path: str
    pin: str
    repository_path: str


@dataclass(frozen=True)
class ReviewedCI:
    repository_path: str
    tasks: dict[str, object]
    root_check: Callable[[], None] | None = None

    @cached_property
    def repository(self) -> LocalGit:
        return LocalGit(self.repository_path, root_check=self.root_check)

    def evaluate(self, task: dict, row: dict, label: str | None) -> tuple[CIStatus, str]:
        return self._evaluate(task, row, lambda proof: self._verify_tree(proof, task, label))

    def evaluate_change_set(self, task: dict, row: dict, identity: ChangeSetIdentity) -> tuple[CIStatus, str]:
        def verify(proof: CIEvidence) -> None:
            validate_local_path(self.repository_path)
            try:
                root = Path(self.repository_path).resolve(strict=True)
            except RuntimeError as error:
                raise ValueError("Unconfirmed CI repository.") from error
            if (root != identity.repository.root
                    or proof["commit"] != identity.result or proof["tree"] != identity.tree
                    or proof["artifact_sha256"] != identity.digest):
                raise ValueError("CI proof differs from the observed aggregate.")
        return self._evaluate(task, row, verify)

    def _evaluate(self, task: dict, row: dict,
                  verify: Callable[[CIEvidence], None]) -> tuple[CIStatus, str]:
        proof = self.tasks.get(task["id"])
        if proof is None:
            return "recheck", "mandatory_ci_unconfirmed"
        try:
            evidence = _parse_record(proof)
            _bind_record(evidence, task, row)
            verify(evidence)
        except (OSError, ValueError, GitHubError, subprocess.SubprocessError):
            return "recheck", "mandatory_ci_unconfirmed"
        statuses = evidence["checks"].values()
        if "failure" in statuses:
            return "stop", "mandatory_ci_failed"
        if all(status == "success" for status in statuses):
            return "no_local_veto", "mandatory_ci_verified"
        return "recheck", "mandatory_ci_unconfirmed"

    def _verify_tree(self, proof: CIEvidence, task: dict, label: str | None) -> None:
        if self.repository.tree(proof["commit"]) != proof["tree"]:
            raise ValueError("Commit tree does not match independently reviewed evidence.")
        if label is not None:
            blob = self.repository.regular_blob_at(proof["tree"], label)
            data = self.repository.blob(blob, MAX_SOURCE_BYTES)
            if hashlib.sha256(data).hexdigest() != task["result"]["artifact_sha256"]:
                raise ValueError("The reviewed file differs from the committed file.")


def requires_ci(task: dict) -> bool:
    return bool(_INPUTS & task["inputs"].keys())


def read_reviewed_ci(proof: CIProof | None, project: str,
                     known_tasks: set[str], *, reader: EvidenceReader | None = None,
                     root_check: Callable[[], None] | None = None) -> tuple[ReviewedCI | None, CIDocumentIssue | None]:
    """Document integrity is separate from the independently bound records of known tasks."""
    if proof is None:
        return None, None
    try:
        raw = (reader or read_local_bytes)(proof.path, MAX_BYTES, expected_sha256=proof.pin)
    except LocalFileError as error:
        if error.reason == "digest_mismatch":
            return None, "pin_mismatch"
        if error.reason in ("oversize_before_read", "overflow"):
            return None, "invalid_document"
        return None, "unavailable"
    except (OSError, ValueError):
        return None, "unavailable"
    try:
        tasks = _decode_ci_tasks(raw, project)
    except ValueError:
        return None, "invalid_document"
    issue: CIDocumentIssue | None = "surplus_task_ids" if tasks.keys() - known_tasks else None
    return ReviewedCI(proof.repository_path, {key: value for key, value in tasks.items() if key in known_tasks}, root_check), issue


def _decode_ci_tasks(raw: bytes, project: str) -> dict[str, object]:
    doc = decode_local_json(raw, max_depth=MAX_DEPTH)
    if not isinstance(doc, dict) or set(doc) != {"schema_version", "project", "tasks"}:
        raise ValueError("Invalid reviewed CI document.")
    tasks = doc["tasks"]
    if (type(doc["schema_version"]) is not int or doc["schema_version"] != 1
            or doc["project"] != project or not isinstance(tasks, dict)
            or len(tasks) > MAX_TASKS or not all(is_task_id(key) for key in tasks)):
        raise ValueError("Invalid reviewed CI document.")
    return tasks


def _valid_check_id(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable() and value == value.strip()


def ci_policy_digest(ids: Sequence[str]) -> str:
    """Canonical digest of exact declared required check IDs; not a CI observation."""
    if (not isinstance(ids, Sequence) or isinstance(ids, (str, bytes, bytearray)) or not 1 <= len(ids) <= 64
            or not all(_valid_check_id(key) for key in ids) or len(set(ids)) != len(ids)):
        raise ValueError("Invalid required CI check IDs.")
    policy = json.dumps(sorted(ids), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(policy.encode("ascii")).hexdigest()


def unknown_ci_request(task: dict, row: dict, identity: ChangeSetIdentity, ids: Sequence[str]) -> CIEvidence:
    """Bind the caller's exact check IDs to an observed result, without observing CI."""
    policy = ci_policy_digest(ids)
    inputs, result = task["inputs"], task["result"]
    proof = _parse_record({"repository": inputs.get("ci_repository"), "branch": inputs.get("ci_branch"),
                           "commit": identity.result, "tree": identity.tree, "policy": policy,
                           "input_revision": row["input_revision"], "assignment_id": result["assignment_id"],
                           "artifact_sha256": identity.digest, "checks": dict.fromkeys(sorted(ids), "unknown")})
    _bind_record(proof, task, row)
    return proof


def _valid_checks(value: object) -> bool:
    return (isinstance(value, dict) and 0 < len(value) <= 64
            and all(_valid_check_id(key) and isinstance(status, str) and status in _CONCLUSIONS
                    for key, status in value.items()))


def _parse_record(value: object) -> CIEvidence:
    if not isinstance(value, dict) or set(value) != _FIELDS or not _valid_checks(value["checks"]):
        raise ValueError("Invalid reviewed CI entry.")
    repository, branch = value["repository"], value["branch"]
    if (not isinstance(repository, str) or not isinstance(branch, str)
            or not is_literal_branch_ref(branch) or not is_tree_sha(value["commit"])
            or not is_tree_sha(value["tree"]) or not is_input_revision(value["policy"])
            or not is_input_revision(value["input_revision"]) or not is_task_id(value["assignment_id"])
            or not is_input_revision(value["artifact_sha256"])):
        raise ValueError("Invalid CI identity.")
    validate_repository(repository)
    return CIEvidence(repository=repository, branch=branch, commit=value["commit"], tree=value["tree"],
                      policy=value["policy"], input_revision=value["input_revision"], assignment_id=value["assignment_id"],
                      artifact_sha256=value["artifact_sha256"], checks=value["checks"])


def _bind_record(proof: CIEvidence, task: dict, row: dict) -> None:
    inputs = task["inputs"]
    for field in ("repository", "branch", "policy"):
        if proof[field] != inputs.get("ci_" + field):
            raise ValueError("Mismatched CI target or policy.")
    if ci_policy_digest(tuple(proof["checks"])) != proof["policy"]:
        raise ValueError("CI proof does not cover the expected check set.")
    expected_reference = f'https://github.com/{proof["repository"]}/commit/{proof["commit"]}'
    result = task.get("result")
    if (result is None or row["result_status"] != "applicable"
            or proof["input_revision"] != row["input_revision"]
            or result["tree"] != proof["tree"] or result.get("reference") != expected_reference
            or result["assignment_id"] != proof["assignment_id"]
            or result["artifact_sha256"] != proof["artifact_sha256"]):
        raise ValueError("CI proof belongs to a different result.")
