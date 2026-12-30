"""One fixed, owner-local read of a pinned dependency report; no graph reconstruction."""

import argparse
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .dependency_graph import _MAX_EDGES, _node
from .dependency_map import (
    _ERRORS,
    _MAX_BYTES,
    _MAX_FILES,
    _bind,
    _read_pin,
    _snapshot_metadata,
)
from .dependency_metadata import (
    _ISSUES,
    DependencyProfile,
    Record,
    canonical,
    profile_for_analyzer,
    safe_name,
    safe_path,
    span,
)
from .git_change_inventory import MAX_CHANGES, LocalGit, exact_oid
from .json_input import decode_local_json
from .project_plan_view import BoundPlanBytes, confirm_bound_file
from .quality_report import MAX_SOURCE_BYTES
from .source_paths import is_test_path
from .task_plan import is_input_revision
from .workspace_store import DirectoryBinding, Project

OPERATION = "dependency-links-v1"
_MAX_REPLY = 4096
_MAX_ROWS = 12
_CATEGORIES = ("lexical", "candidate_context", "suggested", "stale_context", "historical")
_REPORT_KEYS = {"schema_version", "kind", "analyzer", "status", "authority", "evidence", "commit", "tree",
                "base_commit", "graph_sha256", "metrics", "coverage", "changes", "unexamined_regions",
                "source_observations", "suggestions", "relevant_paths", "affected_paths", "edges",
                "candidate_edges", "historical_edges", "functions", "test_references", "review_worklist",
                "outside_scope_unexamined", "index_sha256", "index_bytes", "output_bytes"}
_NODE_KEYS = {"id", "path", "blob", "name", "qualified_name", "span"}
_EDGE_KEYS = {"kind", "source", "target", "span", "evidence"}
_REGIONS = {"non_python_and_shared_resources_not_analyzed", "unobserved_runtime_and_semantics",
            "outside_selected_scope_not_proven_unrelated", "unexamined_or_redacted_inventory", "focus_not_observed"}
_WORK_REASONS = _ISSUES | {"potentially_affected", "forward_dependency_context", "candidate_scope_unconfirmed"}


@dataclass(frozen=True)
class DependencyLinksRequest:
    repository: str
    state_dir: str
    tree: str
    report_file: str
    report_sha256: str
    path: str
    symbol: str
    project: Project | None = None


def _base(status: str, reason: str) -> Record:
    return {"schema_version": 1, "kind": "dependency_links_v1", "operation": OPERATION, "status": status,
            "reason": reason, "authority": "not_evaluated", "authorization": "not_evaluated",
            "evidence": "local_derived_advisory_not_attested", "semantic": "not_evaluated", "runtime": "not_observed"}


def _py_path(value: object) -> bool:
    return isinstance(value, str) and safe_path(value) and value.endswith(".py")


def _valid_request(value: object) -> bool:
    return (isinstance(value, DependencyLinksRequest) and exact_oid(value.tree) and is_input_revision(value.report_sha256)
            and _py_path(value.path) and safe_name(value.symbol)
            and all(isinstance(item, str) and item.isprintable() and len(item) <= 4096 and Path(item).is_absolute()
                    for item in (value.repository, value.state_dir, value.report_file))
            and (value.project is None or isinstance(value.project, Project) and value.project.path == value.repository))


def _row(value: object, keys: set[str]) -> bool:
    return isinstance(value, dict) and set(value) == keys


def _count(value: object, limit: int = 65536) -> bool:
    return type(value) is int and 0 <= value <= limit


def _items(value: object, limit: int) -> bool:
    return isinstance(value, list) and len(value) <= limit


def _paths(value: object) -> bool:
    return (isinstance(value, list) and len(value) <= 2 * _MAX_FILES + MAX_CHANGES + 1 and all(_py_path(path) for path in value)
            and value == sorted(set(value)))


def _header(report: Record, observed: BoundPlanBytes, request: DependencyLinksRequest, profile: DependencyProfile) -> bool:
    return (set(report) == _REPORT_KEYS and type(report["schema_version"]) is int and report["schema_version"] == 1
            and report["kind"] == "dependency_map_v1" and report["analyzer"] == profile.analyzer
            and report["status"] in ("observed", "incomplete") and report["authority"] == "not_evaluated"
            and report["evidence"] == "local_derived_advisory_not_attested" and exact_oid(report["commit"])
            and report["tree"] == request.tree and (report["base_commit"] is None or exact_oid(report["base_commit"]))
            and is_input_revision(report["graph_sha256"]) and is_input_revision(report["index_sha256"])
            and _count(report["index_bytes"], _MAX_BYTES) and type(report["output_bytes"]) is int
            and report["output_bytes"] == len(observed.data) and canonical(report) == observed.data)


