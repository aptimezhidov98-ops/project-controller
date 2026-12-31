"""Owner-local immutable dependency maps; independent of dispatch and acceptance."""

import argparse
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import CancelledError
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event
from time import monotonic

from .dependency_graph import (
    Graph,
    carry_suggestions,
    graph_digest,
    project_view,
    relevant,
    resolve,
    semantic_record,
)
from .dependency_large import read_large_file
from .dependency_listing import MapListing, observe_listing
from .dependency_metadata import (
    COMPACT_PROFILE,
    LARGE_PROFILE,
    PROFILES,
    DependencyLimit,
    DependencyProfile,
    Record,
    canonical,
    empty_file,
    parse_file,
    safe_path,
    sha,
    span,
    valid_file,
)
from .dependency_metadata import StepExpired as StepExpired
from .git_blob_batch import _MAX_OBJECTS
from .git_change_inventory import LocalGit, TreePythonFile, exact_oid, git_blob_digest
from .json_input import decode_local_json
from .lesson_git_scope import LessonGitScope, confirm_state_ancestry
from .lessons import _private_access, _read_private
from .project_plan_save import publish_plan_bytes
from .project_plan_view import (
    BoundPlanBytes,
    FileStamp,
    confirm_bound_file,
    require_project_available,
)
from .quality_report import MAX_SOURCE_BYTES
from .task_plan import is_input_revision
from .workspace_store import DirectoryBinding, bind_local_directory

_MAX_FILES = 512
_MAX_BYTES = 16 * 1024 * 1024
_MAX_SUGGESTIONS = 128
_ERRORS = (OSError, ValueError, subprocess.SubprocessError, RecursionError, MemoryError)
_COUNT_KEYS = {"total", "filtered", "omitted"}
_SNAPSHOT_KEYS = {"schema_version", "kind", "binding", "analyzer", "commit", "tree", "files", "counts", "suggestions"}
_SUGGESTION_KEYS = {"source", "target", "evidence", "source_span", "target_span", "source_path", "target_path", "status",
                    "response_sha256", "commit", "tree"}


@dataclass(frozen=True)
class _Binding:
    repository: DirectoryBinding
    state: DirectoryBinding

    def confirm(self) -> None:
        require_project_available(self.repository)
        with _private_access(self.state):
            confirm_state_ancestry(self.state)

    @property
    def digest(self) -> str:
        return sha(canonical([asdict(self.repository), asdict(self.state)]))


def _bind(repository: str, directory: str, *, deadline: float | None = None) -> tuple[_Binding, LocalGit, LessonGitScope]:
    root, state = bind_local_directory(repository), bind_local_directory(directory)
    a, b = Path(root.path), Path(state.path)
    if a.is_relative_to(b) or b.is_relative_to(a) or (root.device, root.inode) == (state.device, state.inode):
        raise ValueError("State and repository must be separate.")
    binding = _Binding(root, state)
    git = LocalGit(root.path, root_check=binding.confirm, deadline=deadline)
    return binding, git, LessonGitScope.bind(git, state)


def _name(state: DirectoryBinding, path: str) -> str:
    candidate = Path(path)
    if not candidate.is_absolute() or candidate.parent != Path(state.path) or not safe_path(candidate.name) or not candidate.name.endswith(".json"):
        raise ValueError("Choose a JSON file in the private index directory.")
    return candidate.name


def _read_pin(state: DirectoryBinding, pair: list[str], *, index: bool) -> BoundPlanBytes:
    path, pin = pair
    name = _name(state, path)
    if index and name != f"dependency-map-{pin}.json":
        raise ValueError("Index name must match its exact content pin.")
    observed = _read_private(state, name, _MAX_BYTES)
    if observed.digest != pin:
        raise ValueError("Pinned input was not confirmed.")
    return observed


def _suggestion_shape(row: object, profile: DependencyProfile) -> bool:
    return (isinstance(row, dict) and set(row) == _SUGGESTION_KEYS
            and all(is_input_revision(row[key]) for key in ("source", "target", "response_sha256"))
            and all(exact_oid(row[key]) for key in ("commit", "tree"))
            and all(safe_path(row[key]) and row[key].endswith(".py") for key in ("source_path", "target_path"))
            and all(span(row[key], profile) for key in ("source_span", "target_span"))
            and row["evidence"] in ("manual_source_review", "mock_semantic_review") and row["status"] in ("suggested", "stale"))


