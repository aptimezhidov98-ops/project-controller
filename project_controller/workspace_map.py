"""Bounded local map observations for the ordinary project workspace."""

import os
from collections import Counter
from collections.abc import Generator, Iterator
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event

from . import dependency_publication as pub
from . import dependency_refutation as refute
from .dependency_map import _bind
from .dependency_metadata import PROFILES, Record, safe_name, safe_path, sha
from .dependency_receipt import ReceiptStore
from .dependency_run import AnalysisPolicy
from .dependency_session import MapUpdate, managed_map, open_saved_graph
from .dependency_snapshot import GraphPin
from .git_change_inventory import LocalGit
from .lessons import _private_access
from .project_plan_save import _at
from .project_plan_view import require_project_available
from .source_paths import is_test_path
from .workspace_store import Project, bind_local_directory

POLICY = AnalysisPolicy(128, 25, (0.25, 1.0))
GRAPH_BUDGET = 128 * 1024 * 1024
_LINK_LIMIT = 24
_TEST_LIMIT = 12
_CANDIDATE_LIMIT = 8
_ISSUE_LIMIT = 12


@dataclass(frozen=True)
class MapScope:
    project: Project
    workspace: Path
    profile: str


def state_directory(scope: MapScope, *, create: bool) -> str | None:
    """Use only the existing private workspace, never the source/worktree."""
    project = scope.project
    require_project_available(project)
    if scope.profile not in PROFILES:
        raise ValueError("Invalid map profile.")
    binding, _, git_scope = _bind(project.path, str(scope.workspace))
    if (binding.repository.path, binding.repository.device, binding.repository.inode) != (
            project.path, project.device, project.inode):
        raise ValueError("Map project identity changed.")
    # A new analyzer must never adopt the former receipt or silently reinterpret
    # its facts. Each exact mode/version has a separate deterministic location.
    analyzer = sha(PROFILES[scope.profile].analyzer.encode("utf-8"))[:24]
    name = f"dependency-map-v2-{project.id}-{scope.profile}-{analyzer}"
    path = Path(binding.state.path) / name
    with _private_access(binding.state) as parent:
        git_scope.confirm()
        location = _at(binding.state, name, parent)
        if create:
            try:
                os.mkdir(location, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
        try:
            info = os.lstat(location, dir_fd=parent)
        except FileNotFoundError:
            binding.confirm()
            git_scope.confirm()
            return None
        child = bind_local_directory(str(path))
        if (child.device, child.inode) != (str(info.st_dev), str(info.st_ino)) or child.device != binding.state.device:
            raise ValueError("Map folder identity changed.")
        with _private_access(child):
            binding.confirm()
            git_scope.confirm()
    return child.path


def run_map(scope: MapScope, *, policy: AnalysisPolicy, byte_budget: int, cancel: Event,
            resume: bool) -> Generator[MapUpdate, None, None]:
    if cancel.is_set():
        raise CancelledError
    state = state_directory(scope, create=not resume)
    if state is None:
        yield MapUpdate("stopped", scope.profile, PROFILES[scope.profile].analyzer, "no_resume")
        return
    yield from managed_map(scope.project, state, profile=scope.profile, policy=policy, byte_budget=byte_budget,
                           cancel=cancel, resume=resume)


@dataclass(frozen=True)
class GraphSummary:
    pin: GraphPin
    current: bool
    freshness_reason: str
    counts: tuple[tuple[str, int], ...]
    file_statuses: tuple[tuple[str, int], ...]
    reasons: tuple[tuple[str, int], ...]
    parsed_with_issues: int
    issue_examples: tuple[tuple[str, tuple[str, ...]], ...]


@dataclass(frozen=True)
class MapInspection:
    checkpoint: int | None = None
    checkpoint_complete: bool = False
    work_commit: str | None = None
    current_head: str | None = None
    pending: bool = False
    graph: GraphSummary | None = None


@dataclass(frozen=True)
class LinkRow:
    kind: str
    source_path: str
    source_name: str
    source_span: tuple[int, int]
    target_path: str
    target_name: str
    target_span: tuple[int, int] | None
    test: bool

    @classmethod
    def from_edge(cls, row: Record) -> "LinkRow":
        source, target = row["source"], row["target"]
        location = target["span"]
        return cls(row["kind"], source["path"], source["name"], (row["span"][0], row["span"][1]),
                   target["path"], target["name"], (location[0], location[1]) if location else None,
                   row["kind"] != "candidate_import" and is_test_path(source["path"]))


@dataclass(frozen=True)
class LinkCursor:
    scope: MapScope
    pin: GraphPin
    path: str
    symbol: str
    offsets: tuple[int, int, int]
    proof_scope: tuple[str, str] | None = None


@dataclass(frozen=True)
class LinkResult:
    graph: GraphSummary | None
    path: str
    symbol: str
    selection: str
    definition: tuple[int, int] | None = None
    file_issues: tuple[str, ...] = ()
    direct: tuple[LinkRow, ...] = ()
    tests: tuple[LinkRow, ...] = ()
    candidates: tuple[LinkRow, ...] = ()
    direct_total: int = 0
    test_total: int = 0
    candidate_total: int = 0
    offsets: tuple[int, int, int] = (0, 0, 0)
    continuation: LinkCursor | None = None
    proof_status: str | None = None
    proof_verifier: str | None = None
    refuted: tuple[refute.Site, ...] = ()


class _Read:
    """Stream one verified page at a time; keep only an explicitly bounded sample."""

    def __init__(self, scope: MapScope, state: str, cancel: Event) -> None:
        self.scope, self.cancel = scope, cancel
        self.paths = scope.project.path, state
        self.store = ReceiptStore(scope.project, state, scope.profile)
        self.receipt = self.store.load()
        proofs: list[pub.SelectionProof] = []
        self.graph = open_saved_graph(scope.project, state, profile=scope.profile, cancel=cancel, retain_proof=proofs.append)
        self.proof = proofs[0] if proofs else None
        self.statuses: Counter[str] = Counter()
        self.reasons: Counter[str] = Counter()
        self.parsed_with_issues = 0
        self.issue_examples: list[tuple[str, tuple[str, ...]]] = []

    def file(self, row: Record) -> None:
        self.statuses[row["status"]] += 1
        self.reasons.update(row["issues"])
        if row["issues"] and len(self.issue_examples) < _ISSUE_LIMIT:
            self.issue_examples.append((row["path"], tuple(row["issues"])))
        if row["status"] == "parsed" and row["issues"]:
            self.parsed_with_issues += 1

    def rows(self) -> Iterator[Record]:
        if self.graph is not None:
            self.graph._inventory.resume()
            for page, _ in self.graph.pages(cancel=self.cancel):
                for row in page:
                    if self.cancel.is_set():
                        raise CancelledError
                    if "file" in row:
                        self.file(row["file"])
                    yield row

    def head(self) -> str | None:
        try:
            return LocalGit(self.paths[0], root_check=self.store.binding.confirm).head_commit()
        except (ValueError, OSError):
            return None

    def summary(self) -> GraphSummary | None:
        graph = self.graph
        if graph is None:
            self.store.confirm()
            return None
        # A graph chosen from the retained receipt is not automatically current.
        expected = self.receipt.last_good.publication if self.receipt.last_good and not self.receipt.accepting else None
        current, reason = False, "retained_predecessor"
        if expected is not None and self.proof is not None and self.proof.publication == expected:
            try:
                self.proof.confirm(require_current=True, cancel=self.cancel)
            except (ValueError, OSError) as error:
                # A stale pointer/HEAD may still leave a verified historical
                # graph. Changed graph or facts must not be shown as verified.
                self.proof.confirm_retained(cancel=self.cancel)
                reason = "head_changed" if isinstance(error, pub.GraphHeadChanged) else "selection_unconfirmed"
            else:
                current, reason = True, "current"
        else:
            graph._inventory.resume()
            graph.confirm()
        self.store.confirm()
        if graph._inventory.filtered:
            self.reasons["filtered_path"] = graph._inventory.filtered
        return GraphSummary(graph.pin, current, reason, tuple(sorted(graph.counts.items())),
                            tuple(sorted(self.statuses.items())), tuple(sorted(self.reasons.items())),
                            self.parsed_with_issues, tuple(self.issue_examples))


def inspect_map(scope: MapScope, cancel: Event) -> MapInspection:
    state = state_directory(scope, create=False)
    if state is None:
        return MapInspection()
    reader = _Read(scope, state, cancel)
    for _ in reader.rows():
        pass
    graph = reader.summary()
    receipt = reader.receipt
    work = receipt.work
    checkpoint = work.checkpoint if work else None
    head = reader.head()
    reader.store.confirm()
    if graph is not None and graph.current and head != graph.pin.inventory.commit:
        # The newer observation must not contradict the just-verified graph.
        # Never upgrade historical evidence on the basis of HEAD alone.
        graph = replace(graph, current=False, freshness_reason="head_changed" if head else "selection_unconfirmed")
    return MapInspection(checkpoint.next_file if checkpoint else None, checkpoint.complete if checkpoint else False,
                         work.inventory.commit if work else None, head, bool(receipt.pending or receipt.accepting), graph)


class _Links:
    def __init__(self, path: str, symbol: str, offsets: tuple[int, int, int]) -> None:
        self.path, self.symbol, self.offsets = path, symbol, offsets
        self.selection = "file_not_recorded"
        self.definition: tuple[int, int] | None = None
        self.issues: tuple[str, ...] = ()
        self.direct: list[LinkRow] = []
        self.tests: list[LinkRow] = []
        self.candidates: list[LinkRow] = []
        self.direct_total = self.test_total = self.candidate_total = 0

    def file(self, file: Record) -> None:
        if file["path"] != self.path:
            return
        self.issues = tuple(file["issues"])
        self.selection = "symbol_not_recorded" if file["status"] == "parsed" else "file_unparsed"
        if self.symbol == "<module>" and file["status"] == "parsed":
            self.selection = "recorded"
        for name, first, last, _ in file["functions"]:
            if name == self.symbol:
                self.selection, self.definition = "recorded", (first, last)

    def edge(self, row: Record) -> None:
        endpoints = row["source"], row["target"]
        if row["kind"] == "candidate_import":
            if any(endpoint["path"] == self.path for endpoint in endpoints):
                self.candidate_total += 1
                if self.offsets[2] < self.candidate_total and len(self.candidates) < _CANDIDATE_LIMIT:
                    self.candidates.append(LinkRow.from_edge(row))
            return
        if not any((endpoint["path"], endpoint["name"]) == (self.path, self.symbol) for endpoint in endpoints):
            return
        self.direct_total += 1
        test = is_test_path(row["source"]["path"])
        if self.offsets[0] < self.direct_total and len(self.direct) < _LINK_LIMIT:
            self.direct.append(LinkRow.from_edge(row))
        if test:
            self.test_total += 1
            if self.offsets[1] < self.test_total and len(self.tests) < _TEST_LIMIT:
                self.tests.append(LinkRow.from_edge(row))

    def result(self, summary: GraphSummary | None, scope: MapScope) -> LinkResult:
        totals = self.direct_total, self.test_total, self.candidate_total
        offsets = self.offsets
        if any(start > total for start, total in zip(offsets, totals)) or (any(offsets) and offsets == totals):
            raise ValueError("Link continuation position unconfirmed.")
        following = (offsets[0]+len(self.direct), offsets[1]+len(self.tests), offsets[2]+len(self.candidates))
        cursor = LinkCursor(scope, summary.pin, self.path, self.symbol, following) if summary and following != totals else None
        return LinkResult(summary, self.path, self.symbol, self.selection, self.definition, self.issues,
                          tuple(self.direct), tuple(self.tests), tuple(self.candidates), *totals, offsets, cursor)


def _link_offsets(scope: MapScope, path: str, symbol: str, cursor: LinkCursor | None) -> tuple[int, int, int]:
    if cursor is None:
        return (0, 0, 0)
    if (not isinstance(cursor, LinkCursor) or (cursor.scope, cursor.path, cursor.symbol) != (scope, path, symbol)
            or not isinstance(cursor.offsets, tuple) or len(cursor.offsets) != 3
            or not all(type(offset) is int and offset >= 0 for offset in cursor.offsets) or not any(cursor.offsets)):
        raise ValueError("Map link continuation scope unconfirmed.")
    return cursor.offsets


class _Effective:
    """Raw graph emits a file's rows before its summary. Buffer only the selected source's
    bounded rows. Keep independent raw counts for a stale selection or an incomplete proof.
    """
    def __init__(self, path: str, symbol: str, offsets: tuple[int, int, int]) -> None:
        self.links = _Links(path, symbol, offsets)
        self.raw: list[Record] = []
        self.verdict = refute.Verdict("not_established")
        self.over_limit = False

    def edge(self, edge: Record) -> None:
        if edge["source"]["path"] != self.links.path or self.over_limit:
            self.links.edge(edge)
        elif len(self.raw) < refute.MAX_SITE_ROWS:
            self.raw.append(edge)
        else:
            self.over_limit = True
            for row in self.raw:
                self.links.edge(row)
            self.raw.clear()
            self.links.edge(edge)

    def file(self, file: Record, reader: _Read) -> None:
        self.links.file(file)
        if file["path"] != self.links.path or reader.graph is None:
            return
        if self.over_limit:
            self.verdict = refute.Verdict("unverified_scope")
        else:
            git = reader.graph._inventory._scope.repository
            self.verdict = refute.verify(file, self.raw, PROFILES[reader.scope.profile], git)
            for row in self.raw:
                site = self.verdict.at(row)
                self.links.edge(dict(row, target=site.replacement) if site else row)
            self.raw.clear()

    def result(self, original: _Links, summary: GraphSummary | None, scope: MapScope,
               cursor: LinkCursor | None) -> LinkResult:
        current = summary is not None and summary.current
        selected = self.links if current else original
        status = self.verdict.status if current else "historical_or_unconfirmed"
        proof_scope = (refute.VERIFIER, status)
        if cursor is not None and cursor.proof_scope != proof_scope:
            raise ValueError("Map link continuation proof changed.")
        result = selected.result(summary, scope)
        following = replace(result.continuation, proof_scope=proof_scope) if result.continuation else None
        sites = tuple(site for site in self.verdict.sites.values()
                      if current and any(endpoint["name"] == selected.symbol
                                         for endpoint in (site.original, site.replacement, site.source)))
        return replace(result, proof_status=status, proof_verifier=refute.VERIFIER, refuted=sites, continuation=following)


def _scan_links(reader: _Read, links: _Links, checked: _Effective | None) -> None:
    for row in reader.rows():
        if "file" in row:
            links.file(row["file"])
            if checked:
                checked.file(row["file"], reader)
        else:
            links.edge(row)
            if checked:
                checked.edge(row)


def observe_links(scope: MapScope, path: str, symbol: str, cancel: Event, *,
                  continuation: LinkCursor | None = None, effective: bool = False) -> LinkResult:
    if cancel.is_set():
        raise CancelledError
    if not safe_path(path) or not path.endswith(".py") or not (symbol == "<module>" or safe_name(symbol)):
        raise ValueError("Choose a relative Python file and exact function name.")
    offsets = _link_offsets(scope, path, symbol, continuation)
    if type(effective) is not bool or (continuation is not None and effective != (continuation.proof_scope is not None)):
        raise ValueError("Map link continuation mode unconfirmed.")
    checked = _Effective(path, symbol, offsets) if effective else None
    state = state_directory(scope, create=False)
    links = _Links(path, symbol, offsets)
    if state is None:
        if continuation is not None:
            raise ValueError("Map link continuation unavailable.")
        return checked.result(links, None, scope, None) if checked else links.result(None, scope)
    reader = _Read(scope, state, cancel)
    if continuation is not None and (reader.graph is None or reader.graph.pin != continuation.pin):
        raise ValueError("Map link continuation selection changed.")
    _scan_links(reader, links, checked)
    summary = reader.summary()
    if cancel.is_set():
        raise CancelledError
    return checked.result(links, summary, scope, continuation) if checked else links.result(summary, scope)
