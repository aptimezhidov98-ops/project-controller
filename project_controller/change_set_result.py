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
from .quality import (
    MAX_SOURCE_BYTES,
    evaluate_observed_import_change,
    read_quality_rule,
)
from .quality_manifest import CHANGE_SET_MODE, ChangeSetFiles, valid_labels
from .task_plan import is_input_revision

Status = Literal["stop", "recheck", "no_local_veto"]
Outcome = tuple[Status, str]
_MAX_LINES = 32
_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


class ChangeSetRule(TypedDict):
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


@dataclass(frozen=True)
class ChangeSetRequest:
    task: str
    revision: str
    scope: tuple[str, ...]
    base: str
    policy_sha: str

    @classmethod
    def from_task(cls, task: dict, row: dict, files: ChangeSetFiles) -> "ChangeSetRequest":
        inputs = task["inputs"]
        base, policy = inputs.get("quality_base_commit"), inputs.get("quality_policy")
        revision = row["input_revision"]
        if (inputs.get("quality_mode") != CHANGE_SET_MODE or "quality_original" in inputs
                or not exact_oid(base) or not is_input_revision(policy) or not is_input_revision(revision)
                or not valid_labels(task["scope"], minimum=2) or looks_sensitive(task["id"])
                or not set(files.selected_files) <= set(task["scope"])):
            raise ValueError("Invalid change-set requirement.")
        return cls(task["id"], revision, tuple(sorted(task["scope"])), base, policy)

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


class FileResult(TypedDict):
    file: str
    verdict: str
    reason: str
    lines: list[int]
    omitted: int
    original_sha256: str | None
    candidate_sha256: str | None
    issues: list[str]


def _unknown_file(label: str, reason: str) -> FileResult:
    return {"file": label, "verdict": "unverified", "reason": reason, "lines": [], "omitted": 0,
            "original_sha256": None, "candidate_sha256": None, "issues": []}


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


def _read_blob(repository: LocalGit, oid: str) -> bytes:
    data = repository.blob(oid, MAX_SOURCE_BYTES)
    if len(data) > MAX_SOURCE_BYTES or git_blob_digest(data).hex() != oid:
        raise ValueError("Unconfirmed blob bytes.")
    return data


def prepare_change_set(task: dict, row: dict, files: ChangeSetFiles, repository: LocalGit, *,
                       reader: EvidenceReader | None = None) -> ChangeSetPreparation:
    request = ChangeSetRequest.from_task(task, row, files)
    rule = request.rule(files, reader=reader)
    tree = repository.tree(request.base)
    issues: list[OriginalIssue] = []
    for label in request.scope:
        data = _read_blob(repository, repository.regular_blob_at(tree, label))
        issues.extend(original_applicability_issues(rule, data, label))
    if monotonic() >= repository.deadline:
        raise ValueError("Change-set deadline exceeded.")
    deferred: ChangeSetRule = {
        "kind": CHANGE_SET_MODE, "files": list(request.scope), "base_commit": request.base, "base_tree": tree,
        "policy_sha256": request.policy_sha, "rule": rule.id, "module": rule.module,
    }
    return ChangeSetPreparation(deferred, tuple(issues))


def _verify_entry(change_set: LocalChangeSet, change: ChangedPath) -> bool:
    if not change.supports_file_review:
        return False
    repo = change_set.repository
    try:
        return (repo.regular_blob_at(change_set.base_tree, change.path, expected_mode=change.base_mode) == change.base_blob
                and repo.regular_blob_at(change_set.tree, change.path, expected_mode=change.result_mode) == change.result_blob)
    except _ERRORS:
        return False


def _identity(change_set: LocalChangeSet, scope: tuple[str, ...], confirmed: set[str]) -> ChangeSetIdentity | None:
    if set(scope) != confirmed or len(change_set.changes) != len(scope):
        return None
    entries = [[c.path, c.status, c.base_mode, c.result_mode, c.base_blob, c.result_blob]
               for c in sorted(change_set.changes, key=lambda c: c.path)]
    values = ["pc-change-set-v1", change_set.base_commit, change_set.result_commit, change_set.base_tree, change_set.tree, entries]
    digest = hashlib.sha256(json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
    return ChangeSetIdentity(change_set.repository, change_set.base_commit, change_set.result_commit,
                             change_set.base_tree, change_set.tree, digest)


def _observe_file(request: ChangeSetRequest, change: ChangedPath, rule: Rule, repository: LocalGit) -> FileResult:
    try:
        original, candidate = (_read_blob(repository, oid) for oid in (change.base_blob, change.result_blob))
        result = evaluate_observed_import_change(rule, task_id=request.task, input_revision=request.revision,
                                                 label=change.path, policy_sha=request.policy_sha,
                                                 original=original, candidate=candidate)
    except _ERRORS:
        return _unknown_file(change.path, "blob_unverified")
    lines = [finding["line"] for finding in result["findings"]]
    return {"file": change.path, "verdict": result["verdict"], "reason": "rule_observed",
            "lines": lines[:_MAX_LINES], "omitted": max(0, len(lines) - _MAX_LINES),
            "original_sha256": result["original_sha256"], "candidate_sha256": result["candidate_sha256"],
            "issues": [f'{issue["side"]}:{issue["code"]}' for issue in result["issues"]]}


def _review(task: dict, row: dict, identity: ChangeSetIdentity | None) -> str:
    result = task.get("result")
    if (identity is None or result is None or row["result_status"] != "applicable"
            or result["artifact_sha256"] != identity.digest or result["tree"] != identity.tree):
        return "unverified"
    return row["stage"] if row["stage"] in ("reviewed", "changes_requested", "accepted") else "unverified"


def _files(request: ChangeSetRequest, declared: ChangeSetFiles, rule: Rule,
           inventory: LocalChangeSet) -> tuple[tuple[FileResult, ...], ChangeSetIdentity | None]:
    changed = {item.path: item for item in inventory.changes}
    verified = {label for label in request.scope if label in changed and _verify_entry(inventory, changed[label])}
    results = []
    for label in request.scope:
        if label not in verified:
            result = _unknown_file(label, "change_unverified")
        elif label not in declared.selected_files:
            result = _unknown_file(label, "not_selected")
        else:
            result = _observe_file(request, changed[label], rule, inventory.repository)
        results.append(result)
    return tuple(results), _identity(inventory, request.scope, verified)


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
