"""One cooperative, bounded scan of the committed HEAD, with explicit recovery points."""

import errno
from collections.abc import Iterator
from concurrent.futures import CancelledError
from dataclasses import dataclass
from threading import Event
from typing import Literal

from .dependency_checkpoint import (
    AnalysisCheckpoint,
    AnalysisReuse,
    NoProgress,
    ReuseChanged,
    _PriorFacts,
    _Scan,
)
from .dependency_inventory import (
    _PAGE_ROWS,
    InventoryPin,
    OpenInventory,
    _bounded_int,
    _deadline,
    open_inventory,
)
from .dependency_map import StepExpired, _check_deadline
from .dependency_metadata import PROFILES, DependencyLimit
from .git_blob_batch import _MAX_OBJECTS, SourceUnavailable
from .git_change_inventory import COMPARISON_SECONDS, GitTimeout, InventoryError
from .project_plan_save import AtomicPublicationUnavailable, PublicationUnconfirmed
from .task_plan import is_input_revision

_Status = Literal["advanced", "complete", "complete_with_skips", "cancelled", "stopped", "retrying"]


@dataclass(frozen=True)
class AnalysisPolicy:
    files_per_step: int
    step_seconds: float
    retry_delays: tuple[float, ...]

    def validate(self) -> None:
        if not _bounded_int(self.files_per_step, 1, _PAGE_ROWS) or _deadline(self.step_seconds) is None:
            raise ValueError("Invalid analysis step.")
        if (type(self.retry_delays) is not tuple or len(self.retry_delays) > 3
                or any(type(t) not in (int, float) or not 0 < t <= COMPARISON_SECONDS for t in self.retry_delays)):
            raise ValueError("Expected up to three positive bounded retry delays.")


@dataclass(frozen=True)
class AnalysisUpdate:
    """The last externally retainable checkpoint, including on failure or cancellation."""

    status: _Status
    reason: str | None
    checkpoint: AnalysisCheckpoint | None
    files_per_step: int
    batch_width: int
    retry_after: float | None = None
    skipped: tuple[tuple[str, int], ...] = ()
    reuse_warning: str | None = None
    counts: tuple[tuple[str, int], ...] = ()
    parsed_with_issues: int | None = None
    total: int | None = None


class _Changed(ValueError):
    """The active HEAD no longer matches the original input."""


def _check_head(inv: OpenInventory, cancel: Event) -> None:
    if cancel.is_set():
        raise CancelledError
    if inv._scope.repository.head_commit() != inv.pin.commit:
        raise _Changed
    _check_deadline(inv._scope.repository)


def _io_reason(error: BaseException) -> str:
    if isinstance(error, TimeoutError):
        return "temporary_io"
    if isinstance(error, OSError):
        if error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            return "disk_full"
        if error.errno in (errno.EAGAIN, errno.EBUSY, errno.EINTR) or getattr(error, "winerror", None) == 32:
            return "temporary_io"
        return "io_failure"
    return "unconfirmed_input"


def _reason(error: BaseException) -> str:
    # Never replay a possibly committed write, even if its cause is retryable.
    causes: list[BaseException] = []
    while error not in causes:
        causes.append(error)
        if error.__cause__ is None:
            break
        error = error.__cause__
    for kind, reason in ((PublicationUnconfirmed, "publication_unconfirmed"), (_Changed, "head_changed"),
                         (AtomicPublicationUnavailable, "atomic_publication_unavailable"),
                         (ReuseChanged, "reuse_prior_changed"), (NoProgress, "no_progress"), (MemoryError, "memory_pressure"),
                         (StepExpired, "step_timeout"), (GitTimeout, "git_timeout"),
                         (SourceUnavailable, "source_unavailable"), (DependencyLimit, "resource_limit"),
                         (InventoryError, "git_unconfirmed")):
        if any(isinstance(cause, kind) for cause in causes):
            return reason
    return _io_reason(causes[-1])