def _coverage(report: Record, index: Record) -> bool:
    value = report["coverage"]
    stats = Counter(file["status"] for file in index["files"])
    fixed = {**index["counts"], "file_limit": _MAX_FILES, "artifact_limit_bytes": _MAX_BYTES,
             "source_limit_bytes": MAX_SOURCE_BYTES, **{key: stats[key] for key in ("parsed", "unparsed", "unreadable", "unsupported")},
             "semantic": "not_evaluated", "runtime": "not_observed"}
    return (_row(value, set(fixed) | {"uncertain_files", "filtered_changes", "change_inventory", "shared_resources"})
            and all(value[key] == expected and type(value[key]) is type(expected) for key, expected in fixed.items())
            and _count(value["uncertain_files"], len(index["files"]))
            and value["uncertain_files"] >= sum(bool(file["issues"] or not file["unique_module"]) for file in index["files"])
            and _count(value["filtered_changes"], 256) and value["change_inventory"] in ("observed", "unconfirmed")
            and value["shared_resources"] in ("changed_unexamined", "not_analyzed"))


def _source_rows(report: Record, index: Record) -> bool:
    rows, files = report["source_observations"], index["files"]
    return (isinstance(rows, list) and len(rows) == len(files) and all(
        _row(row, {"path", "status", "source"}) and row["path"] == file["path"] and row["status"] == file["status"]
        and row["source"] in (("unsupported_entry",) if file["blob"] is None else
                              ("read_or_attempted", "pinned_metadata_not_reread") if file["status"] == "parsed" else ("read_or_attempted",))
        for row, file in zip(rows, files)))


def _nodes(index: Record, profile: DependencyProfile) -> dict[str, Record]:
    nodes = {}
    for file in index["files"]:
        if file["blob"] is None:
            continue
        for name, position in [("<module>", None), *((name, [start, end]) for name, start, end, _ in file["functions"])]:
            row = _node(file, name, position, profile=profile)
            nodes[row["id"]] = row
    return nodes


def _node_shape(row: Record, profile: DependencyProfile) -> bool:
    return (_row(row, _NODE_KEYS) and _py_path(row["path"]) and exact_oid(row["blob"])
            and ((row["name"] == "<module>" and row["span"] is None) or (safe_name(row["name"]) and span(row["span"])))
            and row == _node(row, row["name"], row["span"], profile=profile))


def _edge_shape(row: Record, nodes: dict[str, Record] | None, selected: set[str], profile: DependencyProfile, *, candidate: bool) -> bool:
    if not (_row(row, _EDGE_KEYS) and span(row["span"]) and _node_shape(row["source"], profile) and _node_shape(row["target"], profile)):
        return False
    source, target = row["source"], row["target"]
    if any(node["path"] not in selected or (nodes is not None and nodes.get(node["id"]) != node) for node in (source, target)):
        return False
    if candidate:
        return (row["kind"] == "candidate_import" and row["evidence"] == "unconfirmed_lexical_candidate"
                and source["name"] == target["name"] == "<module>")
    return (row["evidence"] == "unique_lexical_not_runtime"
            and ((row["kind"] == "import" and source["name"] == "<module>")
                 or (row["kind"] == "call" and target["name"] != "<module>")))


def _edges(report: Record, nodes: dict[str, Record], profile: DependencyProfile) -> bool:
    selected = set(report["relevant_paths"])
    for key in ("edges", "candidate_edges", "historical_edges"):
        rows = report[key]
        if not _items(rows, _MAX_EDGES):
            return False
        for row in rows:
            if not isinstance(row, dict) or not _edge_shape(row, None if key == "historical_edges" else nodes, selected, profile,
                    candidate=key == "candidate_edges" or (key == "historical_edges" and row.get("kind") == "candidate_import")):
                return False
        if len({canonical(row) for row in rows}) != len(rows):
            return False
    return (len(report["edges"]) + len(report["candidate_edges"]) <= _MAX_EDGES
            and report["test_references"] == [row for row in report["edges"] if is_test_path(row["source"]["path"])])


