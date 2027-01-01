"""Select existing advisory observations from an exact, transient change inventory."""

import json
from dataclasses import dataclass

from .git_change_inventory import ChangedPath
from .python_paths import has_python_suffix, is_test_path
from .source_paths import permitted_manifest_path

_REGULAR = {"100644", "100755"}
_SAMPLE_PATHS = 8
_SAMPLE_BYTES = 1024


def _test_shaped(path: str) -> bool:
    # This is only a review-routing heuristic, not runtime test discovery.
    name = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") or name.startswith("test_") or name == "conftest.py"


def _supported(change: ChangedPath) -> bool:
    if change.status == "added":
        return change.result_mode in _REGULAR
    if change.status == "deleted":
        return change.base_mode in _REGULAR
    return change.is_regular_modification


def _scope(paths: list[str]) -> dict[str, object]:
    sample: list[str] = []
    size = 2  # JSON list brackets (the per-label cost also reserves a separator).
    for path in sorted(paths):
        if len(sample) >= _SAMPLE_PATHS:
            break
        if permitted_manifest_path(path):
            width = len(json.dumps(path, ensure_ascii=True)) + 2
            if size + width <= _SAMPLE_BYTES:
                sample.append(path)
                size += width
    return {"candidate_count": len(paths), "paths": sample, "omitted": len(paths) - len(sample)}


def _manual(paths: list[str], reason: str, next_step: str) -> dict[str, object]:
    return {"status": "not_analyzed", "reason": reason, "next_step": next_step, **_scope(paths)}


@dataclass(frozen=True)
class _Check:
    field: str
    flag: str
    scope: str
    paths: list[str]
    selected: bool
    reason: str
    next_step: str

    def describe(self, blocks: dict[str, dict[str, object]], *, identity_mismatch: bool) -> dict[str, object]:
        selection = "selected" if self.selected else "deferred" if self.paths else "not_applicable"
        status = "not_run"
        observation_reason = None
        next_step = "manual_review_for_scope" if self.paths else "none_for_this_adviser"
        if self.selected:
            block = blocks.get(self.field, {})
            status = str(block.get("status", "unavailable"))
            next_step = self.next_step
            if identity_mismatch:
                status, observation_reason = "unavailable", "source_identity_mismatch"
            elif status == "partial":
                reason = block.get("reason")
                observation_reason = reason if isinstance(reason, str) else "see_unverified_advisory_sources"
            elif status not in {"measured", "not_applicable"}:
                status, observation_reason = "unavailable", "optional_report_unavailable"
            if status in {"partial", "unavailable"}:
                next_step = "inspect_unverified_sources_then_review"
        return {"selection": selection, "status": status, "reason": self.reason, "scope": self.scope,
                "observation_reason": observation_reason, "next_step": next_step, **_scope(self.paths)}


@dataclass(frozen=True)
class RiskSelection:
    change_count: int
    checks: tuple[_Check, ...]
    manual: dict[str, dict[str, object]]

    @property
    def flags(self) -> set[str]:
        return {row.flag for row in self.checks if row.selected}


def select_risk(changes: list[ChangedPath]) -> RiskSelection:
    python = [change for change in changes if has_python_suffix(change.path)]
    paths = [change.path for change in python]
    active = [change.path for change in python if change.status != "deleted"]
    contracts = [change.path for change in python if not _test_shaped(change.path)]
    active_contracts = [path for path in active if not _test_shaped(path)]
    tests = [path for path in paths if _test_shaped(path)]
    comparable_tests = [change.path for change in python if change.status != "added" and is_test_path(change.path)]
    function_reason = "non_test_named_python_changed" if contracts else "no_non_test_named_python_change"
    call_reason = "nondeleted_non_test_named_python_changed" if active_contracts else "no_nondeleted_non_test_named_python_change"
    test_reason = "conventional_test_changed_or_deleted" if comparable_tests else "no_changed_or_deleted_conventional_test"
    checks = (
        _Check("complexity", "compare-complexity", "all_changed_python_files", paths, bool(contracts), function_reason,
               "review_complexity_and_contracts"),
        _Check("duplication", "compare-duplicates", "all_changed_python_files", paths, bool(contracts), function_reason,
               "review_new_exact_repeats"),
        _Check("module_calls", "compare-module-calls", "all_nondeleted_changed_python_files", active,
               bool(active_contracts), call_reason, "review_module_body_effects"),
        _Check("default_calls", "compare-default-calls", "all_nondeleted_changed_python_files", active,
               bool(active_contracts), call_reason, "review_definition_default_effects"),
        _Check("test_comparison", "compare-tests", "changed_or_deleted_conventional_python_tests", comparable_tests,
               bool(comparable_tests), test_reason, "review_test_behavior_and_run_trusted_tests"),
    )
    manual_specs = (
        ("python_contracts", contracts, "changed_python_contracts_not_resolved_by_path_selection",
         "review_consumers_imports_and_failure_paths"),
        ("deleted_python", [change.path for change in python if change.status == "deleted"],
         "deleted_python_consumers_not_established", "review_consumers_and_compatibility"),
        ("tests", tests, "lexical_test_names_and_new_tests_do_not_prove_coverage", "review_test_behavior_and_run_trusted_tests"),
        ("non_python", [change.path for change in changes if not has_python_suffix(change.path)],
         "outside_python_advisory_scope", "review_changed_resource_and_consumers"),
        ("unsupported_python", [change.path for change in python if not _supported(change)],
         "unsupported_file_change", "read_changed_contract_manually"),
    )
    manual = {key: _manual(group, reason, next_step) for key, group, reason, next_step in manual_specs if group}
    return RiskSelection(len(changes), checks, manual)


def describe_risk(selection: RiskSelection, blocks: dict[str, dict[str, object]], work: dict[str, int] | None,
                  *, unverified: list[str], blocked: list[str], follow_imports: bool) -> dict[str, object]:
    manual = dict(selection.manual)
    if unverified:
        manual["unverified_required"] = _manual(unverified, "required_coverage_unverified", "verify_remaining_changes")
    if blocked:
        manual["blocked"] = _manual(blocked, "required_observation_blocked", "follow_mandatory_assessment")
    mismatch = bool(work and work["identity_mismatches"])
    return {
        "kind": "risk_review_v1", "rule": "path_selection_v1", "scope": "exact_changed_paths",
        "snapshot": "enclosing_pinned_local_commit_pair", "lifetime": "current_query_only", "worktree": "not_evaluated",
        "authority": "not_evaluated", "change_count": selection.change_count,
        "test_limit": "lexically_removed_conventional_names_only_no_test_quality_or_coverage",
        "import_follow": "explicitly_requested" if follow_imports else "not_requested", "optional_work": work,
        "checks": {check.field: check.describe(blocks, identity_mismatch=mismatch) for check in selection.checks},
        "manual": manual,
    }
