"""Resolve metadata against one complete observed module inventory, lexical only."""

from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field

from .context_imports import _module
from .dependency_metadata import (
    COMPACT_PROFILE,
    LARGE_ISSUES,
    DependencyLimit,
    DependencyProfile,
    Record,
    canonical,
    safe_module,
    safe_name,
    safe_path,
    sha,
    span,
)
from .git_change_inventory import exact_oid
from .source_paths import is_test_path

_MAX_EDGES = 20000
_NODE_KEYS = {"id", "path", "blob", "name", "qualified_name", "span"}
_EDGE_KEYS = {"kind", "source", "target", "span", "evidence"}


@dataclass(frozen=True)
class Graph:
    nodes: dict[str, Record]
    edges: list[Record]
    candidates: list[Record]
    issues: dict[str, set[str]]


def _node(file: Record, name: str, location: list[int] | None, *, profile: DependencyProfile = COMPACT_PROFILE) -> Record:
    identity = sha(canonical([profile.analyzer, file["path"], file["blob"], name, location]))
    module = _module(file["path"])
    qualified = (module if name == "<module>" else f"{module}.{name}") if module and safe_module(module) else None
    return {"id": identity, "path": file["path"], "blob": file["blob"], "name": name, "qualified_name": qualified,
            "span": location}


def _node_shape(row: Record, profile: DependencyProfile) -> bool:
    return (isinstance(row, dict) and set(row) == _NODE_KEYS and safe_path(row["path"])
            and row["path"].endswith(".py") and exact_oid(row["blob"])
            and ((row["name"] == "<module>" and row["span"] is None) or (safe_name(row["name"]) and span(row["span"], profile)))
            and row == _node(row, row["name"], row["span"], profile=profile))


def _valid_edge(row: Record, profile: DependencyProfile, *, candidate: bool) -> bool:
    if not (isinstance(row, dict) and set(row) == _EDGE_KEYS and span(row["span"], profile) and _node_shape(row["source"], profile) and _node_shape(row["target"], profile)):
        return False
    source, target = row["source"], row["target"]
    if candidate:
        return (row["kind"] == "candidate_import" and row["evidence"] == "unconfirmed_lexical_candidate"
                and source["name"] == target["name"] == "<module>")
    if profile.scoped_calls and row["kind"] == "call" and "." in target["name"]:
        if source["path"] != target["path"] or "<locals>" not in target["name"].split("."):
            return False
    return (row["evidence"] == "unique_lexical_not_runtime"
            and ((row["kind"] == "import" and source["name"] == "<module>")
                 or (row["kind"] == "call" and target["name"] != "<module>")))


def _edge(kind: str, source: Record, target: Record, location: list[int]) -> Record:
    return {"kind": kind, "source": source, "target": target, "span": location,
            "evidence": "unique_lexical_not_runtime"}


def _symbols(files: list[Record], profile: DependencyProfile) -> tuple[dict[tuple[str, str], Record], dict[str, Record], dict[tuple[str, str], Record]]:
    by_file = {}
    modules = {}
    functions = {}
    for file in files:
        if file["blob"] is None:
            continue
        label = file["path"]
        module = _module(label)
        top = _node(file, "<module>", None, profile=profile)
        by_file[label, "<module>"] = top
        if module and safe_module(module) and file["unique_module"]:
            modules[module] = top
        for name, start, end, conditional in file["functions"]:
            function = _node(file, name, [start, end], profile=profile)
            by_file[label, name] = function
            if module and file["unique_module"] and not conditional and ("." not in name or (profile.scoped_calls and "<locals>" in name.split("."))):
                functions[module, name] = function
    return by_file, modules, functions


def _candidate(source: Record, target: Record, location: list[int]) -> Record:
    return {"kind": "candidate_import", "source": source, "target": target, "span": location,
            "evidence": "unconfirmed_lexical_candidate"}


@dataclass
class _Emissions:
    """One raw graph budget, before canonical deduplication."""

    edges: list[Record] = field(default_factory=list)
    candidates: list[Record] = field(default_factory=list)

    def add(self, kind: str, source: Record, target: Record, location: list[int]) -> None:
        if len(self.edges) + len(self.candidates) >= _MAX_EDGES:
            raise DependencyLimit("Dependency edge limit exceeded.")
        if kind == "candidate_import":
            self.candidates.append(_candidate(source, target, location))
        else:
            self.edges.append(_edge(kind, source, target, location))