@dataclass
class _Run:
    repository: str
    state: str
    pin: InventoryPin
    profile: str
    policy: AnalysisPolicy
    cancel: Event
    checkpoint: AnalysisCheckpoint | None
    files: int
    width: int
    reuse: AnalysisReuse | None = None
    reuse_warning: str | None = None
    reuse_validated: bool = False
    scan: _Scan | None = None
    retries: int = 0
    skipped: tuple[tuple[str, int], ...] = ()
    counts: tuple[tuple[str, int], ...] = ()
    parsed_with_issues: int | None = None
    total: int | None = None

    def update(self, status: _Status, reason: str | None = None, delay: float | None = None) -> AnalysisUpdate:
        return AnalysisUpdate(status, reason, self.checkpoint, self.files, self.width, delay, self.skipped,
                              self.reuse_warning, self.counts, self.parsed_with_issues, self.total)

    def reduce(self) -> None:
        self.files = max(1, self.files // 2)
        self.width = min(self.files, max(1, self.width // 2))

    def start(self) -> _Scan:
        inv = open_inventory(self.repository, self.state, self.pin, step_seconds=self.policy.step_seconds,
                             cancel=self.cancel)
        old = self.checkpoint
        prior = None
        if old is not None or self.reuse is not None:
            _check_head(inv, self.cancel)
        if self.reuse is not None:
            try:
                prior = _PriorFacts.open(inv, PROFILES[self.profile], self.reuse, self.cancel)
            except (ValueError, OSError, MemoryError) as error:
                if self.reuse_validated:
                    raise ReuseChanged("Previously opened prior is no longer confirmed.") from error
                # No prior facts have been used by this run. Continue only from
                # the independently verified current input.
                self.reuse_warning = "prior_" + _reason(error)
                self.reuse = None
            else:
                self.reuse_validated = True
            inv.resume()
            _check_head(inv, self.cancel)
        return _Scan.start(inv, PROFILES[self.profile], old.digest if old else None, self.cancel,
                           expected=old, width=self.width, reuse=prior)

    def advance(self) -> AnalysisUpdate:
        if self.scan is None:
            self.scan = self.start()
        else:
            # Nothing from the caller's wait counts against this new portion.
            self.scan.work.inventory.resume()
        _check_head(self.scan.work.inventory, self.cancel)
        result = self.scan.advance(self.files, self.width, self.cancel)
        work = self.scan.work
        if work.inventory._scope.repository.head_commit() != self.pin.commit:
            raise _Changed
        _check_deadline(work.inventory._scope.repository)
        self.checkpoint = result
        reasons = dict(work.reasons)
        if work.inventory.filtered:
            reasons["filtered_path"] = work.inventory.filtered
        self.skipped = tuple(sorted(reasons.items()))
        self.counts = tuple(sorted(work.counts.items()))
        self.parsed_with_issues = work.parsed_with_issues
        self.total = work.inventory.total
        self.retries = 0
        if self.cancel.is_set():
            return self.update("cancelled", "cancelled")
        if result.complete:
            return self.update("complete_with_skips" if self.skipped else "complete")
        return self.update("advanced")

    def failure(self, reason: str) -> AnalysisUpdate:
        # A failed step may have advanced its in-memory cursor. Discard it,
        # including prefetched rows, before waiting or returning to the caller.
        self.scan = None
        retry = reason in ("temporary_io", "git_timeout", "step_timeout", "memory_pressure")
        if reason == "memory_pressure" and self.files == 1:
            retry = False
        if not retry or self.retries >= len(self.policy.retry_delays):
            return self.update("stopped", reason)
        if reason in ("memory_pressure", "step_timeout", "git_timeout"):
            self.reduce()
        delay = self.policy.retry_delays[self.retries]
        self.retries += 1
        return self.update("retrying", reason, delay)

    def next_update(self) -> AnalysisUpdate:
        try:
            return self.advance()
        except CancelledError:
            return self.update("cancelled", "cancelled")
        except (MemoryError, OSError, ValueError) as error:
            return self.failure(_reason(error))


def managed_analysis(repository_path: str, state_dir: str, pin: InventoryPin, *, profile: str,
                     policy: AnalysisPolicy, previous: AnalysisCheckpoint | None = None,
                     cancel: Event | None = None, memory_pressure: Event | None = None,
                     reuse: AnalysisReuse | None = None) -> Iterator[AnalysisUpdate]:
    """Consume until a terminal update or pause by retaining the last trusted checkpoint."""
    policy.validate()
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError("Invalid analysis profile.")
    if previous is not None and (not isinstance(previous, AnalysisCheckpoint) or not is_input_revision(previous.digest)
                                 or type(previous.next_file) is not int or previous.next_file < 0
                                 or type(previous.complete) is not bool):
        raise ValueError("Invalid previous analysis reference.")
    if reuse is not None:
        if not isinstance(reuse, AnalysisReuse):
            raise ValueError("Expected a complete trusted prior reference.")
        reuse.validate()
    run = _Run(repository_path, state_dir, pin, profile, policy, cancel or Event(), previous,
               policy.files_per_step, min(policy.files_per_step, _MAX_OBJECTS), reuse)
    while not run.cancel.is_set():
        if memory_pressure is not None and memory_pressure.is_set():
            run.reduce()
        update = run.next_update()
        yield update
        if update.retry_after is not None:
            run.cancel.wait(update.retry_after)
        elif update.status != "advanced":
            return
    yield run.update("cancelled", "cancelled")