def _suggestions(report: Record, index: Record, nodes: dict[str, Record]) -> bool:
    if report["suggestions"] != index["suggestions"]:
        return False
    unique = {file["path"] for file in index["files"] if file["unique_module"]}
    for row in index["suggestions"]:
        if row["status"] == "stale":
            continue
        for key in ("source", "target"):
            node = nodes.get(row[key])
            if node is None or node["path"] != row[key + "_path"] or node["path"] not in unique or node["span"] is None:
                return False
            start, end = row[key + "_span"]
            if not node["span"][0] <= start <= end <= node["span"][1]:
                return False
    return True


def _worklist(value: object) -> bool:
    return (isinstance(value, list) and len(value) <= 2 * _MAX_FILES + MAX_CHANGES + 1 and all(
        _row(row, {"path", "reasons"}) and _py_path(row["path"]) and isinstance(row["reasons"], list)
        and all(isinstance(reason, str) and reason in _WORK_REASONS for reason in row["reasons"])
        and row["reasons"] == sorted(set(row["reasons"])) for row in value)
        and len({row["path"] for row in value}) == len(value))


def _other_rows(report: Record) -> bool:
    metrics, regions = report["metrics"], report["unexamined_regions"]
    changes = report["changes"]
    return (_row(metrics, {"read", "parse_attempts", "parsed", "reused"}) and all(_count(n, _MAX_FILES) for n in metrics.values())
            and isinstance(regions, list) and len(regions) <= len(_REGIONS)
            and all(isinstance(region, str) and region in _REGIONS for region in regions)
            and _items(changes, 256) and all(_row(row, {"path", "status"}) and safe_path(row["path"])
                                          and row["status"] in ("added", "modified", "deleted", "type_changed") for row in changes)
            and all(_worklist(report[key]) for key in ("review_worklist", "outside_scope_unexamined")))


def _worklist_coverage(report: Record, index: Record) -> bool:
    selected, affected = set(report["relevant_paths"]), set(report["affected_paths"])
    review = {row["path"]: set(row["reasons"]) for row in report["review_worklist"]}
    outside = {row["path"]: set(row["reasons"]) for row in report["outside_scope_unexamined"]}
    if review.keys() & outside.keys() or not selected <= review.keys():
        return False
    roles = {"potentially_affected", "forward_dependency_context"}
    for path, reasons in review.items():
        expected = ({"potentially_affected"} if path in affected else {"forward_dependency_context"}
                    if path in selected else set())
        if reasons & roles != expected or (path not in selected and not reasons & (_ISSUES | {"candidate_scope_unconfirmed"})):
            return False
    if any(not reasons or not reasons <= _ISSUES for reasons in outside.values()):
        return False
    recorded = {**review, **outside}
    issue_paths = {path for path, reasons in recorded.items() if reasons & _ISSUES}
    if len(issue_paths) != report["coverage"]["uncertain_files"] or not issue_paths <= {file["path"] for file in index["files"]}:
        return False
    # Every issue already present in the pinned file metadata must remain on
    # its own path; a count or a different path cannot stand in for it.
    for file in index["files"]:
        needed = set(file["issues"])
        if not file["unique_module"]:
            needed.add("module_ambiguous")
        if not needed <= recorded.get(file["path"], set()):
            return False
    return True


def _consistent_status(report: Record) -> bool:
    coverage, regions = report["coverage"], report["unexamined_regions"]
    shared = "changed_unexamined" if any(not row["path"].endswith(".py") for row in report["changes"]) else "not_analyzed"
    if coverage["shared_resources"] != shared:
        return False
    incomplete = (any(coverage[key] for key in ("uncertain_files", "filtered", "omitted", "filtered_changes"))
                  or coverage["change_inventory"] == "unconfirmed" or coverage["shared_resources"] == "changed_unexamined"
                  or "focus_not_observed" in regions or any(row["status"] == "stale" for row in report["suggestions"]))
    return report["status"] == ("incomplete" if incomplete else "observed")


def _check_report(report: Record, index: Record, nodes: dict[str, Record], profile: DependencyProfile) -> None:
    if (report["commit"] != index["commit"] or report["tree"] != index["tree"] or not _coverage(report, index)
            or not _source_rows(report, index) or not _paths(report["relevant_paths"]) or not _paths(report["affected_paths"])
            or not set(report["affected_paths"]) <= set(report["relevant_paths"]) or not _other_rows(report)
            or not _worklist_coverage(report, index)):
        raise ValueError("Report metadata unconfirmed.")
    selected = set(report["relevant_paths"])
    expected = sorted((node for node in nodes.values() if node["name"] != "<module>" and node["path"] in selected),
                      key=lambda row: (row["path"], row["name"]))
    if (report["functions"] != expected or not _edges(report, nodes, profile) or not _suggestions(report, index, nodes)
            or not _consistent_status(report)):
        raise ValueError("Report evidence unconfirmed.")


