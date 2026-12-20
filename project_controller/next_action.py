"""Choose one next action from a finished CI report, without fetching new data."""

from .github import positive_integer
from .history_attempts import ATTEMPT_DETAILS
from .summary import summarize_runs


def next_action(report):
    """Tie the action to the same revision as the observations it uses."""
    return {"head_sha": report["head_sha"], **_choose(report)}


def _action(kind, message, **evidence):
    return {"kind": kind, "message": message, **evidence}


def _freshness_action(report):
    wait = report.get("wait_reason", "completed")
    freshness = report.get("freshness", {}).get("status")
    if freshness == "unverified" or wait == "rate_limited":
        return _action("recheck", "Recheck this revision after GitHub's retry delay or rate limit "
                       "reset; the snapshot is unverified.")
    if wait == "attempt_conflict":
        return _action("recheck", "GitHub returned contradictory outcomes for the same attempt. "
                       "Confirm a newer attempt before trusting a passing result.")
    if report.get("pr_link_uncertainty"):
        return _action("recheck", "Verify ambiguous workflow run linkage on GitHub before relying on this PR report.")
    if wait != "completed" or freshness not in (None, "verified"):
        return _action("recheck", "Repeat the check; the sampled result was not confirmed.")

    detail = ATTEMPT_DETAILS.get(report.get("comparison", {}).get("reason"))
    if detail is not None:
        return _action("recheck", f"Recheck this revision. {detail}")
    return None


def _choose(report):
    freshness_action = _freshness_action(report)
    if freshness_action is not None:
        return freshness_action
    outcome = report["summary"]
    if outcome == "failed":
        return _failure_action(report)

    coverage = report.get("coverage", {})
    if coverage.get("status") == "unknown":
        source = min(coverage["issues"], default="").replace("_", " ")
        start = f", starting with {source}" if source else ""
        return _action("verify_coverage", f"Verify required-check coverage for this revision{start}; "
                       "the evidence is incomplete.")
    if coverage.get("status") == "missing":
        missing = next(row for row in coverage["requirements"] if row["status"] == "missing")
        app = f" (app {missing['app_id']})" if missing["app_id"] is not None else ""
        return _action("verify_coverage", f"Check why the required check '{missing['context']}'"
                       f"{app} was not observed on this revision.")

    if outcome == "no_runs":
        return _action("check_trigger", "Check whether the expected workflow was triggered for "
                       "this revision; no matching run was observed.")
    if outcome == "pending":
        return _run_action(report, "wait_for_run", "Wait for the observed run to finish.")
    if outcome == "passed":
        return _action("continue_review", "Continue reviewing this revision. The observed runs "
                       "passed; this does not establish merge readiness or rule out newer attempts.")
    return _run_action(report, "inspect_outcome", "Inspect the inconclusive outcome of the run.")


def _run_action(report, kind, message):
    # Reuse the summary rule, not just the first (possibly successful) run.
    matching = ((run, _run_url(report["repository"], run)) for run in report["workflow_runs"]
                if summarize_runs([run]) == report["summary"])
    run, url = max(matching, key=lambda pair: (pair[1] is not None, pair[0]["id"]))
    target = _action(kind, message, run_id=run["id"], run_attempt=run["run_attempt"])
    return {**target, "url": url} if url is not None else target


def _failure_action(report):
    jobs = ((entry, job) for entry in report.get("diagnostics", [])
            for job in entry.get("jobs", [])
            if positive_integer(entry["run_attempt"])
            and _matches_job_url(report["repository"], entry["run_id"], job))
    # Prefer a located step; break ties by stable IDs rather than API page order.
    best = min(jobs, default=None, key=lambda pair: (
        pair[1]["step_status"] != "found", -pair[0]["run_id"], pair[1]["id"]))
    if best is None:
        return _run_action(report, "inspect_run", "Inspect the observed failed run.")

    entry, job = best
    target = {"url": job["url"], "run_id": entry["run_id"], "run_attempt": entry["run_attempt"],
              "job_id": job["id"]}
    if job["step_status"] == "found":
        step = job["step"]
        return _action("inspect_step",
                       f"Inspect failed step {step['number']} ({step['name']}) in job '{job['name']}'.",
                       step={"number": step["number"], "name": step["name"]}, **target)
    return _action("inspect_job", f"Inspect the failed job '{job['name']}'.", **target)


def _run_url(repository, run):
    url = run["url"]
    return url if _matches_url(url, repository, f"actions/runs/{run['id']}") else None


def _matches_job_url(repository, run_id, job):
    # GitHub's published REST examples also use the legacy /runs/R/jobs/J path.
    return _matches_url(job["url"], repository, f"actions/runs/{run_id}/job/{job['id']}",
                        f"runs/{run_id}/jobs/{job['id']}")


def _matches_url(url, repository, *paths):
    # Match the raw address rather than accepting a normalized redirect, fragment or query.
    prefix = f"https://github.com/{repository}/"
    return (repository.split("/")[-1] not in (".", "..")
            and isinstance(url, str) and url.isascii()
            and url[:len(prefix)].lower() == prefix.lower() and url[len(prefix):] in paths)