def _counts(value: object, size: int) -> bool:
    return (isinstance(value, dict) and set(value) == _COUNT_KEYS and all(type(v) is int and 0 <= v <= 65536 for v in value.values())
            and value["total"] == value["filtered"] + value["omitted"] + size)


def _snapshot_metadata(observed: BoundPlanBytes, binding: _Binding, repository: LocalGit, *,
                       profile: DependencyProfile = COMPACT_PROFILE) -> Record:
    value = decode_local_json(observed.data, max_depth=12)
    if (not isinstance(value, dict) or set(value) != _SNAPSHOT_KEYS or type(value["schema_version"]) is not int
            or value["schema_version"] != 1 or value["kind"] != "dependency_index_v1" or value["binding"] != binding.digest
            or value["analyzer"] != profile.analyzer or not exact_oid(value["commit"]) or not exact_oid(value["tree"])):
        raise ValueError("Prior snapshot binding or schema unconfirmed.")
    files, suggestions = value["files"], value["suggestions"]
    if (not isinstance(files, list) or len(files) > 512 or not all(valid_file(file, profile=profile) for file in files)
            or len({file["path"] for file in files}) != len(files) or not _counts(value["counts"], len(files))
            or not isinstance(suggestions, list) or len(suggestions) > _MAX_SUGGESTIONS or not all(_suggestion_shape(row, profile) for row in suggestions)
            or canonical(value) != observed.data or repository.tree(value["commit"]) != value["tree"]):
        raise ValueError("Prior snapshot content unconfirmed.")
    _confirm_prior_listing(repository, value)
    return value


def _snapshot(observed: BoundPlanBytes, binding: _Binding, repository: LocalGit,
              profile: DependencyProfile) -> tuple[Record, Graph]:
    value = _snapshot_metadata(observed, binding, repository, profile=profile)
    return value, _confirm_prior_suggestions(value, profile)


def _map_listing(repository: LocalGit, tree: str) -> MapListing:
    return repository.read_map_tree(tree, lambda stream: observe_listing(stream, _MAX_FILES))


def _confirm_prior_listing(repository: LocalGit, prior: Record) -> None:
    # The cache is advisory, but every stored path/object identity must still
    # match the exact prior tree, not the working directory or a bare label.
    listing = _map_listing(repository, prior["tree"])
    files = prior["files"]
    counts = prior["counts"]
    if (listing.total != counts["total"] or listing.filtered != counts["filtered"]
            or len(files) > len(listing.selected)):
        raise ValueError("Prior listing changed.")
    for row, expected in zip(files, listing.selected):
        if (row["path"] != expected.path or row["blob"] != expected.blob
                or row["unique_module"] != listing.unique(expected.path)):
            raise ValueError("Prior file identity unconfirmed.")


def _confirm_prior_suggestions(prior: Record, profile: DependencyProfile) -> Graph:
    graph = resolve(prior["files"], profile=profile)
    for row in prior["suggestions"]:
        if row["status"] == "stale":
            continue
        original = {key: row[key] for key in ("source", "target", "evidence", "source_span", "target_span")}
        expected = semantic_record(original, graph, response_pin=row["response_sha256"], commit=row["commit"], tree=row["tree"], profile=profile)
        if expected != row:
            raise ValueError("Prior semantic endpoints unconfirmed.")
    return graph


def _check_deadline(repository: LocalGit, *, reserve: float = 0) -> float:
    now = monotonic()
    if now >= repository.deadline - reserve:
        raise StepExpired("Local dependency observation deadline exceeded.")
    return now


def _read_file(path: str, oid: str, data: bytes | None, profile: DependencyProfile, *, managed: bool = False) -> Record:
    try:
        if data is None or len(data) > MAX_SOURCE_BYTES or git_blob_digest(data).hex() != oid:
            raise ValueError("Unconfirmed blob bytes.")
        if managed:
            return parse_file(path, oid, data, profile=profile, propagate_memory=True)
        return parse_file(path, oid, data, profile=profile)
    except _ERRORS:
        if managed and data is not None:
            raise
        return empty_file(path, oid, "unreadable", "read_unavailable_or_size_limit")


