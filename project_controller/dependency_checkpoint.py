"""Private resumable file facts. A finished traversal does not certify a graph."""

import errno
import os
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from dataclasses import asdict, dataclass, field, replace
from itertools import chain, islice
from pathlib import Path
from secrets import randbits
from shutil import disk_usage
from threading import Event

from .dependency_inventory import (
    _PAGE_ROWS,
    InventoryPin,
    OpenInventory,
    _bounded_int,
    _read,
    _remember,
    open_inventory,
)
from .dependency_map import (
    _MAX_BYTES,
    _check_deadline,
    _file_facts,
    _publish,
    _read_windows,
)
from .dependency_metadata import (
    PROFILES,
    DependencyLimit,
    DependencyProfile,
    Record,
    canonical,
    empty_file,
    sha,
    valid_file,
)
from .git_blob_batch import _MAX_OBJECTS
from .git_change_inventory import TreePythonFile
from .json_input import decode_local_json
from .lessons import _owner_mode, _private_access, _read_private
from .project_plan_view import BoundPlanBytes, FileStamp, _stamp
from .task_plan import is_input_revision

_INDEX = "dependency-checkpoint"


@dataclass(frozen=True)
class AnalysisCheckpoint:
    """Keep the returned digest with the trusted inventory pin to restart."""

    digest: str
    next_file: int
    complete: bool


@dataclass(frozen=True)
class _Part:
    start: int
    count: int
    size: int
    sha256: str
    copy: int = 0

    @property
    def prefix(self) -> str:
        return f"dependency-facts-{self.copy}"


def _descriptor(raw: Record, start: int, remaining: int) -> _Part:
    if (not isinstance(raw, dict) or set(raw) != {"start", "count", "size", "sha256", "copy"}
            or not _bounded_int(raw["start"], start, start)
            or not _bounded_int(raw["count"], 1, min(remaining, _PAGE_ROWS))
            or not _bounded_int(raw["size"], 1, _MAX_BYTES)
            or not _bounded_int(raw["copy"], 0, 2**63 - 1) or not is_input_revision(raw["sha256"])):
        raise ValueError("Invalid or discontinuous analysis part.")
    return _Part(**raw)


def _entries(inventory: OpenInventory, *, cancel: Event | None = None, renew: bool = False) -> Iterator[Record]:
    for number in range(len(inventory.parts)):
        if _cancelled(cancel):
            raise CancelledError
        yield from inventory.page(number)
        if renew:
            inventory.advanced()


def _cancelled(cancel: Event | None) -> bool:
    return cancel is not None and cancel.is_set()


