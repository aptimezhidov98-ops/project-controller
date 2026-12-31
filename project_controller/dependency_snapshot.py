"""Private graph v2. A pinned manifest covers a backwards chain of bounded pages."""

from collections import Counter
from collections.abc import Iterator
from concurrent.futures import CancelledError
from dataclasses import asdict, dataclass, field
from shutil import disk_usage
from threading import Event

from .dependency_checkpoint import _Analysis, _cancelled, _entries
from .dependency_graph import _MAX_EDGES, _valid_edge
from .dependency_inventory import (
    InventoryPin,
    OpenInventory,
    _bounded_int,
    _confirm_stamps,
    _read,
    _remember,
    open_inventory,
)
from .dependency_map import _MAX_BYTES, _check_deadline, _publish
from .dependency_metadata import (
    PROFILES,
    DependencyLimit,
    DependencyProfile,
    Record,
    canonical,
    profile_for_analyzer,
    valid_file,
)
from .json_input import decode_local_json
from .project_plan_view import BoundPlanBytes, FileStamp
from .source_paths import is_test_path
from .task_plan import is_input_revision

_MANIFEST = "dependency-graph-v2"
_PAGE = "dependency-graph-page-v2"


def _prefix(kind: str, copy: int) -> str:
    if not _bounded_int(copy, 0, 2**63 - 1):
        raise ValueError("Invalid graph copy.")
    return f"{kind}-{copy}" if copy else kind


@dataclass(frozen=True)
class GraphPin:
    inventory: InventoryPin
    checkpoint: str
    profile: str
    digest: str
    copy: int = 0


@dataclass(frozen=True)
class GraphCursor:
    digest: str
    next_row: int


@dataclass(frozen=True)
class _Page:
    start: int
    count: int
    size: int
    digest: str


def _check(inv: OpenInventory, cancel: Event | None) -> None:
    if _cancelled(cancel):
        raise CancelledError
    _check_deadline(inv._scope.repository)


def _count(counts: Counter[str], row: Record) -> None:
    if "file" in row:
        counts["files"] += 1
        counts["functions"] += len(row["file"]["functions"])
        counts["uncertain_files"] += bool(row["file"]["issues"])
    elif row["kind"] == "candidate_import":
        counts["candidates"] += 1
    else:
        counts["edges"] += 1
        counts["test_references"] += is_test_path(row["source"]["path"])


def _manifest(inv: OpenInventory, checkpoint: str, profile: DependencyProfile, counts: Counter[str],
              tail: _Page | None, pages: int) -> bytes:
    totals = {k: counts[k] for k in ("files", "functions", "uncertain_files", "edges", "candidates", "test_references")}
    return canonical({"schema_version": 2, "kind": _MANIFEST, "inventory": asdict(inv.pin),
                      "checkpoint": checkpoint, "profile": asdict(profile), "total": inv.total,
                      "filtered": inv.filtered, "counts": totals, "pages": pages,
                      "tail": asdict(tail) if tail else None, "authority": "not_evaluated",
                      "evidence": "local_derived_advisory_not_attested", "runtime": "not_observed"})