def _file_facts(repository: LocalGit, path: str, oid: str, data: bytes | None, profile: DependencyProfile, *,
                managed: bool = False, cancel: Event | None = None) -> Record:
    # Batch preflight admits only the original 64 KiB. Larger files use a
    # separate bounded single-blob operation, never a project-wide retry.
    if data is None and profile == LARGE_PROFILE:
        return read_large_file(repository, path, oid, cancel=cancel, require_present=managed)
    return _read_file(path, oid, data, profile, managed=managed)


def _cached_file(entry: TreePythonFile, old: dict[str, Record]) -> Record | None:
    existing = old.get(entry.path)
    return existing if existing and existing["blob"] == entry.blob and existing["status"] == "parsed" else None


def _read_windows(repository: LocalGit, entries: list[TreePythonFile], old: dict[str, Record], *,
                  width: int = _MAX_OBJECTS, managed: bool = False) -> Iterator[tuple[TreePythonFile, Record | None, bytes | None]]:
    # Only the current bounded window is prefetched. Cached paths and
    # unsupported entries do not request blobs; equal OIDs still get separate
    # path-dependent parses in _scan. Group errors abort the observation.
    for offset in range(0, len(entries), width):
        _check_deadline(repository, reserve=1)
        prepared = [(entry, _cached_file(entry, old)) for entry in entries[offset:offset + width]]
        oids = tuple(dict.fromkeys(entry.blob for entry, existing in prepared if entry.blob is not None and existing is None))
        if managed and oids:
            found = repository.blobs(oids, MAX_SOURCE_BYTES, require_present=True)
        else:
            found = repository.blobs(oids, MAX_SOURCE_BYTES) if oids else {}
        if set(found) != set(oids):
            raise ValueError("Unconfirmed local Git batch slots.")
        for entry, existing in prepared:
            yield entry, existing, found[entry.blob] if entry.blob is not None and existing is None else None


def _scan(repository: LocalGit, tree: str, prior: Record | None, *,
          profile: DependencyProfile = COMPACT_PROFILE) -> tuple[list[Record], Record, Record]:
    listing = _map_listing(repository, tree)
    old = {row["path"]: row for row in prior["files"]} if prior else {}
    metrics: Record = {"read": 0, "parse_attempts": 0, "parsed": 0, "reused": 0, "reused_paths": []}
    files = []
    metadata_bytes = 0
    for entry, existing, data in _read_windows(repository, listing.selected, old):
        _check_deadline(repository, reserve=1)
        if entry.blob is None:
            row = empty_file(entry.path, None, "unsupported", "unsupported_entry")
        elif existing is not None:
            row = dict(existing)
            metrics["reused"] += 1
            metrics["reused_paths"].append(entry.path)
        else:
            row = _file_facts(repository, entry.path, entry.blob, data, profile)
            metrics["read"] += 1
            metrics["parsed"] += row["status"] == "parsed"
            metrics["parse_attempts"] += row["status"] in ("parsed", "unparsed")
        row["unique_module"] = listing.unique(entry.path)
        if not valid_file(row, profile=profile):
            raise ValueError("Unsupported derived metadata.")
        metadata_bytes += len(canonical(row))
        if metadata_bytes > _MAX_BYTES:
            break
        files.append(row)
    counts = {"total": listing.total, "filtered": listing.filtered, "omitted": listing.total - listing.filtered - len(files)}
    return files, counts, metrics


def _changes(repository: LocalGit, tree: str, prior: Record | None) -> tuple[list[Record], int, bool]:
    if prior is None or prior["tree"] == tree:
        return [], 0, True
    try:
        rows = repository.changes(prior["tree"], tree)
    except _ERRORS:
        return [], 0, False
    return ([{"path": row.path, "status": row.status} for row in rows if safe_path(row.path)],
            sum(not safe_path(row.path) for row in rows), True)


@dataclass(frozen=True)
class _SuggestionInput:
    rows: list[object]
    response_pin: str


def _suggestion_input(value: BoundPlanBytes, commit: str, tree: str, profile: DependencyProfile) -> _SuggestionInput:
    records = decode_local_json(value.data, max_depth=10)
    if (not isinstance(records, dict) or set(records) != {"schema_version", "kind", "analyzer", "commit", "tree", "suggestions"}
            or type(records["schema_version"]) is not int or records["schema_version"] != 1 or records["kind"] != "dependency_suggestions_v1"
            or records["analyzer"] != profile.analyzer or records["commit"] != commit or records["tree"] != tree
            or not isinstance(records["suggestions"], list) or not 1 <= len(records["suggestions"]) <= _MAX_SUGGESTIONS):
        raise ValueError("Semantic response is not pinned to this snapshot.")
    return _SuggestionInput(records["suggestions"], value.digest)


