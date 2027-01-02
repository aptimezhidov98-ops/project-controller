"""One bounded observation of a whole regular-Python change, never a new acceptance."""

import hashlib
import json
import subprocess
from dataclasses import dataclass
from time import monotonic
from typing import Literal, TypedDict

from .gate import scoped_review_verdict
from .git_change_inventory import (
    ChangedPath,
    LocalChangeSet,
    LocalGit,
    exact_oid,
    git_blob_digest,
)
from .handoff import looks_sensitive
from .import_rule import OriginalIssue, Rule, original_applicability_issues
from .local_file import EvidenceReader
from .python_compilation import (
    CompilationEvidence,
    current_compiler_target,
    valid_compiler_target,
)
from .quality import (
    MAX_SOURCE_BYTES,
    evaluate_observed_compiled_change,
    evaluate_observed_import_change,
    read_quality_rule,
)
from .quality_manifest import (
    COMPILED_CHANGE_SET_MODE,
    ChangeSetFiles,
    is_change_set_mode,
    valid_labels,
)
from .task_plan import is_input_revision

Status = Literal["stop", "recheck", "no_local_veto"]
Outcome = tuple[Status, str]
_MAX_LINES = 32
_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


class _CompilerPin(TypedDict, total=False):
    quality_python: str


class ChangeSetRule(_CompilerPin):
    kind: str
    files: list[str]
    base_commit: str
    base_tree: str
    policy_sha256: str
    rule: str
    module: str


@dataclass(frozen=True)
class ChangeSetPreparation:
    rule: ChangeSetRule
    original_issues: tuple[OriginalIssue, ...]
    compiler_confirmed: bool = True


@dataclass(frozen=True)
class ChangeSetRequest:
    task: str
    revision: str
    scope: tuple[str, ...]
    base: str
    policy_sha: str
    mode: str
    quality_python: str | None

    @classmethod
    def from_task(cls, task: dict, row: dict, files: ChangeSetFiles) -> "ChangeSetRequest":
        inputs = task["inputs"]
        base, policy = inputs.get("quality_base_commit"), inputs.get("quality_policy")
        revision = row["input_revision"]
        mode = inputs.get("quality_mode")
        target = inputs.get("quality_python") if mode == COMPILED_CHANGE_SET_MODE else None
        if (not is_change_set_mode(mode) or "quality_original" in inputs
                or (mode == COMPILED_CHANGE_SET_MODE and not valid_compiler_target(target))
                or not exact_oid(base) or not is_input_revision(policy) or not is_input_revision(revision)
                or not valid_labels(task["scope"], minimum=2) or looks_sensitive(task["id"])
                or not set(files.selected_files) <= set(task["scope"])):
            raise ValueError("Invalid change-set requirement.")
        return cls(task["id"], revision, tuple(sorted(task["scope"])), base, policy, mode, target)

    def rule(self, files: ChangeSetFiles, *, reader: EvidenceReader | None = None) -> Rule:
        rule = read_quality_rule(files.policy, self.policy_sha, reader=reader)
        if looks_sensitive(rule.id) or looks_sensitive(rule.module):
            raise ValueError("Unsupported policy label.")
        return rule


@dataclass(frozen=True)
class ChangeSetIdentity:
    repository: LocalGit
    base: str
    result: str
    base_tree: str
    tree: str
    digest: str


class _CompilationFields(TypedDict, total=False):
    import_verdict: str
    compilation: CompilationEvidence


class FileResult(_CompilationFields):
    file: str
    verdict: str
    reason: str
    lines: list[int]
    omitted: int
    original_sha256: str | None
    candidate_sha256: str | None
    issues: list[str]


def _unknown_file(request: ChangeSetRequest, label: str, reason: str) -> FileResult:
    result: FileResult = {"file": label, "verdict": "unverified", "reason": reason, "lines": [], "omitted": 0,
                          "original_sha256": None, "candidate_sha256": None, "issues": []}
    if request.quality_python is not None:
        result["import_verdict"] = "unverified"
        result["compilation"] = {"status": "unverified", "reason": reason}
    return result