@dataclass
class _Writer:
    work: _Analysis
    checkpoint: str
    remaining: int
    cancel: Event | None
    copy: int = 0
    counts: Counter[str] = field(default_factory=Counter)
    stamps: list[tuple[str, FileStamp]] = field(default_factory=list)
    tail: _Page | None = None
    rows: list[bytes] = field(default_factory=list)
    size: int = 0

    @property
    def profile(self) -> DependencyProfile:
        return self.work.profile

    def check(self) -> None:
        _check(self.work.inventory, self.cancel)

    def reserve(self, size: int) -> None:
        if size > self.remaining:
            raise DependencyLimit("Graph byte budget exhausted.")
        self.remaining -= size

    def _save(self, prefix: str, data: bytes, pins: list[tuple[str, FileStamp]]) -> BoundPlanBytes:
        self.check()
        inv = self.work.inventory
        self.reserve(len(data))
        if disk_usage(inv._binding.state.path).free < len(data):
            raise DependencyLimit("Insufficient space for graph artifact.")
        result = _publish(inv._binding, inv._scope, data, prefix, pins, consume=True)
        self.check()
        return result

    def _header(self) -> bytes:
        return canonical(asdict(self.tail) if self.tail else None).rstrip()

    def append(self, row: Record) -> None:
        self.check()
        encoded = canonical(row).rstrip()
        if self.rows and (len(self.rows) >= _MAX_EDGES or self.size + len(encoded) + 1 > _MAX_BYTES):
            self._flush()
        if not self.rows:
            self.size = len(self._header()) + len(b'{"previous":,"rows":[]}\n')
        self.size += len(encoded) + bool(self.rows)
        if self.size > _MAX_BYTES:
            raise DependencyLimit("A graph row cannot fit in a page.")
        self.rows.append(encoded)
        _count(self.counts, row)

    def _flush(self) -> None:
        data = b'{"previous":' + self._header() + b',"rows":[' + b",".join(self.rows) + b"]}\n"
        if len(data) != self.size or not self.rows:
            raise ValueError("Invalid graph page size or progress.")
        prefix = _prefix(_PAGE, self.copy)
        result = self._save(prefix, data, [])
        self.stamps.append(_remember(self.work.inventory._binding, prefix, result))
        start = self.tail.start + self.tail.count if self.tail else 0
        self.tail = _Page(start, len(self.rows), len(data), result.digest)
        self.rows.clear()
        self.work.inventory.advanced()

    def finish(self) -> GraphPin:
        if self.rows:
            self._flush()
        inv = self.work.inventory
        if self.counts["files"] != inv.total - inv.filtered:
            raise ValueError("Incomplete graph.")
        data = _manifest(inv, self.checkpoint, self.profile, self.counts, self.tail, len(self.stamps))
        saved = self._save(_prefix(_MANIFEST, self.copy), data, [*inv._stamps, *self.work.stamps, *self.stamps])
        return GraphPin(inv.pin, self.checkpoint, self.profile.name, saved.digest, self.copy)


def _descriptor(raw: object) -> _Page:
    if (not isinstance(raw, dict) or set(raw) != {"start", "count", "size", "digest"}
            or type(raw["start"]) is not int or raw["start"] < 0
            or not _bounded_int(raw["count"], 1, _MAX_EDGES) or not _bounded_int(raw["size"], 1, _MAX_BYTES)
            or not is_input_revision(raw["digest"])):
        raise ValueError("Invalid graph page reference.")
    return _Page(**raw)


def _read_page(inv: OpenInventory, page: _Page, prefix: str) -> tuple[BoundPlanBytes, Record]:
    observed = _read(inv._binding, prefix, page.digest, page.size)
    data = decode_local_json(observed.data, max_depth=8)
    if (len(observed.data) != page.size or not isinstance(data, dict) or set(data) != {"previous", "rows"}
            or not isinstance(data["rows"], list) or len(data["rows"]) != page.count
            or canonical(data) != observed.data):
        raise ValueError("Invalid graph page.")
    return observed, data


@dataclass(frozen=True)
class OpenGraph:
    pin: GraphPin
    counts: dict[str, int]
    _inventory: OpenInventory
    _pages: tuple[_Page, ...]
    _stamps: tuple[tuple[str, FileStamp], ...]
    analyzer: str

    def confirm(self) -> None:
        inv = self._inventory
        _confirm_stamps(inv._binding, inv._scope, inv._stamps + self._stamps)

    def pages(self, cursor: GraphCursor | None = None, *,
              cancel: Event | None = None) -> Iterator[tuple[list[Record], GraphCursor]]:
        """Only page boundaries in this exact graph can resume a scan."""
        _check(self._inventory, cancel)
        start = 0
        if cursor is not None:
            if cursor.digest != self.pin.digest or type(cursor.next_row) is not int:
                raise ValueError("Invalid graph cursor.")
            start = cursor.next_row
        self.confirm()
        end = 0
        prefix = _prefix(_PAGE, self.pin.copy)
        for index, page in enumerate(self._pages):
            _check(self._inventory, cancel)
            end = page.start + page.count
            if end <= start:
                continue
            if page.start != start:
                raise ValueError("Not a graph page boundary.")
            observed, data = _read_page(self._inventory, page, prefix)
            if _remember(self._inventory._binding, prefix, observed) != self._stamps[index]:
                raise ValueError("Graph page replaced.")
            _check(self._inventory, cancel)
            start = end
            yield data["rows"], GraphCursor(self.pin.digest, end)
            del data, observed
            self._inventory.resume()
        _check(self._inventory, cancel)
        if start != end:
            raise ValueError("Graph cursor out of range.")
        self.confirm()