@dataclass
class _Analysis:
    inventory: OpenInventory
    profile: DependencyProfile
    parts: list[_Part] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=lambda: Counter(parsed=0, unparsed=0, unreadable=0, unsupported=0))
    reasons: Counter[str] = field(default_factory=Counter)
    stamps: list[tuple[str, FileStamp]] = field(default_factory=list)

    @property
    def cursor(self) -> int:
        return self.counts.total()

    def header(self) -> Record:
        return {"schema_version": 1, "kind": "dependency_checkpoint_v1", "inventory": asdict(self.inventory.pin),
                "inventory_sha256": self.inventory.inventory_sha256, "profile": asdict(self.profile),
                "total": self.inventory.total, "filtered": self.inventory.filtered}

    def document(self, parts: list[_Part]) -> bytes:
        filtered = self.inventory.filtered
        reasons = dict(self.reasons)
        if filtered:
            reasons["filtered_path"] = filtered
        return canonical({**self.header(), "next_file": self.cursor, "parts": [asdict(p) for p in parts],
                          "counts": dict(self.counts, filtered=filtered), "skip_reasons": reasons})

    def record(self, part: _Part, observed: BoundPlanBytes, rows: list[Record]) -> None:
        self.parts.append(part)
        self.stamps.append(_remember(self.inventory._binding, part.prefix, observed))
        for row in rows:
            self.counts[row["status"]] += 1
            if row["status"] != "parsed":
                self.reasons[row["issues"][0]] += 1

    def _space(self, data: bytes) -> None:
        if self.inventory.step_seconds is not None and disk_usage(self.inventory._binding.state.path).free < len(data):
            raise OSError(errno.ENOSPC, "Insufficient space for analysis checkpoint.")

    def analyze(self, entries: list[Record], cancel: Event | None, *, width: int = _MAX_OBJECTS) -> list[Record]:
        repository = self.inventory._scope.repository
        sources = [TreePythonFile(item["path"], item["blob"]) for item in entries]
        rows: list[Record] = []
        size = 3  # JSON brackets and newline
        managed = self.inventory.step_seconds is not None
        for entry, _, data in _read_windows(repository, sources, {}, width=width, managed=managed):
            if _cancelled(cancel):
                break
            _check_deadline(repository, reserve=1)
            if entry.blob is None:
                row = empty_file(entry.path, None, "unsupported", "unsupported_entry")
            else:
                row = _file_facts(repository, entry.path, entry.blob, data, self.profile, managed=managed, cancel=cancel)
            row["unique_module"] = entries[len(rows)]["unique_module"]
            if not valid_file(row, profile=self.profile):
                raise ValueError("Invalid analysis facts.")
            size += len(canonical(row)) - int(not rows)
            if size > _MAX_BYTES:
                break
            rows.append(row)
            if _cancelled(cancel):
                break
        if not rows:
            if _cancelled(cancel):
                raise CancelledError
            raise NoProgress("Analysis did not advance within the part budget.")
        return rows

    def persist(self, rows: list[Record], *, repair: _Part | None = None) -> None:
        data = canonical(rows)
        part = _Part(self.cursor, len(rows), len(data), sha(data))
        if repair is not None:
            if (part.sha256, part.size) != (repair.sha256, repair.size):
                raise ValueError("Rebuilt analysis differs from the trusted checkpoint.")
        # A damaged object can also be encountered on a fresh traversal.
        # Leave it untouched and use a separate immutable copy.
        stamp = _inspect(self.inventory, part)
        if repair is not None or (stamp is not None and _existing(self.inventory, part, stamp) is None):
            part = replace(part, copy=randbits(63))
        self._space(data)
        observed = _publish(self.inventory._binding, self.inventory._scope, data, part.prefix, [])
        self.record(part, observed, rows)

    def save(self) -> AnalysisCheckpoint:
        inv = self.inventory
        data = self.document(self.parts)
        self._space(data)
        saved = _publish(inv._binding, inv._scope, data, _INDEX,
                         [*inv._stamps, *self.stamps])
        return AnalysisCheckpoint(saved.digest, self.cursor, self.cursor == inv.total - inv.filtered)


def _inspect(inventory: OpenInventory, part: _Part) -> FileStamp | None:
    # Validate ownership and file type even when a size mismatch means
    # the bounded reader would refuse the file before checking its mode.
    state = inventory._binding.state
    name = f"{part.prefix}-{part.sha256}.json"
    with _private_access(state) as parent:
        try:
            info = os.lstat(Path(state.path) / name) if parent is None else os.lstat(name, dir_fd=parent)
        except FileNotFoundError:
            return None
        if parent is not None and not _owner_mode(info, 0o600):
            raise ValueError("Private analysis part unconfirmed.")
        return _stamp(info, state)


def _existing(inventory: OpenInventory, part: _Part, stamp: FileStamp | None) -> BoundPlanBytes | None:
    if stamp is None or stamp.size != part.size:
        return None
    observed = _read_private(inventory._binding.state, f"{part.prefix}-{part.sha256}.json", part.size)
    if observed.stamp != stamp:
        raise ValueError("Analysis part changed while opening.")
    return observed if observed.digest == part.sha256 else None


def _restore_part(work: _Analysis, part: _Part, entries: list[Record], cancel: Event | None,
                  *, repair: bool, width: int = _MAX_OBJECTS) -> list[Record]:
    observed = _existing(work.inventory, part, _inspect(work.inventory, part))
    if observed is None:
        if not repair:
            raise ValueError("Restore damaged facts before resolving a graph.")
        rows = work.analyze(entries, cancel, width=width)
        if _cancelled(cancel):
            raise CancelledError
        work.persist(rows, repair=part)
        return rows
    rows = decode_local_json(observed.data, max_depth=8)
    if not isinstance(rows, list) or len(rows) != part.count or canonical(rows) != observed.data:
        raise ValueError("Invalid analysis part.")
    for row, entry in zip(rows, entries, strict=True):
        if (not valid_file(row, profile=work.profile)
                or any(row[key] != value for key, value in entry.items())):
            raise ValueError("Analysis does not match the pinned inventory.")
    work.record(part, observed, rows)
    return rows


