"""Recognize narrow, lexical uses of a pinned import without evaluating Python."""

import ast
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal

from .python_imports import is_dynamic_import_name, resolve_from_import

UseKind = Literal["call", "reference"]
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
_INNER_SCOPE = (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NAMESPACE = {"globals", "locals", "vars", "setattr", "delattr", "__dict__", "_getframe", "__globals__", "__builtins__"}


@dataclass(frozen=True)
class UseHint:
    path: str
    line: int
    symbol: str
    kind: UseKind
    via_alias: bool


@dataclass(frozen=True)
class StaticUses:
    hints: tuple[UseHint, ...] = ()
    unknown: bool = False


@dataclass(frozen=True)
class _ImportedName:
    symbol: str
    via_alias: bool
    position: tuple[int, int]


def _bound_names(node: ast.AST) -> tuple[str, ...]:
    """Inventory competing bindings even in other scopes: do not guess resolution."""
    match node:
        case ast.alias(name=name, asname=alias):
            return (alias or name.partition(".")[0],)
        case ast.Name(id=name, ctx=ast.Store() | ast.Del()):
            return (name,)
        case ast.arg(arg=name) | ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            return (name,)
        case ast.Global(names=names) | ast.Nonlocal(names=names):
            return tuple(names)
        case ast.ExceptHandler(name=str() as name) | ast.MatchAs(name=str() as name) | ast.MatchStar(name=str() as name):
            return (name,)
        case ast.MatchMapping(rest=str() as name):
            return (name,)
    return ()


def _unknown_namespace(node: ast.AST) -> bool:
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name) | ast.alias(name=name):
            return name == "*" or name in _NAMESPACE or is_dynamic_import_name(name)
    return False


@dataclass
class _ImportIndex:
    aliases: dict[str, _ImportedName] = field(default_factory=dict)
    bindings: Counter[str] = field(default_factory=Counter)
    uncertain_import: bool = False
    dynamic: bool = False

    def add_import(self, node: ast.ImportFrom, *, top_level: bool, package: list[str],
                   targets: dict[str, set[str]]) -> None:
        resolved = resolve_from_import(node, package)
        if resolved is None:
            self.uncertain_import = True
            return
        names = targets.get(resolved.module, set())
        for member in node.names:
            if member.name not in names:
                continue
            if top_level:
                self.aliases[member.asname or member.name] = _ImportedName(
                    f"{resolved.module}.{member.name}", member.asname is not None, (node.lineno, node.col_offset))
            else:
                self.uncertain_import = True


def _index(tree: ast.Module, path: str, targets: dict[str, set[str]]) -> _ImportIndex:
    result = _ImportIndex()
    package = path.split("/")[:-1]
    direct = set(tree.body)
    for node in ast.walk(tree):
        result.bindings.update(_bound_names(node))
        if _unknown_namespace(node):
            result.dynamic = True
        if isinstance(node, ast.ImportFrom):
            result.add_import(node, top_level=node in direct, package=package, targets=targets)
    return result


def _plain_values(stmt: ast.stmt) -> Iterator[ast.expr]:
    if isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Return)):
        if stmt.value is not None:
            yield stmt.value
    elif isinstance(stmt, ast.Assert):
        yield stmt.test
        if stmt.msg is not None:
            yield stmt.msg


def _eligible_names(tree: ast.Module) -> dict[ast.Name, UseKind]:
    """Only immediate statements in the module or its top-level function bodies."""
    result: dict[ast.Name, UseKind] = {}
    pending: list[ast.AST] = []
    for statement in tree.body:
        body = statement.body if isinstance(statement, _FUNCTION) else [statement]
        for plain in body:
            pending.extend(_plain_values(plain))
    while pending:
        node = pending.pop()
        if isinstance(node, _INNER_SCOPE):
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            result[node.func] = "call"
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            result.setdefault(node, "reference")
        pending.extend(ast.iter_child_nodes(node))
    return result


def inspect_static_uses(tree: ast.Module, path: str, targets: dict[str, set[str]], *,
                        import_uncertain: bool = False) -> StaticUses:
    """Return one earliest location for each target, observation kind and alias flag."""
    index = _index(tree, path, targets)
    if index.dynamic or import_uncertain:
        return StaticUses(unknown=True)
    visible = {name: binding for name, binding in index.aliases.items() if index.bindings[name] == 1}
    unknown = index.uncertain_import or len(visible) != len(index.aliases)
    if not visible:
        return StaticUses(unknown=unknown)
    eligible = _eligible_names(tree)
    first: dict[tuple[str, UseKind, bool], int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
            continue
        binding = visible.get(node.id)
        if binding is None:
            continue
        kind = eligible.get(node)
        if kind is None or (node.lineno, node.col_offset) <= binding.position:
            unknown = True
            continue
        key = binding.symbol, kind, binding.via_alias
        first[key] = min(node.lineno, first.get(key, node.lineno))
    return StaticUses(tuple(UseHint(path, first[key], *key) for key in sorted(first)), unknown)