def _new_suggestions(value: _SuggestionInput | None, commit: str, tree: str, graph: Graph, profile: DependencyProfile) -> list[Record]:
    if value is None:
        return []
    result = [semantic_record(row, graph, response_pin=value.response_pin, commit=commit, tree=tree, profile=profile) for row in value.rows]
    if len({canonical(row) for row in result}) != len(result):
        raise ValueError("Duplicate semantic observations.")
    return result


def _unique_suggestions(rows: list[Record]) -> list[Record]:
    # The response digest identifies an entire batch, not a distinct claim.
    # Prefer the first validated row in input order (carried rows precede new
    # ones). Earlier immutable snapshots retain their original provenance.
    claims: dict[bytes, Record] = {}
    for row in rows:
        identity = canonical({key: value for key, value in row.items() if key != "response_sha256"})
        claims.setdefault(identity, row)
    return sorted(claims.values(), key=canonical)


def _coverage(files: list[Record], counts: Record, changes: list[Record], filtered_changes: int, diff_known: bool,
              graph: Graph, profile: DependencyProfile) -> Record:
    stats = Counter(file["status"] for file in files)
    return {**counts, "file_limit": _MAX_FILES, "artifact_limit_bytes": _MAX_BYTES,
            "source_limit_bytes": profile.source_bytes, "parsed": stats["parsed"], "unparsed": stats["unparsed"], "unreadable": stats["unreadable"],
            "unsupported": stats["unsupported"], "uncertain_files": len(graph.issues), "filtered_changes": filtered_changes,
            "change_inventory": "observed" if diff_known else "unconfirmed",
            "shared_resources": "changed_unexamined" if any(not row["path"].endswith(".py") for row in changes) else "not_analyzed",
            "semantic": "not_evaluated", "runtime": "not_observed"}


def _report(commit: str, tree: str, prior: Record | None, previous: Graph | None, files: list[Record], counts: Record, metrics: Record,
            changes: list[Record], filtered_changes: int, diff_known: bool, focus: str | None,
            suggestion_input: _SuggestionInput | None, *, profile: DependencyProfile = COMPACT_PROFILE) -> tuple[Record, list[Record]]:
    graph = resolve(files, profile=profile)
    changed = {row["path"] for row in changes if row["path"].endswith(".py")}
    seeds = set(changed)
    if focus is not None:
        seeds.add(focus)
    elif prior is None or not diff_known or not changes:
        seeds.update(row["path"] for row in files)
    affected, selected = relevant(graph, previous, seeds)
    changed_affected, _ = relevant(graph, previous, changed)
    uncertain_changes = (not diff_known or bool(filtered_changes) or any(not row["path"].endswith(".py") for row in changes))
    if uncertain_changes and prior:
        changed_affected.update(row["path"] for row in files + prior["files"])
    suggestions = carry_suggestions(prior["suggestions"], graph, changed_affected) if prior else []
    suggestions += _new_suggestions(suggestion_input, commit, tree, graph, profile)
    suggestions = _unique_suggestions(suggestions)
    if len(suggestions) > _MAX_SUGGESTIONS:
        raise DependencyLimit("Semantic record limit exceeded.")
    coverage = _coverage(files, counts, changes, filtered_changes, diff_known, graph, profile)
    incomplete = bool(graph.issues or counts["filtered"] or counts["omitted"] or filtered_changes or not diff_known
                      or coverage["shared_resources"] == "changed_unexamined" or any(row["status"] == "stale" for row in suggestions))
    view = project_view(graph, previous, selected, affected)
    if uncertain_changes:
        # Shared/non-Python or unavailable diff facts cannot justify excluding
        # some known Python regions. Keep candidate review scope separate from
        # the mechanically traversed relevant paths.
        # project_view partitions these two lists. Promotion must preserve
        # reasons already recorded outside the mechanically selected scope.
        worklist = {row["path"]: set(row["reasons"])
                    for row in view["review_worklist"] + view["outside_scope_unexamined"]}
        for row in files:
            worklist.setdefault(row["path"], set()).add("candidate_scope_unconfirmed")
        view["review_worklist"] = [{"path": path, "reasons": sorted(reasons)} for path, reasons in sorted(worklist.items())]
        view["outside_scope_unexamined"] = []
    # Record which source bytes were not reread, without making a successful
    # cached parse a claim of present object availability or runtime semantics.
    reused = set(metrics["reused_paths"])
    observations = [{"path": row["path"], "status": row["status"],
                     "source": "pinned_metadata_not_reread" if row["path"] in reused else
                     "unsupported_entry" if row["blob"] is None else "read_or_attempted"} for row in files]
    if view["outside_scope_unexamined"]:
        regions_outside = ["outside_selected_scope_not_proven_unrelated"]
    else:
        regions_outside = []
    regions = ["non_python_and_shared_resources_not_analyzed", "unobserved_runtime_and_semantics", *regions_outside]
    if counts["filtered"] or counts["omitted"] or not diff_known:
        regions.append("unexamined_or_redacted_inventory")
    if focus is not None and focus not in {row["path"] for row in files}:
        incomplete = True
        regions.append("focus_not_observed")
    report = {"schema_version": 1, "kind": "dependency_map_v1", "analyzer": profile.analyzer,
              "status": "incomplete" if incomplete else "observed", "authority": "not_evaluated",
              "evidence": "local_derived_advisory_not_attested", "commit": commit, "tree": tree,
              "base_commit": prior["commit"] if prior else None, "graph_sha256": graph_digest(files, graph, counts),
              "metrics": {key: value for key, value in metrics.items() if key != "reused_paths"}, "coverage": coverage,
              "changes": changes, "unexamined_regions": regions, "source_observations": observations,
              "suggestions": suggestions, **view}
    return report, suggestions