def _restore(work: _Analysis, digest: str, entries: Iterator[Record], cancel: Event | None,
             *, repair: bool, collect: Callable[[Record], None] | None = None,
             expected: AnalysisCheckpoint | None = None, width: int = _MAX_OBJECTS) -> None:
    inv = work.inventory
    saved = _read(inv._binding, _INDEX, digest, _MAX_BYTES)
    index = decode_local_json(saved.data, max_depth=6)
    if (not isinstance(index, dict) or not isinstance(index.get("parts"), list)
            or any(canonical(index.get(k)) != canonical(v) for k, v in work.header().items())):
        raise ValueError("Stale analysis checkpoint.")
    work.stamps.append(_remember(inv._binding, _INDEX, saved))
    parts: list[_Part] = []
    cursor = 0
    for raw in index["parts"]:
        part = _descriptor(raw, cursor, inv.total - inv.filtered - cursor)
        parts.append(part)
        cursor += part.count
    if (not _bounded_int(index.get("next_file"), cursor, cursor)
            or len({p.sha256 for p in parts}) != len(parts)):
        raise ValueError("Unconfirmed analysis cursor or repeated part.")
    if expected is not None and expected != AnalysisCheckpoint(digest, cursor, cursor == inv.total - inv.filtered):
        raise ValueError("Resume point differs from verified input.")
    for part in parts:
        if _cancelled(cancel):
            raise CancelledError
        _check_deadline(inv._scope.repository)
        rows = _restore_part(work, part, list(islice(entries, part.count)), cancel, repair=repair, width=width)
        if collect is not None:
            for row in rows:
                collect(row)
        del rows
        inv.advanced()
    if work.document(parts) != saved.data:
        raise ValueError("Checkpoint counters or schema unconfirmed.")


def _verify_complete(work: _Analysis, digest: str, cancel: Event | None, *,
                     collect: Callable[[Record], None] | None = None) -> None:
    """Read-only verification for graph construction and final publication."""
    inv = work.inventory
    _restore(work, digest, _entries(inv), cancel, repair=False, collect=collect)
    if work.cursor != inv.total - inv.filtered:
        raise ValueError("Graph requires a complete checkpoint.")


class NoProgress(DependencyLimit):
    """No new verified file fits the current step."""


@dataclass
class _Scan:
    work: _Analysis
    entries: Iterator[Record]

    @classmethod
    def start(cls, inventory: OpenInventory, profile: DependencyProfile, previous: str | None,
              cancel: Event | None, *, expected: AnalysisCheckpoint | None = None, width: int = _MAX_OBJECTS) -> "_Scan":
        work = _Analysis(inventory, profile)
        entries = _entries(inventory)
        if previous is not None:
            _restore(work, previous, entries, cancel, repair=True, expected=expected, width=width)
        return cls(work, entries)

    def advance(self, files: int, width: int, cancel: Event | None) -> AnalysisCheckpoint:
        inv = self.work.inventory
        before = self.work.cursor
        if before < inv.total - inv.filtered:
            batch = list(islice(self.entries, files))
            if _cancelled(cancel):
                raise CancelledError
            rows = self.work.analyze(batch, cancel, width=width)
            if not rows:
                raise NoProgress("No analysis rows to commit.")
            self.work.persist(rows)
            if len(rows) < len(batch):
                self.entries = chain(batch[len(rows):], self.entries)
        result = self.work.save()
        if (result.next_file != self.work.cursor or result.complete != (self.work.cursor == inv.total - inv.filtered)
                or (not result.complete and result.next_file <= before)):
            raise NoProgress("Analysis checkpoint did not advance.")
        return result


def analysis_steps(repository_path: str, state_dir: str, pin: InventoryPin, *, profile: str,
                   files_per_step: int, previous: str | None = None,
                   cancel: Event | None = None) -> Iterator[AnalysisCheckpoint]:
    """Yield immutable checkpoints. Only resume with a trusted prior result.

    A cooperative stop can finish a shorter part. Abrupt failure leaves the
    last yielded checkpoint usable. A completed restart yields its result once.
    """
    if not _bounded_int(files_per_step, 1, _PAGE_ROWS) or not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError("Invalid analysis step or profile.")
    if _cancelled(cancel):
        raise CancelledError
    inventory = open_inventory(repository_path, state_dir, pin)
    scan = _Scan.start(inventory, PROFILES[profile], previous, cancel)
    while not _cancelled(cancel):
        result = scan.advance(files_per_step, _MAX_OBJECTS, cancel)
        yield result
        if result.complete:
            return