@dataclass(frozen=True)
class ChangeSetObservation:
    identity: ChangeSetIdentity | None
    files: tuple[FileResult, ...]
    review: str
    reason: str
    policy_sha: str | None = None
    rule_id: str | None = None

    def outcome(self) -> Outcome:
        rule = "unverified"
        if any(row["verdict"] == "rejected" for row in self.files):
            rule = "rejected"
        elif self.identity is not None and self.files and all(row["verdict"] == "clear" for row in self.files):
            rule = "clear"
        verdict = scoped_review_verdict(rule, self.review)
        if verdict == "blocked":
            return "stop", "mandatory_check_blocked"
        if verdict == "verified_for_scope":
            return "no_local_veto", verdict
        return "recheck", "mandatory_check_unconfirmed"


def _checked_blob(blobs: dict[str, bytes | None], oid: str) -> bytes:
    data = blobs.get(oid)
    if data is None or len(data) > MAX_SOURCE_BYTES or git_blob_digest(data).hex() != oid:
        raise ValueError("Unconfirmed blob bytes.")
    return data


def prepare_change_set(task: dict, row: dict, files: ChangeSetFiles, repository: LocalGit, *,
                       reader: EvidenceReader | None = None) -> ChangeSetPreparation:
    request = ChangeSetRequest.from_task(task, row, files)
    rule = request.rule(files, reader=reader)
    tree = repository.tree(request.base)
    pins = repository.regular_blobs_at(tree, request.scope)
    blobs = repository.blobs(tuple(dict.fromkeys(pins.values())), MAX_SOURCE_BYTES)
    issues: list[OriginalIssue] = []
    for label in request.scope:
        data = _checked_blob(blobs, pins[label])
        issues.extend(original_applicability_issues(rule, data, label))
    if monotonic() >= repository.deadline:
        raise ValueError("Change-set deadline exceeded.")
    deferred: ChangeSetRule = {
        "kind": request.mode, "files": list(request.scope), "base_commit": request.base, "base_tree": tree,
        "policy_sha256": request.policy_sha, "rule": rule.id, "module": rule.module,
    }
    target = request.quality_python
    if target is not None:
        deferred["quality_python"] = target
    return ChangeSetPreparation(deferred, tuple(issues), target is None or current_compiler_target() == target)


def _verified_entries(inventory: LocalChangeSet, changes: dict[str, ChangedPath]) -> dict[str, ChangedPath]:
    if not changes:
        return {}
    repo = inventory.repository
    base = repo.regular_entries_at(inventory.base_tree, tuple(changes))
    result = repo.regular_entries_at(inventory.tree, tuple(changes))
    return {path: c for path, c in changes.items()
            if base.get(path) == (c.base_mode, c.base_blob) and result.get(path) == (c.result_mode, c.result_blob)}


def _selected_blobs(repository: LocalGit, verified: dict[str, ChangedPath],
                    selected: tuple[str, ...]) -> dict[str, bytes | None]:
    # Never retain bytes across assessments, even for a repeated commit or review.
    oids = tuple(dict.fromkeys(oid for path, change in verified.items() if path in selected
                               for oid in (change.base_blob, change.result_blob)))
    return repository.blobs(oids, MAX_SOURCE_BYTES) if oids else {}


