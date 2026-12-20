"""Locate failed GitHub Actions jobs and steps for a reported attempt."""

from .github import (
    GitHubError,
    StopReadsAfterRateLimit,
    positive_integer,
    read_public_github,
)
from .summary import FAILURE_CONCLUSIONS


def diagnose_failures(report, *, read=read_public_github):
    read = StopReadsAfterRateLimit.wrap(read)

    return [
        diagnose_run(report["repository"], report["head_sha"], run, read)
        for run in report["workflow_runs"]
        if run["status"] == "completed" and run["conclusion"] in FAILURE_CONCLUSIONS
    ]


def diagnose_run(repository, head, run, read):
    attempt = run["run_attempt"]
    result = {"workflow": run["name"], "run_id": run["id"], "run_attempt": attempt,
              "conclusion": run["conclusion"], "url": run["url"]}
    try:
        if attempt is None:
            raise GitHubError("GitHub did not report the run attempt number.")
        if not positive_integer(attempt):
            raise GitHubError("GitHub returned an invalid run attempt number.")
        jobs = list_attempt_jobs(repository, head, run["id"], attempt, read)
    except GitHubError as error:
        return {**result, "status": "unavailable", "reason": str(error)}

    failed = [
        describe_job(job) for job in jobs.values()
        if job["status"] == "completed" and job["conclusion"] in FAILURE_CONCLUSIONS
    ]
    return {**result, "status": "available" if failed else "no_failed_jobs", "jobs": failed}


def _add_attempt_job(jobs: dict[int, dict[str, object]], job, head, run_id, attempt) -> None:
    """Reject job identity that is not exactly bound to this run and attempt."""
    if not isinstance(job, dict) or not positive_integer(job.get("id")):
        raise GitHubError("Invalid GitHub response for a workflow job.")
    # Missing run_attempt may rely on the attempt-scoped endpoint. A present
    # value must have its exact JSON integer type; booleans/floats can compare equal.
    job_run, job_attempt = job.get("run_id"), job.get("run_attempt", attempt)
    if not positive_integer(job_run) or not positive_integer(job_attempt):
        raise GitHubError("GitHub returned a job with invalid run or attempt metadata.")
    if job_run != run_id or job.get("head_sha") != head or job_attempt != attempt:
        raise GitHubError("GitHub returned a job for a different run, attempt or commit.")
    if (not all(isinstance(job.get(key), str) and job[key]
                for key in ("name", "status", "html_url"))
            or "conclusion" not in job
            or (job["conclusion"] is not None and not isinstance(job["conclusion"], str))):
        raise GitHubError("Invalid GitHub response for a workflow job.")
    previous = jobs.setdefault(job["id"], job)
    if previous is not job and not same_job_record(previous, job):
        raise GitHubError("GitHub workflow job listing changed during pagination.")


def list_attempt_jobs(repository, head, run_id, attempt, read):
    path = f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs"
    jobs: dict[int, dict[str, object]] = {}
    total = None
    for page in range(1, 11):
        data, has_next = read(path, {"per_page": 100, "page": page})
        if (not isinstance(data, dict) or type(data.get("total_count")) is not int
                or data["total_count"] < 0 or not isinstance(data.get("jobs"), list)):
            raise GitHubError("Invalid GitHub response for workflow jobs.")
        if total is None:
            total = data["total_count"]
        if total != data["total_count"]:
            break
        for job in data["jobs"]:
            _add_attempt_job(jobs, job, head, run_id, attempt)
        if not has_next:
            if len(jobs) == total:
                return jobs
            break
    raise GitHubError("GitHub workflow job listing is incomplete.")


def same_job_record(previous, current):
    if previous != current:
        return False
    steps = previous.get("steps")
    if not isinstance(steps, list):
        return True
    # Equal JSON objects have matching step rows, but Python treats 1, True and 1.0 as equal.
    return all(type(old.get("number")) is type(new.get("number"))
               for old, new in zip(steps, current["steps"]) if isinstance(old, dict))


def describe_job(job):
    result = {"id": job["id"], "name": job["name"], "conclusion": job["conclusion"],
              "url": job["html_url"]}
    steps = job.get("steps")
    if (not isinstance(steps, list) or not steps or not all(valid_step(step) for step in steps)
            or not unambiguous_steps(steps)):
        return {**result, "step_status": "unavailable"}

    failed = (step for step in steps if step["status"] == "completed"
              and step["conclusion"] in FAILURE_CONCLUSIONS)
    first = min(failed, key=lambda step: step["number"], default=None)
    if first is None:
        return {**result, "step_status": "not_found"}
    return {**result, "step_status": "found", "step": {
        "number": first["number"], "name": first["name"], "conclusion": first["conclusion"],
    }}


def valid_step(step):
    return (isinstance(step, dict) and positive_integer(step.get("number"))
            and isinstance(step.get("name"), str) and isinstance(step.get("status"), str)
            and "conclusion" in step
            and (step["conclusion"] is None or isinstance(step["conclusion"], str)))


def unambiguous_steps(steps):
    # A step number must identify the same named observation on every row.
    by_number: dict[int, tuple[str, str, str | None]] = {}
    for step in steps:
        name = step["name"]
        if not any(char.isprintable() and not char.isspace() for char in name):
            return False
        evidence = (name, step["status"], step["conclusion"])
        if by_number.setdefault(step["number"], evidence) != evidence:
            return False
    return True
