"""Conservative lexical scopes and reachable call occurrences on an admitted AST.

No Python source is executed. Bindings are collected over each whole lexical
scope, including conditional assignments; only direct, unique declarations
can identify a callable. Literal control flow only removes provably dead code.
"""

import ast
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from .python_call_hints import bound_names, unknown_namespace

_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
_INNER_SCOPE = (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
Position = tuple[int, int]
Alias = tuple[str, str, Position]


def position(node: ast.AST) -> Position:
    return getattr(node, "lineno", 0), getattr(node, "col_offset", 0)


@dataclass(eq=False)
class Scope:
    prefix: tuple[str, ...]
    parent: "Scope | None"
    kind: str
    source: str | None
    bindings: Counter[str] = field(default_factory=Counter)
    aliases: dict[str, Alias] = field(default_factory=dict)
    definitions: dict[str, tuple[str, Position]] = field(default_factory=dict)

    def defining(self, name: str) -> "Scope | None":
        scope: Scope | None = self
        while scope is not None and not scope.bindings[name]:
            scope = scope.parent
        return scope


def _header(node: ast.FunctionDef | ast.AsyncFunctionDef, scope: Scope) -> Iterator[ast.AST]:
    args = node.args
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
        if arg is not None:
            scope.bindings[arg.arg] += 1
            if arg.annotation is not None:
                yield arg.annotation
    yield from args.defaults
    yield from (item for item in args.kw_defaults if item is not None)
    yield from node.decorator_list
    if node.returns is not None:
        yield node.returns


def _view_name(node: ast.comprehension) -> ast.Name | None:
    # Narrow reflective exception: the builtin vars of one explicit named
    # object, used only as a values() iteration view, not an escaped dict.
    # An unshadowed name is checked after indexing all bindings.
    view = node.iter
    if not (isinstance(view, ast.Call) and not view.args and not view.keywords
            and isinstance(view.func, ast.Attribute) and view.func.attr == "values"):
        return None
    base = view.func.value
    if (isinstance(base, ast.Call) and isinstance(base.func, ast.Name) and base.func.id == "vars"
            and len(base.args) == 1 and isinstance(base.args[0], ast.Name) and not base.keywords):
        return base.func
    return None


def _alias_pairs(node: ast.AST) -> Iterator[tuple[str, tuple[str, ...], str]]:
    # These are mutation-taint connections only, never inferred call targets.
    value: ast.expr | None
    if isinstance(node, ast.Assign):
        value, targets = node.value, node.targets
    elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
        value, targets = node.value, [node.target]
    else:
        return
    if value is None:
        return
    pending = [(value, target) for target in targets]
    while pending:
        source, target = pending.pop()
        if isinstance(source, ast.Name) and isinstance(target, ast.Name):
            yield source.id, (), target.id
        elif isinstance(source, ast.Attribute) and isinstance(target, ast.Name):
            attribute = _attribute_path(source)
            if attribute is not None:
                yield (*attribute, target.id)
        elif (isinstance(source, (ast.List, ast.Tuple)) and isinstance(target, (ast.List, ast.Tuple))
              and len(source.elts) == len(target.elts)
              and not any(isinstance(item, ast.Starred) for item in (*source.elts, *target.elts))):
            pending.extend(zip(source.elts, target.elts))


def _attribute_path(node: ast.Attribute) -> tuple[str, tuple[str, ...]] | None:
    parts = []
    value: ast.AST = node
    while isinstance(value, ast.Attribute):
        parts.append(value.attr)
        value = value.value
    if isinstance(value, ast.Name):
        return value.id, tuple(reversed(parts))
    return None


@dataclass
class LexicalIndex:
    module: Scope = field(default_factory=lambda: Scope((), None, "module", "<module>"))
    scopes: dict[ast.AST, Scope] = field(default_factory=dict)
    direct_imports: dict[ast.AST, Scope] = field(default_factory=dict)
    defining: dict[str, Scope] = field(default_factory=dict)
    declared: set[str] = field(default_factory=set)
    decorated_nested: set[str] = field(default_factory=set)
    pairs: list[tuple[str, tuple[str, ...], str]] = field(default_factory=list)
    writes: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    mutation_bases: list[tuple[str, str]] = field(default_factory=list)
    all_calls: int = 0
    dynamic: bool = False
    _read_views: set[ast.Name] = field(default_factory=set)
    _reflective: set[ast.AST] = field(default_factory=set)
    _vars_bound: bool = False

    def _record(self, node: ast.AST, scope: Scope, direct: bool) -> None:
        names = bound_names(node)
        scope.bindings.update(names)
        self._vars_bound |= "vars" in names
        self.all_calls += isinstance(node, ast.Call)
        if unknown_namespace(node):
            self._reflective.add(node)
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            # An outer-cell or module write/read changes the interpretation
            # of that name. Do not try to prove a stable binding across it.
            self.declared.update(node.names)
        if direct and isinstance(node, (ast.Import, ast.ImportFrom)):
            self.direct_imports[node] = scope
        if isinstance(node, ast.comprehension):
            name = _view_name(node)
            if name is not None:
                self._read_views.add(name)
        self.pairs.extend(_alias_pairs(node))
        if isinstance(node, ast.Import):
            # Even a conditional dotted import can provide a package object
            # used for writes. This is taint only, not a callable binding.
            for alias in node.names:
                base = alias.name if alias.asname else alias.name.partition(".")[0]
                self.mutation_bases.append((alias.asname or base, base))
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            path = _attribute_path(node)
            if path is not None:
                self.writes.append(path)

    def _child(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
               scope: Scope, direct: bool) -> tuple[Scope, list[ast.AST]]:
        prefix = (*scope.prefix, node.name)
        name = ".".join(prefix)
        parent = scope.parent if scope.kind == "class" else scope
        if isinstance(node, ast.ClassDef):
            child = Scope(prefix, parent, "class", None)
            headers = [*node.bases, *node.keywords, *node.decorator_list]
        else:
            child = Scope((*prefix, "<locals>"), parent, "function", name)
            headers = list(_header(node, child))
            self._vars_bound |= bool(child.bindings["vars"])
            self.defining[name] = scope
            if node.decorator_list and "<locals>" in prefix:
                self.decorated_nested.add(name)
            if direct:
                scope.definitions[node.name] = (name, position(node))
        self.scopes[node] = child
        return child, headers

    @classmethod
    def read(cls, tree: ast.Module) -> "LexicalIndex":
        index = cls()
        pending: list[tuple[ast.AST, Scope, bool]] = [(n, index.module, True) for n in tree.body]
        while pending:
            node, scope, direct = pending.pop()
            index._record(node, scope, direct)
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                child, headers = index._child(node, scope, direct)
                pending.extend((n, child, True) for n in node.body)
                pending.extend((n, scope, False) for n in headers)
            else:
                pending.extend((n, scope, False) for n in ast.iter_child_nodes(node))
        index.dynamic = bool(index._reflective - (index._read_views if not index._vars_bound else set()))
        return index

    def rebound(self, name: str) -> bool:
        scope = self.defining.get(name)
        local = name.rsplit(".", 1)[-1]
        return scope is None or scope.bindings[local] != 1 or local in self.declared


class MutationIndex:
    """Union simple alias assignments only to invalidate potential member writes."""

    def __init__(self, index: LexicalIndex) -> None:
        self.parents: dict[str, str] = {}
        self.sizes: dict[str, int] = {}
        modules: dict[str, str] = {}
        for first, path, second in index.pairs:
            if not path:
                self._union(first, second)
        for name, module in index.mutation_bases:
            self._union(modules.setdefault(module, name), name)
        self.modules = {module: self._find(name) for module, name in modules.items()}
        self.members: dict[str, set[tuple[str, ...]]] = {}
        for name, path in index.writes:
            self.members.setdefault(self._find(name), set()).add(path)
        self.descendants: dict[tuple[str, tuple[str, ...]], set[str]] = {}
        for first, path, second in index.pairs:
            if path:
                self.descendants.setdefault((self._find(first), path), set()).add(self._find(second))

    def _find(self, name: str) -> str:
        root = name
        while self.parents.get(root, root) != root:
            root = self.parents[root]
        while name != root:
            parent = self.parents[name]
            self.parents[name] = root
            name = parent
        return root

    def _union(self, first: str, second: str) -> None:
        a, b = self._find(first), self._find(second)
        if a != b:
            if self.sizes.get(a, 1) < self.sizes.get(b, 1):
                a, b = b, a
            self.parents[b] = a
            self.sizes[a] = self.sizes.get(a, 1) + self.sizes.get(b, 1)

    def _tainted(self, root: str, path: tuple[str, ...]) -> bool:
        # A qualified alias only narrows the candidate member path. Each
        # transition consumes a nonempty prefix; no recursive fixed point or
        # expansion of arbitrary attribute objects is required.
        pending = [(root, path)]
        seen: set[tuple[str, tuple[str, ...]]] = set()
        while pending:
            key, remaining = pending.pop()
            if (key, remaining) in seen:
                continue
            seen.add((key, remaining))
            if remaining in self.members.get(key, ()):
                return True
            for end in range(1, len(remaining)):
                pending.extend((alias, remaining[end:]) for alias in
                               self.descendants.get((key, remaining[:end]), ()))
        return False

    def contains(self, module: str, member: str) -> bool:
        if not self.members:
            return False
        parts = module.split(".")
        # Avoid materializing a module × mutation cross product. Check only
        # exact possible import prefixes and the fixed member path.
        for end in range(1, len(parts)+1):
            key = self.modules.get(".".join(parts[:end]))
            if key is not None and self._tainted(key, (*parts[end:], member)):
                return True
        return False


_NEXT, _BREAK, _CONTINUE, _RETURN, _RAISE = 1, 2, 4, 8, 16


def _truth(expr: ast.AST, memo: dict[ast.AST, bool | None]) -> bool | None:
    if expr in memo:
        return memo[expr]
    original, invert = expr, False
    while isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        invert = not invert
        expr = expr.operand
    value: bool | None = None
    if isinstance(expr, ast.Constant):
        value = bool(expr.value)
    elif isinstance(expr, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
        value = _literal_iterable(expr)
    elif isinstance(expr, ast.BoolOp):
        stops_on = isinstance(expr.op, ast.Or)
        unknown = False
        for item in expr.values:
            part = _truth(item, memo)
            if part is stops_on:
                value = stops_on
                break
            unknown |= part is None
        else:
            value = None if unknown else not stops_on
    elif isinstance(expr, ast.IfExp):
        test = _truth(expr.test, memo)
        if test is not None:
            value = _truth(expr.body if test else expr.orelse, memo)
    result = value != invert if value is not None else None
    memo[original] = result
    return result


def _nonthrowing_literal_block(body: list[ast.stmt]) -> bool:
    # Not exception analysis: only pass, literal expressions and literal
    # abrupt exits are enough to disprove an exception handler's reachability.
    for stmt in body:
        if isinstance(stmt, ast.Pass) or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)):
            continue
        if isinstance(stmt, ast.Return):
            return stmt.value is None or isinstance(stmt.value, ast.Constant)
        if isinstance(stmt, (ast.Break, ast.Continue)):
            return True
        return False
    return True