def _identity(change_set: LocalChangeSet, scope: tuple[str, ...], confirmed: set[str]) -> ChangeSetIdentity | None:
    if set(scope) != confirmed or len(change_set.changes) != len(scope):
        return None
    entries = [[c.path, c.status, c.base_mode, c.result_mode, c.base_blob, c.result_blob]
               for c in sorted(change_set.changes, key=lambda c: c.path)]
    values = ["pc-change-set-v1", change_set.base_commit, change_set.result_commit, change_set.base_tree, change_set.tree, entries]
    digest = hashlib.sha256(json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
    return ChangeSetIdentity(change_set.repository, change_set.base_commit, change_set.result_commit,
                             change_set.base_tree, change_set.tree, digest)


def _combined_verdict(import_verdict: str, compilation: CompilationEvidence) -> str:
    if import_verdict == "rejected" or compilation["status"] == "failed":
        return "rejected"
    return "clear" if import_verdict == "clear" and compilation["status"] == "compiled" else "unverified"


def _observe_file(request: ChangeSetRequest, change: ChangedPath, rule: Rule, blobs: dict[str, bytes | None]) -> FileResult:
    compilation = None
    try:
        original, candidate = (_checked_blob(blobs, oid) for oid in (change.base_blob, change.result_blob))
        if request.quality_python is None:
            result = evaluate_observed_import_change(rule, task_id=request.task, input_revision=request.revision,
                                                     label=change.path, policy_sha=request.policy_sha,
                                                     original=original, candidate=candidate)
        else:
            result, compilation = evaluate_observed_compiled_change(
                rule, task_id=request.task, input_revision=request.revision, label=change.path,
                policy_sha=request.policy_sha, original=original, candidate=candidate, target=request.quality_python)
    except _ERRORS:
        return _unknown_file(request, change.path, "blob_unverified")
    lines = [finding["line"] for finding in result["findings"]]
    row: FileResult = {"file": change.path, "verdict": result["verdict"], "reason": "rule_observed",
                       "lines": lines[:_MAX_LINES], "omitted": max(0, len(lines) - _MAX_LINES),
                       "original_sha256": result["original_sha256"], "candidate_sha256": result["candidate_sha256"],
                       "issues": [f'{issue["side"]}:{issue["code"]}' for issue in result["issues"]]}
    if compilation is not None:
        row["import_verdict"], row["compilation"] = result["verdict"], compilation
        row["verdict"] = _combined_verdict(result["verdict"], compilation)
    return row


def _review(task: dict, row: dict, identity: ChangeSetIdentity | None) -> str:
    result = task.get("result")
    if (identity is None or result is None or row["result_status"] != "applicable"
            or result["artifact_sha256"] != identity.digest or result["tree"] != identity.tree):
        return "unverified"
    return row["stage"] if row["stage"] in ("reviewed", "changes_requested", "accepted") else "unverified"


def _independent_veto(request: ChangeSetRequest, rule: Rule, inventory: LocalChangeSet,
                      change: ChangedPath) -> FileResult:
    """A failed batch must neither hide another file's veto nor provide clearance."""
    repo = inventory.repository
    path = change.path
    try:
        if (repo.regular_blob_at(inventory.base_tree, path, expected_mode=change.base_mode) != change.base_blob
                or repo.regular_blob_at(inventory.tree, path, expected_mode=change.result_mode) != change.result_blob):
            return _unknown_file(request, path, "change_unverified")
        data: dict[str, bytes | None] = {oid: repo.blob(oid, MAX_SOURCE_BYTES) for oid in (change.base_blob, change.result_blob)}
        result = _observe_file(request, change, rule, data)
    except _ERRORS:
        return _unknown_file(request, path, "change_unverified")
    return result if result["verdict"] == "rejected" else _unknown_file(request, path, "blob_unverified")


def _files(request: ChangeSetRequest, declared: ChangeSetFiles, rule: Rule,
           inventory: LocalChangeSet) -> tuple[tuple[FileResult, ...], ChangeSetIdentity | None]:
    entries = {c.path: c for c in inventory.changes if c.path in request.scope and c.supports_file_review}
    identity = None
    try:
        entries = _verified_entries(inventory, entries)
        identity = _identity(inventory, request.scope, set(entries))
        blobs = _selected_blobs(inventory.repository, entries, declared.selected_files)
    except _ERRORS:
        # Path failure leaves no identity. Blob failure retains the tree identity alone.
        blobs = None
    results = []
    for label in request.scope:
        if label not in entries:
            result = _unknown_file(request, label, "change_unverified")
        elif label not in declared.selected_files:
            result = _unknown_file(request, label, "not_selected")
        elif blobs is None:
            result = _independent_veto(request, rule, inventory, entries[label])
        else:
            result = _observe_file(request, entries[label], rule, blobs)
        results.append(result)
    return tuple(results), identity


def observe_change_set(task: dict, row: dict, files: ChangeSetFiles, repository: LocalGit, *,
                       reader: EvidenceReader | None = None) -> ChangeSetObservation:
    try:
        request = ChangeSetRequest.from_task(task, row, files)
        rule = request.rule(files, reader=reader)
        if files.result_commit is None:
            return ChangeSetObservation(None, (), "unverified", "result_not_selected", request.policy_sha, rule.id)
        inventory = LocalChangeSet.read(repository, request.base, files.result_commit)
        results, identity = _files(request, files, rule, inventory)
    except _ERRORS:
        return ChangeSetObservation(None, (), "unverified", "inputs_unconfirmed")
    if monotonic() >= repository.deadline:
        identity = None
    reason = "change_set_observed" if identity else "scope_or_identity_unconfirmed"
    return ChangeSetObservation(identity, results, _review(task, row, identity), reason, request.policy_sha, rule.id)