def _publish(binding: _Binding, scope: LessonGitScope, data: bytes, prefix: str,
             pins: list[tuple[str, FileStamp]], *, max_bytes: int = _MAX_BYTES,
             cancel: Event | None = None, consume: bool = False) -> BoundPlanBytes:
    _check_deadline(scope.repository)
    if len(data) > max_bytes:
        raise DependencyLimit("Artifact exceeds resource limit.")
    pin = sha(data)
    name = f"{prefix}-{pin}.json"
    path = str(Path(binding.state.path) / name)
    def before_publish() -> None:
        if cancel is not None and cancel.is_set():
            raise CancelledError
        _check_deadline(scope.repository)
    def current() -> None:
        _check_deadline(scope.repository)
        scope.confirm()
        for path, stamp in pins:
            confirm_bound_file(binding.state, path, stamp)
        binding.confirm()
        _check_deadline(scope.repository)
    def reopen() -> BoundPlanBytes:
        current()
        result = _read_private(binding.state, name, max_bytes)
        if result.data != data:
            raise ValueError("Existing immutable artifact differs.")
        current()
        return result
    current()
    try:
        Path(path).lstat()
    except FileNotFoundError:
        return publish_plan_bytes(binding.state, path, data, current=current, reopen=reopen, max_bytes=max_bytes,
                                  before_publish=before_publish, consume=consume)
    return reopen()


def _artifact_bytes(report: Record, index: bytes) -> bytes:
    report["index_sha256"] = sha(index)
    report["index_bytes"] = len(index)
    report["output_bytes"] = 0
    data = canonical(report)
    # The size field itself has a decimal width. At most two digit-width
    # transitions are possible under the bounded artifact limit.
    for _ in range(3):
        if report["output_bytes"] == len(data):
            break
        report["output_bytes"] = len(data)
        data = canonical(report)
    if report["output_bytes"] != len(data) or len(data) > _MAX_BYTES or len(index) > _MAX_BYTES:
        raise DependencyLimit("Artifact exceeds resource limit.")
    return data