def _literal_iterable(expr: ast.expr) -> bool | None:
    """Whether a literal built-in container is nonempty, if constructed."""
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        if not expr.elts:
            return False
        return True if any(not isinstance(item, ast.Starred) for item in expr.elts) else None
    if isinstance(expr, ast.Dict):
        if not expr.keys:
            return False
        return True if any(key is not None for key in expr.keys) else None
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, bytes)):
        return bool(expr.value)
    return None


def _expression_children(node: ast.AST, truth_of: Callable[[ast.AST], bool | None]) -> Iterator[ast.AST]:
    if isinstance(node, ast.IfExp):
        yield node.test
        truth = truth_of(node.test)
        if truth is not False:
            yield node.body
        if truth is not True:
            yield node.orelse
    elif isinstance(node, ast.BoolOp):
        stops_on = isinstance(node.op, ast.Or)
        for value in node.values:
            yield value
            if truth_of(value) is stops_on:
                break
    else:
        yield from ast.iter_child_nodes(node)


class ReachableCalls:
    def __init__(self, index: LexicalIndex, admitted: set[str]) -> None:
        self.index, self.admitted = index, admitted
        self.occurrences: list[tuple[Scope, ast.Call]] = []
        self.reached: set[str] = set()
        self.truths: dict[ast.AST, bool | None] = {}

    def _truth(self, node: ast.AST) -> bool | None:
        return _truth(node, self.truths)

    def _expression(self, scope: Scope, *nodes: ast.AST | None) -> None:
        if scope.source is None or (scope.source != "<module>" and scope.source not in self.admitted):
            return
        stack = [node for node in nodes if node is not None]
        while stack:
            node = stack.pop()
            if isinstance(node, _INNER_SCOPE):
                continue
            if isinstance(node, ast.Call):
                self.occurrences.append((scope, node))
            stack.extend(_expression_children(node, self._truth))

    def _block(self, scope: Scope, body: list[ast.stmt]) -> int:
        flow = _NEXT
        for stmt in body:
            if not flow & _NEXT:
                break
            flow = (flow & ~_NEXT) | self._statement(scope, stmt)
        return flow

    def _if(self, scope: Scope, stmt: ast.If) -> int:
        self._expression(scope, stmt.test)
        truth = self._truth(stmt.test)
        yes = self._block(scope, stmt.body) if truth is not False else 0
        no = self._block(scope, stmt.orelse) if truth is not True else 0
        return yes | no

    def _loop(self, scope: Scope, stmt: ast.For | ast.AsyncFor | ast.While) -> int:
        if isinstance(stmt, ast.While):
            self._expression(scope, stmt.test)
            truth = self._truth(stmt.test)
            enters, normal = truth is not False, truth is not True
        else:
            self._expression(scope, stmt.iter)
            nonempty = _literal_iterable(stmt.iter) if isinstance(stmt, ast.For) else None
            enters, normal = nonempty is not False, nonempty is not True
            if enters:
                self._expression(scope, stmt.target)
        body = self._block(scope, stmt.body) if enters else 0
        # A break reaches the next statement but not the else suite. A
        # known nonempty for loop can finish normally only if its body can
        # reach the next iteration; a literal while True never does.
        if isinstance(stmt, ast.For) and not normal:
            normal = bool(body & (_NEXT | _CONTINUE))
        result = body & (_RETURN | _RAISE)
        if body & _BREAK:
            result |= _NEXT
        if normal:
            result |= self._block(scope, stmt.orelse)
        return result

    def _try(self, scope: Scope, stmt: ast.Try) -> int:
        body = self._block(scope, stmt.body)
        flow = body & ~_NEXT
        if body & _NEXT:
            flow |= self._block(scope, stmt.orelse)
        # Potential exceptions (including expressions) leave handler
        # reachability unknown; never assert which one actually runs.
        if not _nonthrowing_literal_block(stmt.body):
            for handler in stmt.handlers:
                self._expression(scope, handler.type)
                flow |= self._block(scope, handler.body)
        final = self._block(scope, stmt.finalbody)
        return (flow if final & _NEXT else 0) | (final & ~_NEXT)

    def _plain(self, scope: Scope, stmt: ast.stmt) -> int:
        if isinstance(stmt, ast.Return):
            self._expression(scope, stmt.value)
            return _RETURN
        if isinstance(stmt, ast.Raise):
            self._expression(scope, stmt.exc, stmt.cause)
            return _RAISE
        if isinstance(stmt, ast.Break):
            return _BREAK
        if isinstance(stmt, ast.Continue):
            return _CONTINUE
        if isinstance(stmt, ast.Assert):
            truth = self._truth(stmt.test)
            self._expression(scope, stmt.test, stmt.msg if truth is not True else None)
            return _RAISE if truth is False else _NEXT
        if isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign)):
            self._expression(scope, stmt.value)
        return _NEXT

    def _statement(self, scope: Scope, stmt: ast.stmt) -> int:
        if isinstance(stmt, _FUNCTION + (ast.ClassDef,)):
            child = self.index.scopes[stmt]
            if child.source is not None:
                self.reached.add(child.source)
            self._block(child, stmt.body)
            return _NEXT
        if isinstance(stmt, ast.If):
            return self._if(scope, stmt)
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            return self._loop(scope, stmt)
        if isinstance(stmt, ast.Try):
            return self._try(scope, stmt)
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self._expression(scope, item.context_expr, item.optional_vars)
            body = self._block(scope, stmt.body)
            # A context manager may suppress an exception, but not a return.
            return body | (_NEXT if body & _RAISE else 0)
        return self._plain(scope, stmt)

    def read(self, tree: ast.Module) -> list[tuple[Scope, ast.Call]]:
        self._block(self.index.module, tree.body)
        return self.occurrences


def _unique_binding(scope: Scope, name: str, declared: set[str]) -> Scope | None:
    found = scope.defining(name)
    return found if found is not None and found.bindings[name] == 1 and name not in declared else None


def target(scope: Scope, call: ast.Call, index: LexicalIndex, module: str, admitted: set[str],
           mutations: MutationIndex) -> tuple[str, str] | None:
    func = call.func
    if isinstance(func, ast.Name):
        found = _unique_binding(scope, func.id, index.declared)
        if found is None:
            return None
        alias = found.aliases.get(func.id)
        if alias and alias[1] and alias[2] < position(call) and not mutations.contains(alias[0], alias[1]):
            return alias[0], alias[1]
        local = found.definitions.get(func.id)
        if local and local[0] in admitted and local[1] < position(call) and not mutations.contains(module, local[0]):
            return module, local[0]
    elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        found = _unique_binding(scope, func.value.id, index.declared)
        alias = found.aliases.get(func.value.id) if found else None
        if alias and not alias[1] and alias[2] < position(call) and not mutations.contains(alias[0], func.attr):
            return alias[0], func.attr
    return None
