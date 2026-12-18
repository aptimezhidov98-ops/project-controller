"""Bounded polling for one GitHub revision."""

import time
from functools import partial

from .github import (
    GitHubError, GitHubTimeout, RateLimited, branch_status, pull_request_status, read_public_github,
)


class WaitStopped(Exception):
    """The polling budget is exhausted."""


def retry_delay(error):
    # Retry only when GitHub gives a usable delay or reset timestamp.
    for value, offset in ((error.retry_after, 0), (error.reset, time.time())):
        if value and value.isdecimal() and len(value) <= 12:
            return max(1, int(value) - offset)
    return None


def wait_for_runs(repository, number, timeout, *, read=read_public_github,
                  clock=time.monotonic, sleep=time.sleep, max_requests=45):
    return wait_for_report(partial(pull_request_status, repository, number), timeout,
                           read=read, clock=clock, sleep=sleep, max_requests=max_requests)


def wait_for_branch(repository, branch, sha, timeout, *, read=read_public_github,
                    clock=time.monotonic, sleep=time.sleep, max_requests=45):
    return wait_for_report(partial(branch_status, repository, branch), timeout,
                           read=read, clock=clock, sleep=sleep,
                           max_requests=max_requests, initial_head=sha)


def wait_for_report(status, timeout, *, read, clock, sleep, max_requests, initial_head=None):
    deadline = clock() + timeout
    remaining_requests = max_requests
    last = None
    rate_limited = False

    def bounded_read(path, query=None):
        nonlocal remaining_requests, rate_limited
        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                raise WaitStopped("timeout")
            if remaining_requests <= 0:
                raise WaitStopped("request_limit")
            remaining_requests -= 1
            try:
                response = read(path, query, timeout=min(15, remaining))
            except GitHubTimeout as error:
                if clock() >= deadline:
                    raise WaitStopped("timeout") from error
                raise
            except RateLimited as error:
                rate_limited = True
                if remaining_requests <= 0:
                    raise WaitStopped("rate_limited") from error
                delay = retry_delay(error)
                if delay is None:
                    raise WaitStopped("rate_limited") from error
                sleep(min(delay, max(0, deadline - clock())))
                if clock() >= deadline:
                    raise WaitStopped("rate_limited" if last else "timeout") from error
                continue
            if clock() >= deadline:
                raise WaitStopped("timeout")
            return response

    try:
        while True:
            report = status(bounded_read, expected_head=last["head_sha"] if last else initial_head)
            rate_limited = False  # A full new snapshot supersedes the interrupted one.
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
        return {**last, "wait_reason": "rate_limited" if rate_limited else str(stop)}
