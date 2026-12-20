"""Bounded polling for one GitHub revision."""

import time
from collections.abc import Callable
from functools import partial

from .github import (
    GitHubError,
    GitHubTimeout,
    RateLimited,
    branch_status,
    pull_request_status,
    read_public_github,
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


def _observe_attempts(runs, highest):
    """Record each run's evidence; admit the whole poll only if none fell behind."""
    admissible = True
    for run in runs:
        run_id, attempt = run["id"], run["run_attempt"]
        if run_id in highest and (attempt is None or attempt < highest[run_id]):
            admissible = False
        elif attempt is not None:
            # Even in a rejected poll, another run can establish a new lower bound.
            highest[run_id] = attempt
    return admissible


class _PollingBudget:
    """Track deadline, request count, and throttling for one wait."""

    def __init__(self, timeout: float, read: Callable[..., object], clock: Callable[[], float],
                 sleep: Callable[[float], None], max_requests: int):
        self.deadline = clock() + timeout
        self.requests = max_requests
        self.throttled = False
        self._read = read
        self._clock = clock
        self._sleep = sleep

    def _time_left(self) -> float:
        return self.deadline - self._clock()

    def _reserve_request(self) -> float:
        remaining = self._time_left()
        if remaining <= 0:
            raise WaitStopped("timeout")
        if self.requests <= 0:
            raise WaitStopped("request_limit")
        self.requests -= 1
        return min(15, remaining)

    def _retry_throttled(self, error: RateLimited, *, has_snapshot: bool) -> None:
        self.throttled = True
        if self.requests <= 0:
            raise WaitStopped("rate_limited") from error
        delay = retry_delay(error)
        if delay is None:
            raise WaitStopped("rate_limited") from error
        self._sleep(min(delay, max(0, self._time_left())))
        if self._clock() >= self.deadline:
            raise WaitStopped("rate_limited" if has_snapshot else "timeout") from error

    def read(self, path: str, query: dict | None = None, *, has_snapshot: bool) -> object:
        while True:
            timeout = self._reserve_request()
            try:
                response = self._read(path, query, timeout=timeout)
            except GitHubTimeout as error:
                if self._clock() >= self.deadline:
                    raise WaitStopped("timeout") from error
                raise
            except RateLimited as error:
                self._retry_throttled(error, has_snapshot=has_snapshot)
                continue
            if self._clock() >= self.deadline:
                raise WaitStopped("timeout")
            return response

    def pause_between_polls(self) -> None:
        if self.requests < 3:
            raise WaitStopped("request_limit")
        self._sleep(min(20, max(0, self._time_left())))


def _confirmed_complete(report, last, runs, previous_admissible) -> bool:
    return bool(previous_admissible and report == last and runs
                and all(run["status"] == "completed" for run in runs))


def wait_for_report(status, timeout, *, read, clock, sleep, max_requests, initial_head=None):
    budget = _PollingBudget(timeout, read, clock, sleep, max_requests)
    last = None
    highest_attempts: dict[int, int] = {}
    previous_admissible = False

    try:
        while True:
            read_poll = partial(budget.read, has_snapshot=bool(last))
            report = status(read_poll, expected_head=last["head_sha"] if last else initial_head)
            runs = report["workflow_runs"]
            admissible = _observe_attempts(runs, highest_attempts)
            if admissible:
                budget.throttled = False  # Only an accepted poll supersedes an interrupted one.
                if _confirmed_complete(report, last, runs, previous_admissible):
                    return {**report, "wait_reason": "completed"}
                last = report
            previous_admissible = admissible
            budget.pause_between_polls()
    except WaitStopped as stop:
        if last is None:
            raise GitHubError(f"Wait stopped before first report ({stop}).") from stop
        return {**last, "wait_reason": "rate_limited" if budget.throttled else str(stop)}
