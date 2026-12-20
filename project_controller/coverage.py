"""Report whether the expected status checks are visible at a branch revision."""

import json
import re
from collections import defaultdict
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from typing import Literal, TypedDict
from urllib.parse import quote

from .github import (
    GitHubError,
    RateLimited,
    StopReadsAfterRateLimit,
    positive_integer,
    read_public_github,
    require_branch_head,
)

_RequirementStatus = Literal["observed", "unknown", "missing"]
_ObservationKind = Literal["check_run", "commit_status"]
_RequirementSources = defaultdict[tuple[str, int | None], set[str]]
_CoverageStatus = Literal["unknown", "missing", "complete"]


class _CoverageRequirement(TypedDict):
    context: str
    app_id: int | None
    sources: list[str]
    status: _RequirementStatus
    observed_as: list[_ObservationKind]


def collect_pages(path, read, *, items_key=None, overlap_key=None):
    records: list[dict[str, object]] = []
    seen: set[str] = set()
    total = None
    for page in range(1, 11):
        data, has_next = read(path, {"per_page": 100, "page": page})
        if items_key:
            count = data.get("total_count") if isinstance(data, dict) else None
            if type(count) is not int or count < 0 or (total is not None and count != total):
                break
            total = count
            data = data.get(items_key)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            break
        if len(records) + len(data) > 1000:
            break
        if overlap_key is not None:
            page_keys = {key for item in data if (key := overlap_key(item)) is not None}
            if seen & page_keys:
                raise GitHubError("GitHub listing overlaps between pages.")
            seen.update(page_keys)
        records.extend(data)
        if not has_next:
            if total is None or total == len(records):
                return records
            break
    raise GitHubError("GitHub listing is incomplete or invalid.")


