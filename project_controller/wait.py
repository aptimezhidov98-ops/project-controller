"""Bounded polling for one pull request revision."""

import time

from .github import GitHubError, RateLimited, pull_request_status, read_public_github


class WaitStopped(Exception):
    """The polling budget is exhausted."""


def retry_delay(error):
    # Retry only when GitHub gives a usable delay or reset timestamp.
    for value, offset in ((error.retry_after, 0), (error.reset, time.time())):
        if value and value.isdecimal() and len(value) <= 12:
            return max(1, int(value) - offset)
    raise error


def wait_for_runs(repository, number, timeout, *, read=read_public_github,
                  clock=time.monotonic, sleep=time.sleep, max_requests=45):
    deadline = clock() + timeout
    remaining_requests = max_requests
    last = None

    def bounded_read(path, query=None):
        nonlocal remaining_requests
        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                raise WaitStopped("timeout")
            if remaining_requests <= 0:
                raise WaitStopped("request_limit")
            remaining_requests -= 1
            try:
                response = read(path, query, timeout=min(15, remaining))
            except RateLimited as error:
                if remaining_requests <= 0:
                    raise WaitStopped("request_limit") from error
                sleep(min(retry_delay(error), max(0, deadline - clock())))
                continue
            if clock() >= deadline:
                raise WaitStopped("timeout")
            return response

    try:
        while True:
            report = pull_request_status(
                repository, number, bounded_read,
                expected_head=last["head_sha"] if last else None,
            )
            runs = report["workflow_runs"]
            # Compare attempts and outcomes too, even on an unchanged commit.
            if runs and all(run["status"] == "completed" for run in runs) and report == last:
                return {**report, "wait_reason": "completed"}
            last = report
            if remaining_requests < 3:
                raise WaitStopped("request_limit")
            sleep(min(20, max(0, deadline - clock())))
    except WaitStopped as stop:
        if last is None:
            raise GitHubError(f"Wait stopped before first report ({stop}).") from stop
        return {**last, "wait_reason": str(stop)}