@dataclass(frozen=True)
class _Targets:
    module: Callable[[str], Record | None]
    function: Callable[[tuple[str, str]], Record | None]
    options: Callable[[str], list[Record]]
    conflicts: Callable[[str], bool]


_Add = Callable[[str, Record, Record, list[int]], None]


def _imports(file: Record, source: Record, targets: _Targets, add: _Add, issues: set[str]) -> None:
    def possible(module: str, position: list[int]) -> None:
        for option in targets.options(module):
            add("candidate_import", source, option, position)

    for module, members, location in file["imports"]:
        target = targets.module(module)
        if target is None:
            issues.add("module_unavailable")
            possible(module, location)
            # A missing or ambiguous package parent does not erase a known
            # child-module possibility (including namespace packages).
            for member in members:
                possible(f"{module}.{member}", location)
            if members:
                issues.add("member_unresolved")
            continue
        add("import", source, target, location)
        for member in members:
            function = targets.function((module, member))
            if function is not None and not targets.conflicts(f"{module}.{member}"):
                add("import", source, function, location)
            else:
                # A literal from-import can mean an attribute/re-export or a
                # child module. Preserve candidates without mechanical claims.
                issues.add("member_unresolved")
                possible(f"{module}.{member}", location)


def _calls(file: Record, by_file: dict[tuple[str, str], Record], targets: _Targets,
           add: _Add, issues: set[str]) -> None:
    for name, module, member, location in file["calls"]:
        source = by_file.get((file["path"], name))
        target = targets.function((module, member))
        if source is None or target is None or targets.conflicts(f"{module}.{member}"):
            issues.add("call_target_unresolved")
            continue
        add("call", source, target, location)


def _resolve_file(file: Record, by_file: dict[tuple[str, str], Record], targets: _Targets, add: _Add) -> set[str]:
    reasons = set(file["issues"])
    if not file["unique_module"]:
        reasons.add("module_ambiguous")
    source = by_file.get((file["path"], "<module>"))
    if source is not None:
        _imports(file, source, targets, add, reasons)
        _calls(file, by_file, targets, add, reasons)
    return reasons


def resolve(files: list[Record], *, profile: DependencyProfile = COMPACT_PROFILE) -> Graph:
    by_file, modules, functions = _symbols(files, profile)
    issues = {}
    emissions = _Emissions()
    possibilities: dict[str, list[Record]] = defaultdict(list)
    for (path, name), node in by_file.items():
        module = _module(path)
        if name == "<module>" and module and safe_module(module):
            possibilities[module].append(node)
    targets = _Targets(modules.get, functions.get, lambda key: possibilities.get(key, []), modules.__contains__)
    for file in files:
        reasons = _resolve_file(file, by_file, targets, emissions.add)
        if reasons:
            issues[file["path"]] = reasons
    def distinct(values: list[Record]) -> list[Record]:
        rows = {canonical(edge): edge for edge in values}
        return [rows[key] for key in sorted(rows)]
    return Graph({node["id"]: node for node in by_file.values()}, distinct(emissions.edges), distinct(emissions.candidates), issues)


def closure(edges: list[Record], seeds: set[str], *, reverse: bool) -> set[str]:
    adjacent: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        source, target = edge["source"]["path"], edge["target"]["path"]
        if reverse:
            source, target = target, source
        adjacent[source].add(target)
    found = set(seeds)
    pending = deque(sorted(seeds))
    while pending:
        for neighbor in sorted(adjacent[pending.popleft()] - found):
            found.add(neighbor)
            pending.append(neighbor)
    return found


def relevant(current: Graph, previous: Graph | None, seeds: set[str]) -> tuple[set[str], set[str]]:
    edges = current.edges + current.candidates + (previous.edges + previous.candidates if previous else [])
    affected = closure(edges, seeds, reverse=True)
    return affected, closure(edges, affected, reverse=False)


