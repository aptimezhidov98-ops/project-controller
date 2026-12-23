"""Observe narrow Hypothesis declaration syntax in one explicitly pinned Git blob."""

import ast
import json
import subprocess
import warnings
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from time import monotonic
from typing import Literal, TypedDict

from .git_change_inventory import LocalGit, exact_oid, git_blob_digest
from .handoff import looks_sensitive
from .local_file import validate_local_path
from .python_call_hints import bound_names, unknown_namespace
from .python_imports import CONTEXT_MAX_TOKENS, parse_python_source
from .quality_report import MAX_SOURCE_BYTES
from .source_paths import bounded_label, is_test_path, permitted_source_path

_MAX_CASES = 64
_MAX_WIRE_BYTES = 16 * 1024
_Function = ast.FunctionDef | ast.AsyncFunctionDef
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
Detection = Literal["declared", "none_in_supported_forms", "partial", "unknown"]


@dataclass(frozen=True)
class PropertySelection:
    repository: str
    commit: str
    path: str

    def __post_init__(self) -> None:
        validate_local_path(self.repository)
        if not (bounded_label(self.repository, 4096) and exact_oid(self.commit)
                and permitted_source_path(self.path) and is_test_path(self.path)):
            raise ValueError("Invalid selected test file.")


class PropertyCase(TypedDict):
    id: str
    def_line: int


class PropertyReport(TypedDict):
    schema: Literal["property_tests/v1"]
    language: Literal["python"]
    tool: Literal["hypothesis"]
    commit: str | None
    tree: str | None
    blob: str | None
    path: str | None
    detection: Detection
    reason: str
    cases: list[PropertyCase]
    execution: Literal["not_observed"]
    tool_availability: Literal["not_observed"]
    acceptance: Literal["not_evaluated"]


class _Ambiguous(ValueError):
    """Fixed diagnostic only; withhold the file's cases rather than guessing."""


@dataclass(frozen=True)
class _Alias:
    is_module: bool
    line: int


def _guarded_imports(block: ast.Try) -> bool:
    if block.orelse or block.finalbody or len(block.handlers) != 1:
        return False
    handler = block.handlers[0]
    return (isinstance(handler.type, ast.Name) and handler.type.id == "ModuleNotFoundError"
            and isinstance(handler.body[-1], ast.Raise)
            and all(isinstance(item, (ast.Import, ast.ImportFrom)) for item in block.body))


def _imports(node: ast.AST) -> Iterator[tuple[str, _Alias]]:
    if isinstance(node, ast.Import):
        for name in node.names:
            if name.name.startswith("hypothesis.") and name.asname is None:
                raise _Ambiguous("indirect_import")
            if name.name == "hypothesis":
                yield name.asname or name.name, _Alias(True, node.lineno)
    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "hypothesis":
        for name in node.names:
            if name.name == "given":
                yield name.asname or name.name, _Alias(False, node.lineno)


def _without_binding(nodes: list[ast.AST], direct: set[ast.stmt], bindings: Counter[str]) -> bool:
    """Only an earlier, unambiguous module import can explain a canonical spelling here."""
    visible = {name: stmt.lineno for stmt in direct if isinstance(stmt, (ast.Import, ast.ImportFrom))
               for alias in stmt.names for name in bound_names(alias) if bindings[name] == 1}
    for node in nodes:
        if not isinstance(node, _FUNCTIONS):
            continue
        for expr in node.decorator_list:
            match expr:
                case (ast.Call(func=ast.Name(id="given") as root)
                      | ast.Call(func=ast.Attribute(value=ast.Name(id="hypothesis") as root, attr="given"))):
                    imported_at = visible.get(root.id)
                    if imported_at is None or imported_at >= root.lineno:
                        return True
    return False


def _aliases(tree: ast.Module, nodes: list[ast.AST]) -> dict[str, _Alias]:
    direct = set(tree.body)
    for statement in tree.body:
        if isinstance(statement, ast.Try) and _guarded_imports(statement):
            direct.update(statement.body)
    bindings = Counter(name for node in nodes for name in bound_names(node))
    if _without_binding(nodes, direct, bindings):
        raise _Ambiguous("missing_import")
    aliases = {}
    for node in nodes:
        if unknown_namespace(node):
            raise _Ambiguous("namespace_unverified")
        for name, origin in _imports(node):
            if node not in direct or bindings[name] != 1:
                raise _Ambiguous("ambiguous_import")
            aliases[name] = origin
    return aliases


def _suite_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Visit this suite and definition headers, but not another suite's body."""
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            # Defaults, bases, annotations and decorators are in the enclosing suite.
            stack.extend(child for child in ast.iter_child_nodes(node) if not isinstance(child, ast.stmt))
        elif isinstance(node, ast.Lambda):
            stack.append(node.args)
        else:
            stack.extend(ast.iter_child_nodes(node))


def _scope_names(body: list[ast.stmt]) -> Counter[str]:
    return Counter(name for node in _suite_nodes(body) if not isinstance(node, ast.arg)
                   for name in bound_names(node))


def _written_globals(body: list[ast.stmt]) -> Iterator[str]:
    """Pair a global directive with an actual write in its own suite only."""
    pending = [body]
    while pending:
        declared: set[str] = set()
        written: set[str] = set()
        for node in _suite_nodes(pending.pop()):
            if isinstance(node, ast.ClassDef):
                pending.append(node.body)  # Class suites run on definition; function suites do not.
            if isinstance(node, ast.Global):
                declared.update(node.names)
            elif not isinstance(node, (ast.arg, ast.Nonlocal)):
                written.update(bound_names(node))
        yield from declared & written


