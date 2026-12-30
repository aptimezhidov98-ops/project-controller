"""Resolve metadata against one complete observed module inventory, lexical only."""

from collections import defaultdict, deque
from dataclasses import dataclass, field

from .context_imports import _module
from .dependency_metadata import (
    COMPACT_PROFILE,
    DependencyLimit,
    DependencyProfile,
    Record,
    canonical,
    safe_module,
    sha,
    span,
)
from .source_paths import is_test_path

_MAX_EDGES = 20000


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
            if module and file["unique_module"] and not conditional and "." not in name:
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

    def possible(self, source: Record, options: list[Record], location: list[int]) -> None:
        for option in options:
            self.add("candidate_import", source, option, location)


def _imports(file: Record, source: Record, modules: dict[str, Record], functions: dict[tuple[str, str], Record],
             possibilities: dict[str, list[Record]], emissions: _Emissions, issues: set[str]) -> None:
    for module, members, location in file["imports"]:
        target = modules.get(module)
        if target is None:
            issues.add("module_unavailable")
            emissions.possible(source, possibilities.get(module, []), location)
            # A missing or ambiguous package parent does not erase a known
            # child-module possibility (including namespace packages).
            for member in members:
                emissions.possible(source, possibilities.get(f"{module}.{member}", []), location)
            if members:
                issues.add("member_unresolved")
            continue
        emissions.add("import", source, target, location)
        for member in members:
            function = functions.get((module, member))
            submodule = modules.get(f"{module}.{member}")
            if function is not None and submodule is None:
                emissions.add("import", source, function, location)
            else:
                # A literal from-import can mean an attribute/re-export or a
                # child module. Preserve candidates without mechanical claims.
                issues.add("member_unresolved")
                emissions.possible(source, possibilities.get(f"{module}.{member}", []), location)


def _calls(file: Record, by_file: dict[tuple[str, str], Record], modules: dict[str, Record],
           functions: dict[tuple[str, str], Record], emissions: _Emissions, issues: set[str]) -> None:
    for name, module, member, location in file["calls"]:
        source = by_file.get((file["path"], name))
        target = functions.get((module, member))
        if source is None or target is None or f"{module}.{member}" in modules:
            issues.add("call_target_unresolved")
            continue
        emissions.add("call", source, target, location)


def resolve(files: list[Record], *, profile: DependencyProfile = COMPACT_PROFILE) -> Graph:
    by_file, modules, functions = _symbols(files, profile)
    issues = {}
    emissions = _Emissions()
    possibilities: dict[str, list[Record]] = defaultdict(list)
    for (path, name), node in by_file.items():
        module = _module(path)
        if name == "<module>" and module and safe_module(module):
            possibilities[module].append(node)
    for file in files:
        label = file["path"]
        reasons = set(file["issues"])
        if not file["unique_module"]:
            reasons.add("module_ambiguous")
        source = by_file.get((label, "<module>"))
        if source is not None:
            _imports(file, source, modules, functions, possibilities, emissions, reasons)
            _calls(file, by_file, modules, functions, emissions, reasons)
        if reasons:
            issues[label] = reasons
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
                     "module_ambiguous", "redacted_or_unsupported_label", "fact_limit", "ambiguous_function_name", "function_limit"}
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


def _within(value: object, node: Record) -> bool:
    position = node["span"]
    return (isinstance(value, list) and span(value) and position is not None
            and position[0] <= value[0] <= value[1] <= position[1])


def semantic_record(row: object, graph: Graph, *, response_pin: str, commit: str, tree: str) -> Record:
    if not isinstance(row, dict) or set(row) != {"source", "target", "evidence", "source_span", "target_span"}:
        raise ValueError("Invalid semantic evidence shape.")
    if not isinstance(row["source"], str) or not isinstance(row["target"], str) or row["evidence"] not in ("manual_source_review", "mock_semantic_review"):
        raise ValueError("Invalid semantic evidence labels.")
    source, target = graph.nodes.get(row["source"]), graph.nodes.get(row["target"])
    if source is None or target is None or not _within(row["source_span"], source) or not _within(row["target_span"], target):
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
