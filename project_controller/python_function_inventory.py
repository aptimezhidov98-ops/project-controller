"""Read and describe bounded Python definitions from two pinned Git versions."""

import ast
import hashlib
import subprocess
from dataclasses import dataclass

from .advisory_syntax import AdvisorySyntax, read_syntax
from .context_parse_reuse import ContextParseReuse
from .git_change_inventory import ChangedPath, LocalGit
from .python_imports import MAX_TOKENS, parse_python_source

_REGULAR = {"100644", "100755"}
_MAX_FUNCTIONS = 64
_MIN_DUPLICATE_STATEMENTS = 5
_BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.ExceptHandler)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_UNAVAILABLE = (OSError, ValueError, subprocess.SubprocessError)


@dataclass(frozen=True)
class Function:
    line: int
    score: int
    syntax: str
    body_signature: str | None


def _branches(node: ast.AST) -> int:
    if isinstance(node, _BRANCHES):
        return 1
    if isinstance(node, ast.BoolOp):
        return len(node.values) - 1
    if isinstance(node, ast.comprehension):
        return 1 + len(node.ifs)
    if isinstance(node, ast.match_case):
        return 1 + bool(node.guard)
    return 0


def _score(body: list[ast.stmt]) -> int:
    total = 1
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if not isinstance(node, _SCOPES):
            total += _branches(node)
            stack.extend(ast.iter_child_nodes(node))
    return total


def _syntax_digest(tree: ast.AST) -> str:
    return hashlib.sha256(ast.dump(tree).encode("utf-8")).hexdigest()


def _body_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    body = node.body
    first = body[0] if body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        body = body[1:]
    if len(body) < _MIN_DUPLICATE_STATEMENTS or any(
            isinstance(child, _SCOPES) for statement in body for child in ast.walk(statement)):
        return None
    mode = "async" if isinstance(node, ast.AsyncFunctionDef) else "sync"
    return mode + ":" + _syntax_digest(ast.Module(body=body, type_ignores=[]))


@dataclass(frozen=True)
class DefinitionLocation:
    def_line: int
    end_line: int | None
    column: int
    decorators: tuple[tuple[int, int | None], ...]
    conditional: bool


class _Definitions(ast.NodeVisitor):
    def __init__(self, *, with_body: bool, with_locations: bool = False) -> None:
        self._with_body = with_body
        self._with_locations = with_locations
        self._conditional = 0
        self.functions: dict[str, Function] = {}
        self.locations: dict[str, DefinitionLocation] = {}
        self._scope: tuple[str, ...] = ()
        self._seen: set[tuple[str, ...]] = set()
        self.issue: str | None = None

    def generic_visit(self, node: ast.AST) -> None:
        # Functions/classes have their own visitors. A definition reached through
        # another statement is conditional for source selection, without changing
        # the historical complexity and duplication observations.
        conditional = self._with_locations and isinstance(node, ast.stmt)
        self._conditional += conditional
        try:
            super().generic_visit(node)
        finally:
            self._conditional -= conditional

    def _walk_body(self, scope: tuple[str, ...], body: list[ast.stmt]) -> None:
        original = self._scope
        self._scope = scope
        for statement in body:
            if self.issue is not None:
                break
            self.visit(statement)
        self._scope = original

    def _register(self, name: str) -> tuple[str, ...]:
        identity = (*self._scope, name)
        if identity in self._seen:
            self.issue = "ambiguous_function_name"
        self._seen.add(identity)
        return identity

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._walk_body(self._register(node.name), node.body)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if len(self.functions) >= _MAX_FUNCTIONS:
            self.issue = "function_limit"
            return
        identity = self._register(node.name)
        if self.issue is None:
            signature = _body_signature(node) if self._with_body else None
            name = ".".join(identity)
            self.functions[name] = Function(node.lineno, _score(node.body), _syntax_digest(node), signature)
            if self._with_locations:
                self.locations[name] = DefinitionLocation(node.lineno, node.end_lineno, node.col_offset,
                                                          tuple((item.lineno, item.end_lineno) for item in node.decorator_list),
                                                          bool(self._conditional))
            self._walk_body((*identity, "<locals>"), node.body)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)



class _MapDefinitions(_Definitions):
    """Location-only whole-tree visitor for the already bounded map AST."""

    def __init__(self) -> None:
        super().__init__(with_body=False, with_locations=True)

    def generic_visit(self, node: ast.AST) -> None:
        # Only statement-bearing containers can contain definitions in the
        # bounded Python grammar. A deep value expression must not prevent
        # observation of later definitions. Preserve inherited conditional
        # handling; whole-tree binding analysis remains separate.
        if isinstance(node, (ast.Module, ast.stmt, ast.ExceptHandler, ast.match_case)):
            super().generic_visit(node)

    def _walk_body(self, scope: tuple[str, ...], body: list[ast.stmt]) -> None:
        original = self._scope
        self._scope = scope
        for statement in body:
            self.visit(statement)
        self._scope = original

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        identity = self._register(node.name)
        if self.issue is None:
            self.locations[".".join(identity)] = DefinitionLocation(node.lineno, node.end_lineno, node.col_offset,
                                                                    tuple((item.lineno, item.end_lineno) for item in node.decorator_list),
                                                                    bool(self._conditional))
        self._walk_body((*identity, "<locals>"), node.body)