def _pointer(node: Record) -> Record:
    return {"id": node["id"], "path": node["path"], "symbol": node["name"], "span": node["span"]}


def _direction(source: bool, target: bool) -> str:
    return "self" if source and target else "outgoing" if source else "incoming"


def _edge_rows(report: Record, node: Record) -> list[Record]:
    result = []
    for key, category in (("edges", "lexical"), ("candidate_edges", "candidate_context"), ("historical_edges", "historical")):
        for edge in report[key]:
            def matches(endpoint: Record, category: str = category) -> bool:
                if category == "lexical":
                    return endpoint["id"] == node["id"]
                return endpoint["path"] == node["path"] and (category == "candidate_context" or endpoint["name"] == node["name"])
            source, target = matches(edge["source"]), matches(edge["target"])
            if source or target:
                result.append({"category": category, "direction": _direction(source, target), "kind": edge["kind"],
                               "source": _pointer(edge["source"]), "target": _pointer(edge["target"]),
                               "span": edge["span"], "evidence": edge["evidence"],
                               "test_reference": category == "lexical" and is_test_path(edge["source"]["path"])})
    return result


def _suggestion_rows(report: Record, nodes: dict[str, Record], node: Record) -> list[Record]:
    result = []
    for row in report["suggestions"]:
        stale = row["status"] == "stale"
        source, target = (row["source_path"] == node["path"], row["target_path"] == node["path"]) if stale else (
            row["source"] == node["id"], row["target"] == node["id"])
        if not (source or target):
            continue
        endpoints = {key: {"id": row[key], "path": row[key + "_path"],
                           "symbol": None if stale else nodes[row[key]]["name"], "span": row[key + "_span"]} for key in ("source", "target")}
        result.append({"category": "stale_context" if stale else "suggested", "direction": _direction(source, target),
                       "kind": "semantic_suggestion", "evidence": row["evidence"], **endpoints,
                       "evidence_tree": row["tree"], "response_sha256": row["response_sha256"]})
    return result


def _fits(value: Record) -> bool:
    return len(canonical(value)) + 1 <= _MAX_REPLY  # reserve CRLF translation of the single newline


def _bounded(result: Record, rows: list[Record]) -> Record:
    totals = Counter(row["category"] for row in rows)
    counts = {key: {"total": totals[key], "shown": 0} for key in _CATEGORIES}
    result.update(counts=counts, links=[], omitted_rows=len(rows), connection_status="recorded_in_scope" if rows else "no_recorded_connections_in_scope")
    for row in rows[:_MAX_ROWS]:
        result["links"].append(row)
        counts[row["category"]]["shown"] += 1
        result["omitted_rows"] -= 1
        if not _fits(result):
            result["links"].pop()
            counts[row["category"]]["shown"] -= 1
            result["omitted_rows"] += 1
            break
    if result["omitted_rows"] and result["status"] == "observed":
        result.update(status="incomplete", reason="bounded_output")
    return result if _fits(result) else _base("recheck", "response_limit")


def _freshness(repository: LocalGit, commit: str) -> str:
    try:
        return "head_commit_matches_worktree_not_checked" if repository.head_commit() == commit else "historical_commit"
    except _ERRORS:
        return "head_unconfirmed"


