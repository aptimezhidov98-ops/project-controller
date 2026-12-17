"""Locate failed GitHub Actions jobs and steps for a reported attempt."""

from .github import GitHubError, RateLimited, positive_integer, read_public_github
from .summary import FAILURE_CONCLUSIONS


def diagnose_failures(report, *, read=read_public_github):
    rate_limited = False

    def read_until_rate_limited(path, query=None):
        nonlocal rate_limited
        if rate_limited:
            raise GitHubError("Skipped diagnostic request after GitHub rate limit.")
        try:
            return read(path, query)
        except RateLimited:
            rate_limited = True
            raise

    return [
        diagnose_run(report["repository"], report["head_sha"], run, read_until_rate_limited)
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
        jobs = list_attempt_jobs(repository, head, run["id"], attempt, read)
    except GitHubError as error:
        return {**result, "status": "unavailable", "reason": str(error)}

    failed = [
        describe_job(job) for job in jobs.values()
        if job["status"] == "completed" and job["conclusion"] in FAILURE_CONCLUSIONS
    ]
    return {**result, "status": "available" if failed else "no_failed_jobs", "jobs": failed}


def list_attempt_jobs(repository, head, run_id, attempt, read):
    path = f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs"
    jobs = {}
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
            if not isinstance(job, dict) or not positive_integer(job.get("id")):
                raise GitHubError("Invalid GitHub response for a workflow job.")
            if (job.get("run_id") != run_id or job.get("head_sha") != head
                    or job.get("run_attempt", attempt) != attempt):
                raise GitHubError("GitHub returned a job for a different run, attempt or commit.")
            if (not all(isinstance(job.get(key), str) and job[key]
                        for key in ("name", "status", "html_url"))
                    or "conclusion" not in job
                    or (job["conclusion"] is not None and not isinstance(job["conclusion"], str))):
                raise GitHubError("Invalid GitHub response for a workflow job.")
            if jobs.setdefault(job["id"], job) != job:
                raise GitHubError("GitHub workflow job listing changed during pagination.")
        if not has_next:
            if len(jobs) == total:
                return jobs
            break
    raise GitHubError("GitHub workflow job listing is incomplete.")


def describe_job(job):
    result = {"id": job["id"], "name": job["name"], "conclusion": job["conclusion"],
              "url": job["html_url"]}
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps or not all(valid_step(step) for step in steps):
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