def graph_digest(files: list[Record], graph: Graph, counts: Record) -> str:
    return sha(canonical({"files": files, "edges": graph.edges, "candidates": graph.candidates, "issues": {k: sorted(v) for k, v in graph.issues.items()}, "counts": counts}))


def project_view(graph: Graph, previous: Graph | None, selected: set[str], affected: set[str]) -> Record:
    edges = [edge for edge in graph.edges if edge["source"]["path"] in selected and edge["target"]["path"] in selected]
    nodes = sorted((node for node in graph.nodes.values() if node["path"] in selected and node["name"] != "<module>"),
                   key=lambda row: (row["path"], row["name"]))
    candidates = [edge for edge in graph.candidates if edge["source"]["path"] in selected and edge["target"]["path"] in selected]
    live = {canonical(edge) for edge in edges + candidates}
    historical = [edge for edge in previous.edges + previous.candidates if edge["source"]["path"] in selected and edge["target"]["path"] in selected
                  and canonical(edge) not in live] if previous else []
    # Every mechanically selected region needs semantic review, even if it has
    # no unresolved lexical edges. Unknown regions remain separate candidates.
    broad_unknown = {"unsupported_entry", "read_unavailable_or_size_limit", "unparseable_source", "unsupported_source",
                     "source_too_complex", "dynamic_import_unresolved", "wildcard_import_unresolved", "relative_import_unresolved",
                     "module_ambiguous", "redacted_or_unsupported_label", "fact_limit", "ambiguous_function_name", "function_limit"} | LARGE_ISSUES
    candidates_outside = {path for path, reasons in graph.issues.items() if reasons & broad_unknown}
    worklist = {path: set(graph.issues.get(path, set())) for path in selected | candidates_outside}
    outside = [{"path": path, "reasons": sorted(reasons)} for path, reasons in sorted(graph.issues.items()) if path not in worklist]
    for path in selected:
        worklist[path].add("potentially_affected" if path in affected else "forward_dependency_context")
    return {"relevant_paths": sorted(selected), "affected_paths": sorted(affected), "edges": edges,
            "historical_edges": historical, "candidate_edges": candidates, "functions": nodes,
            "test_references": [edge for edge in edges if is_test_path(edge["source"]["path"])],
            "review_worklist": [{"path": path, "reasons": sorted(reasons)} for path, reasons in sorted(worklist.items())],
            "outside_scope_unexamined": outside}


def _within(value: object, node: Record, profile: DependencyProfile) -> bool:
    position = node["span"]
    return (isinstance(value, list) and span(value, profile) and position is not None
            and position[0] <= value[0] <= value[1] <= position[1])


def semantic_record(row: object, graph: Graph, *, response_pin: str, commit: str, tree: str,
                    profile: DependencyProfile = COMPACT_PROFILE) -> Record:
    if not isinstance(row, dict) or set(row) != {"source", "target", "evidence", "source_span", "target_span"}:
        raise ValueError("Invalid semantic evidence shape.")
    if not isinstance(row["source"], str) or not isinstance(row["target"], str) or row["evidence"] not in ("manual_source_review", "mock_semantic_review"):
        raise ValueError("Invalid semantic evidence labels.")
    source, target = graph.nodes.get(row["source"]), graph.nodes.get(row["target"])
    if source is None or target is None or not _within(row["source_span"], source, profile) or not _within(row["target_span"], target, profile):
        raise ValueError("Semantic endpoints not confirmed.")
    if any("module_ambiguous" in graph.issues.get(node["path"], set()) for node in (source, target)):
        raise ValueError("Semantic endpoints not unique.")
    return {**row, "source_path": source["path"], "target_path": target["path"], "status": "suggested",
            "response_sha256": response_pin, "commit": commit, "tree": tree}


def carry_suggestions(prior: list[Record], graph: Graph, affected: set[str]) -> list[Record]:
    result = []
    for row in prior:
        paths = {row["source_path"], row["target_path"]}
        stale = (row["status"] == "stale" or row["source"] not in graph.nodes or row["target"] not in graph.nodes
                 or bool(paths & affected) or any("module_ambiguous" in graph.issues.get(path, set()) for path in paths))
        result.append({**row, "status": "stale" if stale else "suggested"})
    return result
