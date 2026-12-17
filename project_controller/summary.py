"""Summarize the workflow runs shown in a pull request report."""

FAILURE_CONCLUSIONS = {"failure", "startup_failure", "timed_out"}


def summarize_runs(runs):
    if not runs:
        return "no_runs"
    if any(run["status"] == "completed" and run["conclusion"] in FAILURE_CONCLUSIONS
           for run in runs):
        return "failed"
    if any(run["status"] != "completed" for run in runs):
        return "pending"
    if all(run["conclusion"] == "success" for run in runs):
        return "passed"
    return "inconclusive"