def _summary(report: Record, observed: BoundPlanBytes) -> Record:
    keys = ("schema_version", "kind", "analyzer", "status", "authority", "evidence", "commit", "tree", "base_commit",
            "graph_sha256", "metrics", "coverage", "index_sha256", "index_bytes")
    return {**{key: report[key] for key in keys}, "index_file": f"dependency-map-{report['index_sha256']}.json",
            "report_file": f"dependency-report-{observed.digest}.json", "report_sha256": observed.digest,
            "report_bytes": len(observed.data), "scope": {key: len(report[key]) for key in (
                "relevant_paths", "affected_paths", "edges", "candidate_edges", "historical_edges", "functions", "test_references",
                "review_worklist", "outside_scope_unexamined", "suggestions")}, "unexamined_regions": report["unexamined_regions"]}


def _observe(args: argparse.Namespace) -> Record:
    profile = PROFILES[args.profile[0]] if args.profile else COMPACT_PROFILE
    binding, repository, scope = _bind(args.repository[0], args.state_dir[0])
    commit = args.commit[0]
    tree = repository.tree(commit)
    pins = []
    prior = None
    previous = None
    suggestion = None
    if args.previous:
        selected = args.previous[0]
        observed = _read_pin(binding.state, selected, index=True)
        pins.append((selected[0], observed.stamp))
        prior, previous = _snapshot(observed, binding, repository, profile)
    if args.suggestions:
        selected = args.suggestions[0]
        response = _read_pin(binding.state, selected, index=False)
        pins.append((selected[0], response.stamp))
        suggestion = _suggestion_input(response, commit, tree, profile)
    files, counts, metrics = _scan(repository, tree, prior, profile=profile)
    _check_deadline(repository)
    changes, filtered, diff_known = _changes(repository, tree, prior)
    report, suggestions = _report(commit, tree, prior, previous, files, counts, metrics, changes, filtered, diff_known,
                                  args.focus[0] if args.focus else None, suggestion, profile=profile)
    content = {"schema_version": 1, "kind": "dependency_index_v1", "binding": binding.digest, "analyzer": profile.analyzer,
               "commit": commit, "tree": tree, "files": files, "counts": counts, "suggestions": suggestions}
    # Bound both exact artifacts before publishing either. If the second
    # publication is unconfirmed, the first immutable index may remain; never
    # overwrite it or silently substitute another result.
    index = canonical(content)
    data = _artifact_bytes(report, index)
    _check_deadline(repository)
    index_file = _publish(binding, scope, index, "dependency-map", pins)
    index_path = str(Path(binding.state.path) / f"dependency-map-{index_file.digest}.json")
    pins.append((index_path, index_file.stamp))
    _check_deadline(repository)
    observed = _publish(binding, scope, data, "dependency-report", pins)
    return report if args.full else _summary(report, observed)


def _arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="pc dependency-map", description="Bounded offline lexical dependency map; no runtime or acceptance claim.")
    for flag in ("repository", "state-dir", "commit", "focus"):
        parser.add_argument("--" + flag, action="append", required=flag != "focus")
    for flag in ("previous", "suggestions"):
        parser.add_argument("--" + flag, action="append", nargs=2, metavar=("FILE", "SHA256"))
    parser.add_argument("--profile", action="append", choices=tuple(PROFILES),
                        help="compact (default, 4096), broad (6144), or large (isolated large modules).")
    parser.add_argument("--full", action="count", default=0, help="Print the full local report instead of the compact summary.")
    args = parser.parse_args(argv)
    if args.full > 1 or any(v is not None and len(v) != 1 for key, v in vars(args).items() if key != "full") or not exact_oid(args.commit[0]):
        parser.error("Options must occur once; provide an exact commit.")
    if args.focus and (not safe_path(args.focus[0]) or not args.focus[0].endswith(".py")):
        parser.error("Focus must be a permitted repository Python path.")
    if any(values and not is_input_revision(values[0][1]) for values in (args.previous, args.suggestions)):
        parser.error("Expected exact SHA-256 pins.")
    return args


def dependency_map_command(argv: list[str]) -> int:
    args = _arguments(argv)
    try:
        report = _observe(args)
    except KeyboardInterrupt:
        return 130
    except _ERRORS as error:
        report = {"schema_version": 1, "kind": "dependency_map_v1", "status": "incomplete", "authority": "not_evaluated",
                  "reason": "resource_limit" if isinstance(error, DependencyLimit) else "index_or_observation_unconfirmed", "index_sha256": None,
                  "coverage": {"semantic": "not_evaluated", "runtime": "not_observed"}}
    sys.stdout.write(canonical(report).decode("ascii"))
    return 0 if report["status"] == "observed" else 4
