"""Private, pinned inventory pages for future bounded map work; no analysis or CLI."""

import hashlib
import io
from collections.abc import Iterator
from concurrent.futures import CancelledError
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event
from time import monotonic
from typing import IO

from .dependency_listing import _PYTHON_ROWS, MapListing, observe_listing
from .dependency_map import _bind, _Binding, _check_deadline, _publish
from .dependency_metadata import DependencyLimit, Record, canonical, safe_path
from .git_change_inventory import (
    COMPARISON_SECONDS,
    LocalGit,
    TreePythonFile,
    exact_oid,
)
from .json_input import decode_local_json
from .lesson_git_scope import LessonGitScope
from .lessons import _read_private
from .project_plan_view import BoundPlanBytes, FileStamp, confirm_bound_file
from .task_plan import is_input_revision

_PAGE_ROWS = 512
_PAGE_BYTES = 512 * 1024
# A permitted path is at most 512 UTF-8 bytes; ASCII JSON escaping can
# at most triple them. The remaining fields, punctuation and LF fit in 256.
_ROW_BYTES = 3 * 512 + 256
_TOTAL_BYTES = _PYTHON_ROWS * _ROW_BYTES
# A page ends at its row cap or within one maximum row of its byte cap.
# Bound manifest descriptors by those two causes, not by a global page budget.
_MAX_PARTS = _PYTHON_ROWS // _PAGE_ROWS + _TOTAL_BYTES // (_PAGE_BYTES - _ROW_BYTES - 4) + 3
_MANIFEST_BYTES = 1024 + 128 * _MAX_PARTS
_PART = "dependency-inventory-part"
_MANIFEST = "dependency-inventory-manifest"
_KEYS = {"schema_version", "kind", "commit", "tree", "binding", "total", "filtered", "parts", "inventory_sha256"}


@dataclass(frozen=True)
class InventoryPin:
    """Only from a trusted completed observation, not an arbitrary supplied digest."""

    commit: str
    tree: str
    binding: str
    digest: str


@dataclass(frozen=True)
class Part:
    sha256: str
    count: int
    size: int


@dataclass
class _Spool:
    stream: IO[bytes]
    size: int = 0

    def __post_init__(self) -> None:
        self._blocks: list[tuple[int, bytes]] = []
        self._block_size = 0
        self._digest = hashlib.sha256()

    def _seal_block(self) -> None:
        if self._block_size:
            self._blocks.append((self._block_size, self._digest.digest()))
            self._block_size = 0
            self._digest = hashlib.sha256()

    def append(self, entry: TreePythonFile) -> None:
        row = canonical(asdict(entry))
        self.size += len(row)
        if len(row) > _ROW_BYTES or self.size > _TOTAL_BYTES:
            raise DependencyLimit("Inventory spool exceeds its derived row bound.")
        if self._block_size + len(row) > _PAGE_BYTES:
            self._seal_block()
        if self.stream.write(row) != len(row):
            raise OSError("Incomplete inventory spool write.")
        self._block_size += len(row)
        self._digest.update(row)

    def _verified_lines(self) -> Iterator[bytes]:
        # Output pages can be persisted before EOF. Verify the exact bytes
        # we will decode, in bounded blocks ending at a row boundary.
        self._seal_block()
        self.stream.seek(0)
        for size, digest in self._blocks:
            data = self.stream.read(size)
            if len(data) != size or hashlib.sha256(data).digest() != digest:
                raise ValueError("Inventory spool block changed.")
            yield from io.BytesIO(data)
        if self.stream.read(1):
            raise ValueError("Inventory spool has trailing data.")

    def pages(self, listing: MapListing) -> Iterator[tuple[bytes, int]]:
        rows: list[bytes] = []
        size, count = 3, 0
        for line in self._verified_lines():
            row = decode_local_json(line, max_depth=3)
            row["unique_module"] = listing.unique(row["path"])
            data = canonical(row)[:-1]
            if len(data) + 1 > _ROW_BYTES:
                raise DependencyLimit("Inventory row exceeds its derived bound.")
            if len(rows) == _PAGE_ROWS or size + len(data) + bool(rows) > _PAGE_BYTES:
                yield b"[" + b",".join(rows) + b"]\n", len(rows)
                rows, size = [], 3
            size += len(data) + bool(rows)
            rows.append(data)
            count += 1
        if count != listing.total - listing.filtered:
            raise ValueError("Inventory spool is incomplete.")
        if rows:
            yield b"[" + b",".join(rows) + b"]\n", len(rows)


