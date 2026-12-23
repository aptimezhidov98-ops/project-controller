"""Match declared local file checks and missing mandatory checks to an actual diff."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Literal

from .admission import CheckFiles, requires_quality
from .git_change_inventory import ChangedPath, LocalGit
from .quality_report import is_source_label
from .scoped_file_check import ScopedCheck, ScopedProof, check_scoped_file
from .task_plan import inspect_plan, read_snapshot

Coverage = Literal["blocked", "unverified", "verified_for_scope"]


@dataclass(frozen=True)
class CommitPair:
    base: str
    result: str

    def matches(self, inputs: dict) -> bool:
        return inputs.get("review_base_commit") == self.base and inputs.get("review_result_commit") == self.result

    def accepts_review(self, task: dict[str, object], *, allow_tree_review: bool) -> bool:
        inputs = task.get("inputs")
        if not isinstance(inputs, dict):
            return False
        if allow_tree_review and not ({"review_base_commit", "review_result_commit"} & inputs.keys()):
            return True
        return self.matches(inputs)


@dataclass(frozen=True)
class _Declaration:
    task_id: str
    proof: ScopedProof | None
    part_pin: str | None


@dataclass(frozen=True)
class FileObservation:
    coverage: Coverage
    reason: str
    # Detail can identify a task/revision: ambiguous sources never expose it.
    detail: ScopedCheck | None = None


def _evaluate(repository: LocalGit, change: ChangedPath, tree: str, declaration: _Declaration,
              pair: CommitPair, *, allow_tree_review: bool) -> FileObservation:
    proof = declaration.proof
    if proof is None:
        return FileObservation("unverified", "missing_file_evidence")
    reason, checked = check_scoped_file(repository, change, tree, proof, assessing=True)
    if checked is None:
        return FileObservation("unverified", reason)
    current_review = pair.accepts_review(proof.task, allow_tree_review=allow_tree_review)
    if checked.quality["verdict"] == "rejected":
        # The rule violation was freshly reproduced, not carried across commits.
        return FileObservation("blocked", "forbidden_import", checked if current_review else None)
    if not current_review:
        return FileObservation("unverified", "commit_pair_not_bound")
    if checked.verdict == "blocked":
        return FileObservation("blocked", "review_changes_requested", checked)
    if checked.verdict == "verified_for_scope":
        return FileObservation("verified_for_scope", "verified_for_scope", checked)
    return FileObservation("unverified", reason, checked)


class ReviewedFilePlan:
    """Bind manifest entries to tasks and evaluated revisions from one pinned snapshot."""

    def __init__(self, path: str, pin: str):
        plan = read_snapshot(path, expected_sha256=pin)
        self.pin = pin
        self.rows = {row["id"]: row for row in inspect_plan(plan)["tasks"]}
        self.tasks = {task["id"]: task for task in plan["tasks"]}
        self.project: str = plan["project"]

    def proofs(self, checks: dict[str, CheckFiles | None]) -> dict[str, ScopedProof | None]:
        if checks.keys() - self.tasks.keys():
            raise ValueError("Invalid quality manifest task set.")
        return {key: ScopedProof(self.tasks[key], self.rows[key], files) if files is not None else None
                for key, files in checks.items()}


class FileEvidenceInventory:
    """Index the plan's declarations and missing obligations on actual changed paths."""

    def __init__(self, plan: ReviewedFilePlan, changed_paths: set[str]):
        self.plan = plan
        self._changed_paths = changed_paths
        self._by_path: dict[str, list[_Declaration]] = defaultdict(list)
        self._counts: Counter[str] = Counter()
        self.issues: set[str] = set()

    def add_manifest(self, checks: dict[str, CheckFiles | None], part_pin: str) -> None:
        for task_id, proof in self.plan.proofs(checks).items():
            self._counts[task_id] += 1
            if self._counts[task_id] > 1:
                self.issues.add("duplicate_task")
            task = self.plan.tasks[task_id]
            # Count declarations for duplicate detection even when no check was required.
            if proof is not None or requires_quality(task):
                self._index(task["scope"], _Declaration(task_id, proof, part_pin))

    def include_missing(self, pair: CommitPair) -> None:
        """Omitting a required task for this comparison cannot improve coverage."""
        for key, task in self.plan.tasks.items():
            if key not in self._counts and requires_quality(task) and pair.matches(task["inputs"]):
                if self._pending(task["scope"], _Declaration(key, None, None)):
                    self.issues.add("missing_task_declaration")

    def _index(self, scope: list[str], declaration: _Declaration) -> None:
        if declaration.proof is None:
            self._pending(scope, declaration)
            return
        label = declaration.proof.files["label"]
        if scope != [label]:
            self.issues.add("file_scope_not_exact")
            self._pending([*scope, label], _Declaration(declaration.task_id, None, declaration.part_pin))
        elif label in self._changed_paths:
            self._by_path[label].append(declaration)
        elif not is_source_label(label):
            self.issues.add("unmappable_mandatory_scope")

    def _pending(self, scope: list[str], declaration: _Declaration) -> bool:
        unmappable = not scope or not all(is_source_label(label) for label in scope)
        if unmappable:
            self.issues.add("unmappable_mandatory_scope")
        affected = self._changed_paths.intersection(scope)
        if affected and len(scope) != 1:
            self.issues.add("file_scope_not_exact")
        for label in affected:
            self._by_path[label].append(declaration)
        return bool(affected) or unmappable

    def part_pins(self, path: str) -> list[str]:
        return sorted({item.part_pin for item in self._by_path.get(path, []) if item.part_pin is not None})

    def observe(self, repository: LocalGit, change: ChangedPath, tree: str, pair: CommitPair,
                *, allow_tree_review: bool) -> FileObservation:
        options = self._by_path.get(change.path, [])
        overlap = len(options) > 1 or any(self._counts[item.task_id] > 1 for item in options)
        if len(options) > 1:
            self.issues.add("overlapping_path")
        if not change.supports_file_review:
            return FileObservation("unverified", "change_outside_single_file_gate")
        results = [_evaluate(repository, change, tree, item, pair, allow_tree_review=allow_tree_review)
                   for item in options]
        if overlap:
            negatives = [r.reason for r in results if r.coverage == "blocked"]
            if negatives:
                return FileObservation("blocked", min(negatives))
            return FileObservation("unverified", "conflicting_file_declarations")
        return results[0] if results else FileObservation("unverified", "missing_file_evidence")