def _direct_functions(tree: ast.Module, nodes: list[ast.AST]) -> dict[_Function, str]:
    written_members = {(node.value.id, node.attr) for node in nodes if isinstance(node, ast.Attribute)
                       and isinstance(node.value, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))}
    counts = _scope_names(tree.body)
    counts.update(_written_globals(tree.body))
    result: dict[_Function, str] = {}
    for node in tree.body:
        if isinstance(node, _FUNCTIONS) and counts[node.name] == 1:
            result[node] = node.name
        elif isinstance(node, ast.ClassDef) and counts[node.name] == 1:
            methods = _scope_names(node.body)
            for item in node.body:
                if isinstance(item, _FUNCTIONS) and methods[item.name] == 1 and (node.name, item.name) not in written_members:
                    result[item] = f"{node.name}.{item.name}"
    return result


def _decorator_name(expr: ast.expr, aliases: dict[str, _Alias]) -> ast.Name | None:
    if not isinstance(expr, ast.Call):
        return None
    func = expr.func
    if isinstance(func, ast.Name):
        root, module = func, False
    elif isinstance(func, ast.Attribute) and func.attr == "given" and isinstance(func.value, ast.Name):
        root, module = func.value, True
    else:
        return None
    origin = aliases.get(root.id)
    if origin is None or origin.is_module != module:
        return None
    if origin.line >= root.lineno:
        raise _Ambiguous("import_order_unverified")
    return root


def _cases(tree: ast.Module, nodes: list[ast.AST], aliases: dict[str, _Alias]) -> list[PropertyCase]:
    names = _direct_functions(tree, nodes)
    consumed: set[ast.Name] = set()
    cases: list[PropertyCase] = []
    for node in nodes:
        if not isinstance(node, _FUNCTIONS):
            continue
        matches = [root for expr in node.decorator_list if (root := _decorator_name(expr, aliases)) is not None]
        if not matches:
            continue
        name = names.get(node)
        if not name or not node.name.startswith("test_") or not bounded_label(name, 512) or looks_sensitive(name):
            raise _Ambiguous("unsupported_definition")
        consumed.update(matches)
        cases.append({"id": name, "def_line": node.lineno})
    # A module can also supply normal Hypothesis settings and strategy values.
    consumed.update(node.value for node in nodes if isinstance(node, ast.Attribute)
                    and isinstance(node.ctx, ast.Load) and isinstance(node.value, ast.Name)
                    and node.attr in ("settings", "strategies")
                    and node.value.id in aliases and aliases[node.value.id].is_module)
    if any(isinstance(node, ast.Name) and node.id in aliases and node not in consumed for node in nodes):
        raise _Ambiguous("unsupported_alias_use")
    return sorted(cases, key=lambda case: case["def_line"])


def _detect(data: bytes) -> tuple[Detection, str, list[PropertyCase]]:
    tree, issues = parse_python_source(data, max_tokens=CONTEXT_MAX_TOKENS)
    if tree is None:
        return "unknown", min(issues, default="source_unavailable"), []
    # ast.parse accepts some invalid declarations. Validate compiler semantics on
    # the already bounded AST; discard the code object without executing or saving it.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            compile(tree, "<selected-test>", "exec", dont_inherit=True, optimize=0)
    except (SyntaxError, ValueError, OverflowError):
        return "unknown", "invalid_python", []
    except (MemoryError, RecursionError):
        return "unknown", "source_too_complex", []
    nodes = list(ast.walk(tree))
    try:
        cases = _cases(tree, nodes, _aliases(tree, nodes))
    except _Ambiguous as error:
        return "partial", str(error), []
    if len(cases) > _MAX_CASES:
        return "unknown", "record_limit", []
    if cases:
        return "declared", "supported_syntax", cases
    return "none_in_supported_forms", "no_supported_declaration", []


def _unknown(reason: str) -> PropertyReport:
    return {"schema": "property_tests/v1", "language": "python", "tool": "hypothesis",
            "commit": None, "tree": None, "blob": None, "path": None,
            "detection": "unknown", "reason": reason, "cases": [],
            "execution": "not_observed", "tool_availability": "not_observed", "acceptance": "not_evaluated"}


def observe_properties(selected: PropertySelection) -> PropertyReport:
    try:
        repository = LocalGit(selected.repository)
        tree = repository.tree(selected.commit)
        blob = repository.regular_blob_at(tree, selected.path)
        data = repository.blob(blob, MAX_SOURCE_BYTES)
    except (OSError, ValueError, subprocess.SubprocessError):
        return _unknown("local_git_unverified")
    if len(data) > MAX_SOURCE_BYTES or git_blob_digest(data).hex() != blob:
        return _unknown("blob_unverified")
    report = _unknown("source_unavailable")
    report["commit"], report["tree"], report["blob"], report["path"] = selected.commit, tree, blob, selected.path
    report["detection"], report["reason"], report["cases"] = _detect(data)
    if monotonic() >= repository.deadline:
        return _unknown("deadline")
    return report


def render_report(report: PropertyReport) -> tuple[str, int]:
    encoded = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
    if len(encoded) + 2 > _MAX_WIRE_BYTES:
        return json.dumps(_unknown("output_limit"), separators=(",", ":")), 4
    return encoded, 0 if report["detection"] in ("declared", "none_in_supported_forms") else 4