def _path(binding: _Binding, prefix: str, digest: str) -> str:
    return str(Path(binding.state.path) / f"{prefix}-{digest}.json")


def _read(binding: _Binding, prefix: str, digest: str, limit: int) -> BoundPlanBytes:
    if not is_input_revision(digest):
        raise ValueError("Invalid inventory pin.")
    observed = _read_private(binding.state, f"{prefix}-{digest}.json", limit)
    if observed.digest != digest:
        raise ValueError("Inventory content pin unconfirmed.")
    return observed


def _remember(binding: _Binding, prefix: str, observed: BoundPlanBytes) -> tuple[str, FileStamp]:
    return _path(binding, prefix, observed.digest), observed.stamp


def save_inventory(repository_path: str, state_dir: str, commit: str, *,
                   cancel: Event | None = None) -> InventoryPin:
    """Publish a complete manifest last; an interrupted run may leave orphan parts."""
    if cancel is not None and cancel.is_set():
        raise CancelledError
    binding, repository, scope = _bind(repository_path, state_dir)
    tree = repository.tree(commit)
    parts: list[Part] = []
    stamps: list[tuple[str, FileStamp]] = []
    digest = hashlib.sha256()
    with TemporaryFile() as stream:
        spool = _Spool(stream)
        listing = repository.read_map_tree(
            tree, lambda data: observe_listing(data, 0, on_entry=spool.append, cancel=cancel))
        # No private artifact is published on a prefix, malformed EOF or failed Git.
        for data, count in spool.pages(listing):
            if cancel is not None and cancel.is_set():
                raise CancelledError
            _check_deadline(repository)
            if len(parts) >= _MAX_PARTS or len(data) > _PAGE_BYTES:
                raise DependencyLimit("Inventory page bound exceeded.")
            observed = _publish(binding, scope, data, _PART, [], max_bytes=_PAGE_BYTES, cancel=cancel, consume=True)
            parts.append(Part(observed.digest, count, len(data)))
            stamps.append(_remember(binding, _PART, observed))
            digest.update(data)
    manifest = canonical({"schema_version": 1, "kind": "dependency_inventory_v1", "binding": binding.digest,
                          "commit": commit, "tree": tree, "total": listing.total, "filtered": listing.filtered,
                          "parts": [asdict(part) for part in parts], "inventory_sha256": digest.hexdigest()})
    if len(manifest) > _MANIFEST_BYTES:
        raise DependencyLimit("Inventory manifest bound exceeded.")
    if cancel is not None and cancel.is_set():
        raise CancelledError
    saved = _publish(binding, scope, manifest, _MANIFEST, stamps, max_bytes=_MANIFEST_BYTES, cancel=cancel, consume=True)
    return InventoryPin(commit, tree, binding.digest, saved.digest)