MAP_FUNCTION_LIMIT = 128


def map_definition_locations(tree: ast.Module, *, propagate_memory: bool = False) -> tuple[dict[str, DefinitionLocation], str | None]:
    """Inspect all scoped names before retaining a deterministic safe prefix."""
    result = _MapDefinitions()
    try:
        result.visit(tree)
    except (RecursionError, MemoryError) as error:
        if propagate_memory and isinstance(error, MemoryError):
            raise
        return {}, "source_too_complex"
    if result.issue is not None:
        return {}, result.issue
    names = sorted(result.locations)
    return ({name: result.locations[name] for name in names[:MAP_FUNCTION_LIMIT]},
            "function_limit" if len(names) > MAP_FUNCTION_LIMIT else None)


def _source_definitions(data: bytes, *, max_tokens: int, with_locations: bool) -> tuple[_Definitions, str | None]:
    result = _Definitions(with_body=False, with_locations=with_locations)
    try:
        tree, issues = parse_python_source(data, max_tokens=max_tokens)
        if tree is None:
            return result, min(issues, default="source_unavailable")
        result.visit(tree)
    except (RecursionError, MemoryError):
        return result, "source_too_complex"
    return result, result.issue


def tree_definition_locations(tree: ast.Module) -> tuple[dict[str, DefinitionLocation], str | None]:
    """Use the same bounded definition visitor on an already parsed tree."""
    result = _Definitions(with_body=False, with_locations=True)
    try:
        result.visit(tree)
    except (RecursionError, MemoryError):
        return {}, "source_too_complex"
    return result.locations, result.issue


def definition_locations(data: bytes, *, max_tokens: int) -> tuple[dict[str, DefinitionLocation], str | None]:
    """Locate unambiguous Python functions using the existing bounded visitor."""
    result, issue = _source_definitions(data, max_tokens=max_tokens, with_locations=True)
    return result.locations if issue != "source_too_complex" else {}, issue


def definition_inventory(data: bytes, *, max_tokens: int) -> tuple[dict[str, Function], str | None]:
    """Describe definitions in one already bounded source observation, without reading any paths."""
    result, issue = _source_definitions(data, max_tokens=max_tokens, with_locations=False)
    return result.functions if issue is None else {}, issue


def _definitions(repository: LocalGit, oid: str | None, *, with_body: bool, max_tokens: int,
                 reuse: ContextParseReuse | None, advisory: AdvisorySyntax | None, result_path: str | None = None
                 ) -> tuple[dict[str, Function], str | None]:
    if oid is None:
        return {}, None
    try:
        parse = reuse.fresh if reuse is not None else parse_python_source
        data, tree, issues = read_syntax(repository, oid, max_tokens=max_tokens, advisory=advisory, fresh=parse)
        if tree is None:
            return {}, min(issues, default="source_unavailable")
        result = _Definitions(with_body=with_body)
        result.visit(tree)
        if reuse is not None and result_path is not None and not result.issue:
            reuse.remember_result(result_path, oid, data, tree, max_tokens=max_tokens)
    except _UNAVAILABLE:
        return {}, "source_unavailable"
    except (RecursionError, MemoryError):
        return {}, "source_too_complex"
    return result.functions, result.issue


def _supported_modes(change: ChangedPath) -> bool:
    if change.status == "added":
        return change.result_mode in _REGULAR
    if change.status == "deleted":
        return change.base_mode in _REGULAR
    return change.status == "modified" and change.base_mode == change.result_mode and change.base_mode in _REGULAR



@dataclass(frozen=True)
class FunctionFile:
    path: str
    before: dict[str, Function]
    after: dict[str, Function]
    before_issue: str | None = None
    after_issue: str | None = None
    file_issue: str | None = None


def _read_file(repository: LocalGit, change: ChangedPath, *, with_body: bool, max_tokens: int,
               reuse: ContextParseReuse | None, advisory: AdvisorySyntax | None) -> FunctionFile:
    if not _supported_modes(change):
        return FunctionFile(change.path, {}, {}, file_issue="unsupported_file_change")
    old, old_issue = _definitions(
        repository, None if change.status == "added" else change.base_blob,
        with_body=with_body, max_tokens=max_tokens, reuse=reuse, advisory=advisory)
    new, new_issue = _definitions(
        repository, None if change.status == "deleted" else change.result_blob,
        with_body=with_body, max_tokens=max_tokens, reuse=reuse, advisory=advisory, result_path=change.path)
    return FunctionFile(change.path, old, new, old_issue, new_issue)


def read_function_diffs(repository: LocalGit, changes: list[ChangedPath], *, with_body: bool,
                        max_tokens: int = MAX_TOKENS, reuse: ContextParseReuse | None = None,
                        advisory: AdvisorySyntax | None = None) -> list[FunctionFile]:
    return [_read_file(repository, change, with_body=with_body, max_tokens=max_tokens, reuse=reuse, advisory=advisory)
            for change in changes if change.path.endswith(".py")]