def _selection(report: Record, nodes: dict[str, Record], request: DependencyLinksRequest, freshness: str) -> Record:
    source = next((row for row in report["source_observations"] if row["path"] == request.path), None)
    result = {**_base("incomplete", "report_incomplete"), "analyzer": report["analyzer"], "commit": report["commit"], "tree": report["tree"],
              "report_sha256": request.report_sha256, "index_sha256": report["index_sha256"], "freshness": freshness,
              "report_status": report["status"], "base_commit": report["base_commit"], "path": request.path, "symbol": request.symbol,
              "source_status": source["status"] if source else "not_observed", "source_observation": source["source"] if source else None,
              "coverage": {key: report["coverage"][key] for key in ("total", "filtered", "omitted", "parsed", "unparsed", "unreadable", "unsupported", "uncertain_files", "change_inventory", "shared_resources")},
              "unexamined_regions": report["unexamined_regions"],
              "scope_reasons": next((row["reasons"] for row in report["review_worklist"] + report["outside_scope_unexamined"]
                                     if row["path"] == request.path), [])}
    if source is None or source["status"] != "parsed":
        result["reason"] = "path_not_observed" if source is None else "source_" + source["status"]
    elif request.path not in report["relevant_paths"]:
        result["reason"] = "outside_relevant_scope"
    else:
        node = next((row for row in report["functions"] if row["path"] == request.path and row["name"] == request.symbol), None)
        if node is not None:
            result["definition"] = {"id": node["id"], "span": node["span"]}
            if report["status"] == "observed":
                if freshness == "head_unconfirmed":
                    result["reason"] = "head_unconfirmed"
                else:
                    result.update(status="observed", reason="pinned_report_observed")
            rows = _edge_rows(report, node) + _suggestion_rows(report, nodes, node)
            return _bounded(result, rows)
        incomplete = {"function_limit", "ambiguous_function_name", "ambiguous_function_binding",
                      "redacted_or_unsupported_label", "fact_limit", "source_too_complex"}
        result["reason"] = "definitions_incomplete" if incomplete.intersection(result["scope_reasons"]) else "symbol_not_observed"
    return result if _fits(result) else _base("recheck", "response_limit")


def _observe(request: DependencyLinksRequest) -> Record:
    binding, git, scope = _bind(request.repository, request.state_dir)
    if request.project is not None and binding.repository != DirectoryBinding(request.project.path, request.project.device, request.project.inode):
        raise ValueError("Registered project identity changed.")
    if Path(request.report_file).name != f"dependency-report-{request.report_sha256}.json":
        raise ValueError("Report name does not match pin.")
    observed = _read_pin(binding.state, [request.report_file, request.report_sha256], index=False)
    report = decode_local_json(observed.data, max_depth=12)
    profile = profile_for_analyzer(report.get("analyzer")) if isinstance(report, dict) else None
    if not isinstance(report, dict) or profile is None or not _header(report, observed, request, profile):
        raise ValueError("Report header unconfirmed.")
    pin = report["index_sha256"]
    index_path = str(Path(binding.state.path) / f"dependency-map-{pin}.json")
    companion = _read_pin(binding.state, [index_path, pin], index=True)
    if report["index_bytes"] != len(companion.data):
        raise ValueError("Companion size unconfirmed.")
    index = _snapshot_metadata(companion, binding, git, profile=profile)
    nodes = _nodes(index, profile)
    _check_report(report, index, nodes, profile)
    result = _selection(report, nodes, request, _freshness(git, report["commit"]))
    scope.confirm()
    confirm_bound_file(binding.state, request.report_file, observed.stamp)
    confirm_bound_file(binding.state, index_path, companion.stamp)
    binding.confirm()
    return result


def run_operation(operation: str, request: DependencyLinksRequest) -> Record:
    """Fixed typed entry point also used by a local manual caller or a test mock."""
    if operation != OPERATION:
        return _base("recheck", "unsupported_operation")
    if not _valid_request(request):
        return _base("recheck", "invalid_request")
    try:
        return _observe(request)
    except (*_ERRORS, TypeError, KeyError, IndexError):
        return _base("recheck", "report_or_binding_unconfirmed")


def dependency_links_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="pc dependency-links", description="Read one symbol's recorded links from an exact local dependency report.")
    for flag in ("repository", "state-dir", "tree", "path", "symbol"):
        parser.add_argument("--" + flag, action="append", required=True)
    parser.add_argument("--report", action="append", nargs=2, required=True, metavar=("FILE", "SHA256"))
    args = parser.parse_args(argv)
    if any(len(value) != 1 for value in vars(args).values()):
        parser.error("Options must occur once.")
    file, pin = args.report[0]
    request = DependencyLinksRequest(args.repository[0], args.state_dir[0], args.tree[0], file, pin, args.path[0], args.symbol[0])
    if not _valid_request(request):
        parser.error("Expected absolute local paths, exact pins, permitted Python path and exact qualified local symbol.")
    try:
        result = run_operation(OPERATION, request)
    except KeyboardInterrupt:
        return 130
    sys.stdout.write(canonical(result).decode("ascii"))
    return 0 if result["status"] == "observed" else 4