def _bounded_int(value: object, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _part_ref(value: Record) -> Part:
    if (not isinstance(value, dict) or set(value) != {"sha256", "count", "size"}
            or not is_input_revision(value["sha256"]) or not _bounded_int(value["count"], 1, _PAGE_ROWS)
            or not _bounded_int(value["size"], 1, _PAGE_BYTES)):
        raise ValueError("Invalid inventory part reference.")
    return Part(value["sha256"], value["count"], value["size"])


def _manifest(observed: BoundPlanBytes, pin: InventoryPin) -> tuple[Record, tuple[Part, ...]]:
    value = decode_local_json(observed.data, max_depth=5)
    if (not isinstance(value, dict) or set(value) != _KEYS or type(value["schema_version"]) is not int
            or value["schema_version"] != 1 or value["kind"] != "dependency_inventory_v1"
            or (value["commit"], value["tree"], value["binding"]) != (pin.commit, pin.tree, pin.binding)
            or not _bounded_int(value["total"], 0, _PYTHON_ROWS)
            or not _bounded_int(value["filtered"], 0, value["total"])
            or not is_input_revision(value["inventory_sha256"])
            or not isinstance(value["parts"], list) or len(value["parts"]) > _MAX_PARTS or canonical(value) != observed.data):
        raise ValueError("Inventory manifest unconfirmed.")
    parts = tuple(_part_ref(row) for row in value["parts"])
    if (sum(part.count for part in parts) != value["total"] - value["filtered"]
            or len({part.sha256 for part in parts}) != len(parts)):
        raise ValueError("Inventory part counts unconfirmed.")
    return value, parts


def _valid_row(row: object) -> bool:
    return (isinstance(row, dict) and set(row) == {"path", "blob", "unique_module"}
            and safe_path(row["path"]) and row["path"].endswith(".py")
            and (row["blob"] is None or exact_oid(row["blob"])) and type(row["unique_module"]) is bool)


def _read_part(binding: _Binding, part: Part) -> tuple[BoundPlanBytes, list[Record]]:
    observed = _read(binding, _PART, part.sha256, _PAGE_BYTES)
    rows = decode_local_json(observed.data, max_depth=4)
    if (not isinstance(rows, list) or len(rows) != part.count or len(observed.data) != part.size
            or not all(_valid_row(row) for row in rows) or canonical(rows) != observed.data):
        raise ValueError("Inventory page unconfirmed.")
    return observed, rows


def _confirm_stamps(binding: _Binding, scope: LessonGitScope, stamps: tuple[tuple[str, FileStamp], ...]) -> None:
    scope.confirm()
    for path, stamp in stamps:
        _check_deadline(scope.repository)
        confirm_bound_file(binding.state, path, stamp)
    binding.confirm()
    _check_deadline(scope.repository)


def _deadline(seconds: float | None) -> float | None:
    if seconds is None:
        return None
    if type(seconds) not in (int, float) or not 1 < seconds <= COMPARISON_SECONDS:
        raise ValueError("A step must allow the one-second reserve and fit the comparison budget.")
    return monotonic() + seconds


def _advanced(repository: LocalGit, seconds: float | None) -> None:
    if seconds is not None:
        repository.deadline = _check_deadline(repository) + seconds


@dataclass(frozen=True)
class OpenInventory:
    pin: InventoryPin
    total: int
    filtered: int
    inventory_sha256: str
    parts: tuple[Part, ...]
    _binding: _Binding
    _scope: LessonGitScope
    _stamps: tuple[tuple[str, FileStamp], ...]
    step_seconds: float | None = None

    def advanced(self) -> None:
        """Only after a distinct, completed unit. Never renew an expired step."""
        _advanced(self._scope.repository, self.step_seconds)

    def resume(self) -> None:
        """Start the next unit after yielding a verified result to the caller."""
        if self.step_seconds is not None:
            self._scope.repository.deadline = monotonic() + self.step_seconds

    def page(self, index: int) -> list[Record]:
        """Read one verified part. Confirm all stamps again before finalizing derived work."""
        if not _bounded_int(index, 0, len(self.parts) - 1):
            raise ValueError("Inventory page is out of range.")
        stamps = self._stamps[:1] + self._stamps[index + 1:index + 2]
        _confirm_stamps(self._binding, self._scope, stamps)
        observed, rows = _read_part(self._binding, self.parts[index])
        if _remember(self._binding, _PART, observed) != stamps[1]:
            raise ValueError("Inventory page identity changed.")
        _confirm_stamps(self._binding, self._scope, stamps)
        return rows

    def confirm(self) -> None:
        _confirm_stamps(self._binding, self._scope, self._stamps)


def open_inventory(repository_path: str, state_dir: str, pin: InventoryPin, *,
                   step_seconds: float | None = None, cancel: Event | None = None) -> OpenInventory:
    """Verify all parts once against a trusted expected observation pin, without re-listing Git."""
    if cancel is not None and cancel.is_set():
        raise CancelledError
    binding, repository, scope = _bind(repository_path, state_dir, deadline=_deadline(step_seconds))
    if pin.binding != binding.digest or not exact_oid(pin.tree) or repository.tree(pin.commit) != pin.tree:
        raise ValueError("Inventory input binding unconfirmed.")
    observed = _read(binding, _MANIFEST, pin.digest, _MANIFEST_BYTES)
    value, parts = _manifest(observed, pin)
    stamps = [_remember(binding, _MANIFEST, observed)]
    digest = hashlib.sha256()
    previous = ""
    for part in parts:
        if cancel is not None and cancel.is_set():
            raise CancelledError
        _check_deadline(repository)
        observed, rows = _read_part(binding, part)
        for row in rows:
            if row["path"] <= previous:
                raise ValueError("Inventory path order unconfirmed.")
            previous = row["path"]
        digest.update(observed.data)
        stamps.append(_remember(binding, _PART, observed))
        _advanced(repository, step_seconds)
    if digest.hexdigest() != value["inventory_sha256"]:
        raise ValueError("Inventory digest unconfirmed.")
    result = OpenInventory(pin, value["total"], value["filtered"], digest.hexdigest(), parts, binding, scope, tuple(stamps), step_seconds)
    result.confirm()
    result.advanced()
    return result