def _rule_overlap_key(rule):
    # GitHub exposes ruleset provenance, not rule IDs. Do not equate rules
    # solely by ruleset, type, or the check names they require.
    if not positive_integer(rule.get("ruleset_id")) or not all(
        isinstance(rule.get(field), str) and rule[field]
        for field in ("ruleset_source_type", "ruleset_source", "type")
    ):
        return None
    try:
        return json.dumps(rule, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as error:
        raise GitHubError("Invalid GitHub branch rule.") from error


def add_requirements(requirements, entries, app_field, source):
    if not isinstance(entries, list):
        raise GitHubError("Invalid required status checks in GitHub response.")
    for entry in entries:
        name = entry.get("context") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name:
            raise GitHubError("Invalid required status check context.")
        app = entry.get(app_field)
        if app is None or (type(app) is int and app == -1):
            app = None
        elif not positive_integer(app):
            raise GitHubError("Invalid required status check app ID.")
        requirements[(name, app)].add(source)


def ruleset_requirements(path, read):
    requirements: _RequirementSources = defaultdict(set)
    has_required_workflows = False
    for rule in collect_pages(path, read, overlap_key=_rule_overlap_key):
        rule_type = rule.get("type")
        if not isinstance(rule_type, str):
            raise GitHubError("Invalid GitHub branch rule.")
        if rule_type == "workflows":
            has_required_workflows = True
        if rule_type == "required_status_checks":
            parameters = rule.get("parameters")
            entries = parameters.get("required_status_checks") if isinstance(parameters, dict) else None
            add_requirements(requirements, entries, "integration_id", "rulesets")
    return requirements, has_required_workflows


def protection_requirements(path, read):
    data, _ = read(path)
    if not isinstance(data, dict) or not {"contexts", "checks"}.intersection(data):
        raise GitHubError("Invalid GitHub branch protection response.")
    requirements: _RequirementSources = defaultdict(set)
    checks = data.get("checks", [])
    add_requirements(requirements, checks, "app_id", "branch_protection")
    contexts = data.get("contexts", [])
    if not isinstance(contexts, list):
        raise GitHubError("Invalid GitHub branch protection contexts.")
    named = {entry["context"] for entry in checks}
    unresolved = {entry["context"] for entry in checks if entry.get("app_id") is None}
    unrestricted = {entry["context"] for entry in checks if entry.get("app_id") == -1}
    for context in unresolved - unrestricted:
        requirements.pop((context, None), None)
    for context in contexts:
        if not isinstance(context, str) or not context:
            raise GitHubError("Invalid GitHub branch protection context.")
        if context not in named:
            unresolved.add(context)
    return requirements, unresolved


def require_complete_check_suite_scope(path, sha, read, *, has_check_runs, run_suite_ids):
    # The check-runs endpoint's cap is measured in suites, not returned runs.
    data, has_next = read(path, {"per_page": 1})
    count = data.get("total_count") if isinstance(data, dict) else None
    suites = data.get("check_suites") if isinstance(data, dict) else None
    if (type(count) is not int or count < 0 or not isinstance(suites, list)
            or len(suites) != min(count, 1) or has_next != (count > 1)
            or any(not isinstance(suite, dict) or not positive_integer(suite.get("id"))
                   for suite in suites)):
        raise GitHubError("GitHub did not provide a valid check suite count.")
    if count == 0 and has_check_runs:
        raise GitHubError("GitHub reported check runs but no check suites for the same commit.")
    if count > 1000:
        raise GitHubError("GitHub check runs cover only the most recent 1000 check suites.")
    for suite in suites:
        suite_sha = suite.get("head_sha")
        if (isinstance(suite_sha, str) and re.fullmatch(r"[0-9a-fA-F]{40}", suite_sha)
                and suite_sha.lower() != sha.lower()):
            raise GitHubError("GitHub reported a check suite for a different commit.")
    # The first page may omit a run's suite, but the distinct known IDs
    # (including the sampled suite) cannot exceed the claimed total.
    if len(run_suite_ids | {suite["id"] for suite in suites}) > count:
        raise GitHubError("GitHub check suite IDs contradict the reported count.")


def observed_checks(path, sha, read):
    checks = defaultdict(set)
    ids = set()
    suite_ids = set()
    for entry in collect_pages(path, read, items_key="check_runs"):
        name, app, run_id = entry.get("name"), entry.get("app"), entry.get("id")
        # Missing or null app metadata is valid; another JSON type is not.
        app_id = app.get("id") if isinstance(app, dict) else None
        if (not isinstance(name, str) or not name or not positive_integer(run_id)
                or run_id in ids or entry.get("head_sha") != sha
                or (app is not None and not isinstance(app, dict))
                or (app_id is not None and not positive_integer(app_id))):
            raise GitHubError("Invalid or duplicate GitHub check run.")
        ids.add(run_id)
        checks[name].add(app_id)
        suite = entry.get("check_suite")
        if isinstance(suite, dict) and positive_integer(suite.get("id")):
            suite_ids.add(suite["id"])
    return checks, suite_ids


def observed_statuses(path, read):
    contexts = set()
    ids = set()
    for entry in collect_pages(path, read):
        name = entry.get("context")
        status_id = entry.get("id")
        if not isinstance(name, str) or not name:
            raise GitHubError("Invalid GitHub commit status context.")
        if not positive_integer(status_id) or status_id in ids:
            raise GitHubError("Invalid or duplicate GitHub commit status ID.")
        ids.add(status_id)
        contexts.add(name.casefold())
    return contexts


def describe_requirement(
    name: str,
    app: int | None,
    sources: AbstractSet[str],
    checks: Mapping[str, AbstractSet[int | None]],
    statuses: AbstractSet[str],
    evidence_complete: bool,
) -> _CoverageRequirement:
    observed_as: list[_ObservationKind] = []
    source_uncertain = False
    apps = checks.get(name, set())
    if (app is None and apps) or app in apps:
        observed_as.append("check_run")
    elif app is not None and None in apps:
        source_uncertain = True
    if name.casefold() in statuses:
        if app is None:
            observed_as.append("commit_status")
        else:
            source_uncertain = True

    status: _RequirementStatus
    if observed_as:
        status = "observed"
    elif source_uncertain or not evidence_complete:
        status = "unknown"
    else:
        status = "missing"
    return {"context": name, "app_id": app, "sources": sorted(sources),
            "status": status, "observed_as": observed_as}


def _provisional_rows(
    requirements: Mapping[tuple[str, int | None], AbstractSet[str]],
    unresolved: AbstractSet[str],
    checks: Mapping[str, AbstractSet[int | None]],
    statuses: AbstractSet[str],
    evidence_complete: bool,
) -> tuple[list[_CoverageRequirement], bool]:
    """Describe requirements before verifying the scope of any apparent absences."""
    rows: list[_CoverageRequirement] = []
    app_identity_unknown = False
    for name, app in sorted(requirements, key=lambda key: (key[0], key[1] or 0)):
        row = describe_requirement(
            name, app, requirements[(name, app)], checks, statuses, evidence_complete)
        if row["status"] == "unknown" and app is not None and (
            name.casefold() in statuses or None in checks.get(name, set())
        ):
            app_identity_unknown = True
        rows.append(row)
    # An unresolved classic source stays separate from a known ruleset requirement.
    for name in sorted(unresolved):
        rows.append({"context": name, "app_id": None, "sources": ["branch_protection"],
                     "status": "unknown", "observed_as": []})
    rows.sort(key=lambda row: (row["context"], row["app_id"] or 0))
    return rows, app_identity_unknown


def _collect_requirements(rules_path: str, protection_path: str, read,
                          issues: dict[str, str]) -> tuple[_RequirementSources, set[str]]:
    requirements: _RequirementSources = defaultdict(set)
    try:
        active, has_workflows = ruleset_requirements(rules_path, read)
        for key, sources in active.items():
            requirements[key].update(sources)
        if has_workflows:
            issues["required_workflows"] = "Required workflow rules need separate verification."
    except GitHubError as error:
        issues["rulesets"] = str(error)

    unresolved: set[str] = set()
    try:
        protection, unresolved = protection_requirements(protection_path, read)
        for key, sources in protection.items():
            requirements[key].update(sources)
        if unresolved:
            issues["branch_protection_source"] = (
                "GitHub did not identify apps for some classic branch protection contexts.")
    except GitHubError as error:
        issues["branch_protection"] = str(error)
    return requirements, unresolved


def _collect_observations(commit_path: str, sha: str, read, issues: dict[str, str]
                          ) -> tuple[Mapping[str, AbstractSet[int | None]], set[int], AbstractSet[str]]:
    try:
        checks, run_suite_ids = observed_checks(f"{commit_path}/check-runs", sha, read)
    except GitHubError as error:
        checks, run_suite_ids = {}, set()
        issues["check_runs"] = str(error)
    try:
        statuses = observed_statuses(f"{commit_path}/statuses", read)
    except GitHubError as error:
        statuses = set()
        issues["commit_statuses"] = str(error)
    return checks, run_suite_ids, statuses


def _invalidate_absences(rows: list[_CoverageRequirement]) -> None:
    for row in rows:
        if row["status"] == "missing":
            row["status"] = "unknown"


def _verify_suite_scope(rows: list[_CoverageRequirement], commit_path: str, sha: str,
                        checks: Mapping[str, AbstractSet[int | None]], run_suite_ids: set[int],
                        read, issues: dict[str, str]) -> None:
    if not any(row["status"] == "missing" for row in rows):
        return
    try:
        require_complete_check_suite_scope(
            f"{commit_path}/check-suites", sha, read,
            has_check_runs=bool(checks), run_suite_ids=run_suite_ids)
    except GitHubError as error:
        issues["check_runs_scope"] = str(error)
        _invalidate_absences(rows)


def _coverage_status(rows: list[_CoverageRequirement], issues: Mapping[str, str]) -> _CoverageStatus:
    statuses = {row["status"] for row in rows}
    if issues or "unknown" in statuses:
        return "unknown"
    return "missing" if "missing" in statuses else "complete"


def branch_coverage(repository: str, branch: str, sha: str, read=read_public_github):
    """Report scoped coverage after checking the branch still points to this commit."""
    read = StopReadsAfterRateLimit.wrap(read)
    repo_path = f"repos/{repository}"
    encoded_branch = quote(branch, safe="")
    branch_path = f"{repo_path}/branches/{encoded_branch}"
    commit_path = f"{repo_path}/commits/{sha}"
    issues: dict[str, str] = {}

    requirements, unresolved = _collect_requirements(
        f"{repo_path}/rules/branches/{encoded_branch}",
        f"{branch_path}/protection/required_status_checks", read, issues)
    checks, run_suite_ids, statuses = _collect_observations(commit_path, sha, read, issues)

    evidence_complete = "check_runs" not in issues and "commit_statuses" not in issues
    rows, app_identity_unknown = _provisional_rows(
        requirements, unresolved, checks, statuses, evidence_complete)
    if app_identity_unknown:
        issues["app_identity"] = "The app identity of some matching observations is unknown."

    _verify_suite_scope(rows, commit_path, sha, checks, run_suite_ids, read, issues)
    try:
        require_branch_head(branch_path, branch, sha, read)
    except RateLimited as error:
        # Keep SHA-bound observations, but do not claim current coverage.
        issues["branch_head"] = str(error)
        _invalidate_absences(rows)

    return {"status": _coverage_status(rows, issues), "requirements": rows, "issues": issues}
