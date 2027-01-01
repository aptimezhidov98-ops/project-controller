"""Bounded polling for one GitHub revision."""

import time
from collections.abc import Callable
from functools import partial
from http.client import HTTPException

from .github import (
    GitHubBodyError,
    GitHubError,
    GitHubTimeout,
    RateLimited,
    branch_status,
    pull_request_status,
    read_public_github,
)
from .history_attempts import TerminalObservation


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


class WaitReport(dict):
    """Normal report mapping with in-process evidence kept out of its public fields."""

    def __init__(self, report: dict, reason: str, evidence: "_AttemptEvidence"):
        super().__init__(report, wait_reason=reason)
        self.terminal_observations = evidence.observations()


class InterruptedWait(GitHubError):
    """Keep the request error and carry prior observations only for local history."""

    def __init__(self, error: GitHubError, report: WaitReport):
        super().__init__(str(error))
        self.report = report


class _AttemptEvidence:
    """Track lower bounds and conflicting terminal answers for one fixed target."""

    def __init__(self) -> None:
        self.highest: dict[int, int] = {}
        self.terminal: dict[tuple[int, int], str] = {}
        self.conflicts: dict[int, int] = {}

    def _record_terminal(self, run_id: int, attempt: int, conclusion: str) -> None:
        previous = self.terminal.setdefault((run_id, attempt), conclusion)
        if previous != conclusion:
            self.conflicts[run_id] = max(attempt, self.conflicts.get(run_id, 0))

    def observe(self, runs: list[dict]) -> bool:
        admissible = True
        recoveries = set()
        for run in runs:
            run_id, attempt = run["id"], run["run_attempt"]
            conclusion = run["conclusion"] if run["status"] == "completed" else None
            if attempt is not None and conclusion is not None:
                self._record_terminal(run_id, attempt, conclusion)
            if run_id in self.highest and (attempt is None or attempt < self.highest[run_id]):
                admissible = False
                continue
            if attempt is not None:
                self.highest[run_id] = attempt
                if run_id in self.conflicts and attempt > self.conflicts[run_id] and conclusion is not None:
                    recoveries.add(run_id)
        # A conflicting run cannot be hidden by absence or by a different run progressing.
        return admissible and self.conflicts.keys() <= recoveries

    def unconfirmed(self) -> list[dict[str, int]]:
        return [{"run_id": key, "attempt": self.conflicts[key]} for key in sorted(self.conflicts)]

    def observations(self) -> tuple[TerminalObservation, ...]:
        # Deduplicated by run/attempt and bounded by the validated poll and request limits.
        return tuple(TerminalObservation(run_id, attempt, outcome)
                     for (run_id, attempt), outcome in self.terminal.items())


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
                and not report.get("pr_link_uncertainty")
                and all(run["status"] == "completed" for run in runs))


def _unfinished_report(stop: WaitStopped, budget: _PollingBudget,
                       last: dict | None, evidence: _AttemptEvidence) -> dict:
    if last is None:
        raise GitHubError(f"Wait stopped before first report ({stop}).") from stop
    if evidence.conflicts:
        result = WaitReport(last, "attempt_conflict", evidence)
        result["attempt_conflicts"] = evidence.unconfirmed()
        return result
    return WaitReport(last, "rate_limited" if budget.throttled else str(stop), evidence)


def wait_for_report(status, timeout, *, read, clock, sleep, max_requests, initial_head=None):
    budget = _PollingBudget(timeout, read, clock, sleep, max_requests)
    last = None
    trusted = None
    evidence = _AttemptEvidence()
    previous_admissible = False

    try:
        while True:
            read_poll = partial(budget.read, has_snapshot=bool(trusted))
            report = status(read_poll, expected_head=trusted["head_sha"] if trusted else initial_head)
            runs = report["workflow_runs"]
            admissible = evidence.observe(runs)
            if admissible:
                budget.throttled = False
                if _confirmed_complete(report, last, runs, previous_admissible):
                    return WaitReport(report, "completed", evidence)
                last = report
                if not evidence.conflicts:
                    trusted = report
            previous_admissible = admissible
            budget.pause_between_polls()
    except WaitStopped as stop:
        return _unfinished_report(stop, budget, trusted, evidence)
    except GitHubError as error:
        if trusted is None or not (isinstance(error, GitHubBodyError)
                                   or isinstance(error.__cause__, (OSError, HTTPException))):
            raise
        report = WaitReport(trusted, "transport_interrupted", evidence)
        if evidence.conflicts:
            report["attempt_conflicts"] = evidence.unconfirmed()
        raise InterruptedWait(error, report) from error