@dataclass
class _Verifier:
    profile: DependencyProfile
    paths: dict[str, tuple[str | None, bool]]
    counts: Counter[str] = field(default_factory=Counter)
    sources: dict[str, list[int] | None] = field(default_factory=dict)
    source_path: str | None = None
    seen: set[tuple[str, str, str, int, int]] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.order = reversed(self.paths)

    def _file(self, file: Record) -> None:
        path = next(self.order, None)
        if (not isinstance(file, dict) or path is None or "imports" in file or "calls" in file
                or not valid_file(dict(file, imports=[], calls=[]), profile=self.profile)
                or file["path"] != path or (file["blob"], file["unique_module"]) != self.paths[path]):
            raise ValueError("Invalid graph file or order.")
        self.source_path = path
        self.sources = {name: [start, end] for name, start, end, _ in file["functions"]}
        if file["status"] == "parsed":
            self.sources["<module>"] = None
        self.seen.clear()

    def accept(self, row: Record) -> None:
        # Reverse traversal sees the file summary before its connections.
        if not isinstance(row, dict):
            raise TypeError("Invalid graph row.")
        if set(row) == {"file"}:
            self._file(row["file"])
        else:
            self._edge(row)
        _count(self.counts, row)

    def _edge(self, row: Record) -> None:
        if not _valid_edge(row, self.profile, candidate=row.get("kind") == "candidate_import"):
            raise ValueError("Invalid graph connection.")
        source, target = row["source"], row["target"]
        blob, unique = self.paths.get(target["path"], (None, False))
        if blob != target["blob"] or (row["kind"] != "candidate_import" and not unique):
            raise ValueError("Unconfirmed graph destination.")
        key = (row["kind"], source["id"], row["target"]["id"], *row["span"])
        if (source["path"] != self.source_path or source["blob"] != self.paths[source["path"]][0]
                or source["name"] not in self.sources or source["span"] != self.sources[source["name"]]
                or key in self.seen):
            raise ValueError("Duplicate or misplaced graph connection.")
        self.seen.add(key)


def open_graph(repository_path: str, state_dir: str, pin: GraphPin, *, cancel: Event | None = None,
               step_seconds: float | None = None, historical: bool = False) -> OpenGraph:
    """Verify an exact trusted pin; old analyzers require explicit read-only historical mode."""
    if (type(historical) is not bool or not is_input_revision(pin.checkpoint)
            or not isinstance(pin.profile, str) or pin.profile not in PROFILES):
        raise ValueError("Invalid graph input.")
    inv = open_inventory(repository_path, state_dir, pin.inventory, step_seconds=step_seconds, cancel=cancel)
    _check(inv, cancel)
    manifest = _prefix(_MANIFEST, pin.copy)
    prefix = _prefix(_PAGE, pin.copy)
    saved = _read(inv._binding, manifest, pin.digest, _MAX_BYTES)
    index = decode_local_json(saved.data, max_depth=6)
    if not isinstance(index, dict) or "tail" not in index:
        raise ValueError("Invalid graph manifest.")
    tail = _descriptor(index["tail"]) if index["tail"] is not None else None
    supplied = index.get("profile")
    recorded = profile_for_analyzer(supplied.get("analyzer")) if isinstance(supplied, dict) else None
    if (recorded is None or recorded.name != pin.profile or supplied != asdict(recorded)
            or (not historical and recorded != PROFILES[pin.profile])):
        raise ValueError("Graph analyzer unconfirmed or historical.")
    current = tail
    paths = {r["path"]: (r["blob"], r["unique_module"]) for r in _entries(inv, cancel=cancel, renew=True)}
    verifier = _Verifier(recorded, paths)
    pages: list[_Page] = []
    stamps = [_remember(inv._binding, manifest, saved)]
    while current is not None:
        _check(inv, cancel)
        observed, data = _read_page(inv, current, prefix)
        pages.append(current)
        stamps.append(_remember(inv._binding, prefix, observed))
        for row in reversed(data["rows"]):
            _check(inv, cancel)
            verifier.accept(row)
        previous = _descriptor(data["previous"]) if data["previous"] is not None else None
        if current.start != (previous.start + previous.count if previous else 0):
            raise ValueError("Graph page gap or overlap.")
        current = previous
        del observed, data
        inv.advanced()
    expected = _manifest(inv, pin.checkpoint, verifier.profile, verifier.counts, tail, len(pages))
    if saved.data != expected or verifier.counts["files"] != inv.total - inv.filtered:
        raise ValueError("Graph coverage or binding unconfirmed.")
    counts = dict(index["counts"], filtered=inv.filtered, total=inv.total)
    graph = OpenGraph(pin, counts, inv, tuple(reversed(pages)), tuple(reversed(stamps)), recorded.analyzer)
    graph.confirm()
    _check(inv, cancel)
    return graph
