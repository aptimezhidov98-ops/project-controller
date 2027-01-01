"""Read-only, site-specific refutation of a Python lexical call. No execution or permission."""

import ast
from collections import Counter
from dataclasses import dataclass, field

from .dependency_graph import _node
from .dependency_metadata import PROFILES, DependencyProfile, Record
from .git_change_inventory import LocalGit, git_blob_digest
from .python_compilation import compile_candidate, current_compiler_target
from .python_imports import MAX_TOKENS, parse_python_source
from .quality_report import MAX_SOURCE_BYTES

VERIFIER = "python-private-global-at-site-v1"
REASON = "class_private_name_mangled"
# This optional view never increases the normal parser's input budgets. Larger
# inputs remain visible as raw facts, including in the large-file map profile.
MAX_SITE_ROWS = 128
_Position = tuple[str, int, int]
_SAFE = (ast.Module, ast.FunctionDef, ast.ClassDef, ast.arguments, ast.arg, ast.Pass, ast.Return,
         ast.Expr, ast.Constant, ast.Call, ast.Name, ast.Load)


@dataclass(frozen=True)
class Site:
    source: Record
    original: Record
    replacement: Record
    span: list[int]
    columns: list[int]

    def diagnostic(self) -> Record:
        return {"source": self.source["id"], "target": self.original["id"],
                "replacement": self.replacement["id"], "span": self.span, "columns_utf8": self.columns,
                "reason": REASON, "claim": "direct_lexical_binding_at_site"}


@dataclass
class Verdict:
    status: str
    sites: dict[_Position, Site] = field(default_factory=dict)

    def at(self, edge: Record) -> Site | None:
        site = self.sites.get(_key(edge))
        return site if (site and edge["kind"] == "call" and edge["source"] == site.source
                        and edge["target"] == site.original) else None


def _key(edge: Record) -> _Position:
    return edge["source"]["id"], *edge["span"]


def _eligible(edge: Record, path: str) -> bool:
    source, target = edge["source"], edge["target"]
    return (edge["kind"] == "call" and source["path"] == target["path"] == path
            and source["name"].count(".") == 1 and target["name"].startswith("__")
            and not target["name"].endswith("__"))


def _plain_function(fn: ast.FunctionDef) -> bool:
    args = fn.args
    return (not fn.decorator_list and not fn.returns and not args.defaults and not any(args.kw_defaults)
            and all(a is None or a.annotation is None for a in
                    (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg))
            and all(isinstance(s, (ast.Pass, ast.Return, ast.Expr)) for s in fn.body))


def _closed_calls(tree: ast.Module, functions: list[tuple[str, ast.FunctionDef]]) -> bool:
    module_names = {fn.name for cls, fn in functions if not cls}
    # This proof rule deliberately recognizes a small closed syntax, not Python
    # dynamic dispatch or the value of a global at runtime.
    return all(isinstance(call.func, ast.Name) and call.func.id in module_names
               for call in ast.walk(tree) if isinstance(call, ast.Call))


def _catalog(tree: ast.Module, file: Record, profile: DependencyProfile
             ) -> tuple[dict[str, Record], list[tuple[str, ast.FunctionDef]]] | None:
    if any(not isinstance(node, _SAFE) for node in ast.walk(tree)):
        return None
    declarations = [s.name for s in tree.body if isinstance(s, (ast.ClassDef, ast.FunctionDef))]
    if len(set(declarations)) != len(tree.body):
        return None
    functions: list[tuple[str, ast.FunctionDef]] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef):
            functions.append(("", stmt))
        elif isinstance(stmt, ast.ClassDef) and not (stmt.bases or stmt.keywords or stmt.decorator_list):
            if not all(isinstance(member, ast.FunctionDef) for member in stmt.body):
                return None
            functions.extend((stmt.name, member) for member in stmt.body if isinstance(member, ast.FunctionDef))
        else:
            return None
    if not _closed_calls(tree, functions) or not all(_plain_function(fn) for _, fn in functions):
        return None
    names = [(cls + "." + fn.name if cls else fn.name, fn.lineno, fn.end_lineno or fn.lineno) for cls, fn in functions]
    if len({name for name, _, _ in names}) != len(names):
        return None
    if sorted([name, start, end, False] for name, start, end in names) != file["functions"]:
        return None
    return ({name: _node(file, name, [start, end], profile=profile) for name, start, end in names},
            [(cls, fn) for cls, fn in functions if cls])


def _method_sites(cls: str, fn: ast.FunctionDef, nodes: dict[str, Record]) -> dict[_Position, Site]:
    source = nodes[cls + "." + fn.name]
    calls = [node for stmt in fn.body for node in ast.walk(stmt) if isinstance(node, ast.Call)]
    spans = Counter((call.lineno, call.end_lineno) for call in calls)
    params = {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}
    result = {}
    for call in calls:
        end = call.end_lineno
        if not isinstance(call.func, ast.Name) or end is None or call.end_col_offset is None:
            continue
        name = call.func.id
        alternate = "_" + cls.lstrip("_") + name
        if (not cls.lstrip("_") or not name.startswith("__") or name.endswith("__") or name not in nodes
                or alternate not in nodes or {name, alternate} & params or spans[call.lineno, end] != 1):
            continue
        result[(source["id"], call.lineno, end)] = Site(source, nodes[name], nodes[alternate], [call.lineno, end],
                                                       [call.col_offset, call.end_col_offset])
    return result


def _verify(tree: ast.Module, file: Record, profile: DependencyProfile, rows: list[Record]) -> Verdict:
    catalog = _catalog(tree, file, profile)
    target = current_compiler_target()
    if catalog is None or target is None or compile_candidate(tree, target)["status"] != "compiled":
        return Verdict("unverified_scope")
    nodes, methods = catalog
    candidates = {key: site for cls, fn in methods for key, site in _method_sites(cls, fn, nodes).items()}
    sites: dict[_Position, Site] = {}
    for edge in rows:
        key = _key(edge)
        site = candidates.get(key)
        if site is not None and edge["kind"] == "call":
            if edge["source"] != site.source or edge["target"] != site.original or key in sites:
                return Verdict("conflicting_evidence")
            sites[key] = site
    return Verdict("checked" if sites else "not_established", sites)


def verify(file: Record | None, rows: list[Record], profile: DependencyProfile, git: LocalGit) -> Verdict:
    """Rows are the selected file's raw emissions before symbol selection, never an execution trace."""
    if file is None or len(rows) > MAX_SITE_ROWS or profile not in PROFILES.values():
        return Verdict("unverified_scope")
    if not any(_eligible(edge, file["path"]) for edge in rows):
        return Verdict("not_established")
    if file["status"] != "parsed" or not file["unique_module"] or file["issues"] or not file["blob"]:
        return Verdict("incomplete_evidence")
    try:
        # The verified inventory pins this path and blob. Do not read the worktree.
        data = git.blob(file["blob"], MAX_SOURCE_BYTES)
    except (ValueError, OSError):
        return Verdict("source_unavailable_or_over_limit")
    if git_blob_digest(data).hex() != file["blob"]:
        return Verdict("conflicting_evidence")
    tree, _ = parse_python_source(data, max_tokens=min(profile.max_tokens, MAX_TOKENS))
    try:
        return _verify(tree, file, profile, rows) if tree is not None else Verdict("unverified_scope")
    except (MemoryError, RecursionError):
        return Verdict("unverified_scope")
