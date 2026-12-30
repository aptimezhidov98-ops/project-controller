"""Collect Python import syntax as data; never import or execute the source."""

import ast
import io
import re
import token
import tokenize
import warnings
from dataclasses import dataclass

PYTHON_GRAMMAR = (3, 10)
MAX_TOKENS = 1024
CONTEXT_MAX_TOKENS = 4096
MAX_NESTING = 64
MAX_FSTRING_CHARS = 1024
_FSTRING_START = getattr(token, "FSTRING_START", -1)
_FSTRING_END = getattr(token, "FSTRING_END", -1)
_FSTRING_PREFIX = re.compile(r"""(?i)(?:f|fr|rf)(?=["'])""")
_ENCODING = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.ASCII)
_IGNORED = {tokenize.COMMENT, tokenize.NEWLINE, tokenize.NL, tokenize.INDENT,
            tokenize.DEDENT, tokenize.ENDMARKER}
_DYNAMIC_NAMES = {"__import__", "import_module", "eval", "exec"}


@dataclass(frozen=True)
class ImportRef:
    module: str
    members: tuple[str, ...]
    line: int


def _text(data):
    source = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    for line in source.split("\n", 2)[:2]:
        match = _ENCODING.match(line)
        if match and match[1].lower().replace("_", "-") not in {"utf8", "utf-8", "utf-8-sig"}:
            raise UnicodeError("Unsupported encoding")
        if line.strip() and not line.lstrip(" \t\f").startswith("#"):
            break
    return source


class _FStringTooLong(Exception):
    """Stop before parsing a formatted string beyond the source budget."""


def _bounded_tokens(source):
    """Emit one token per outer f-string, consistently across Python versions."""
    offsets = [0]
    for line in source.split("\n")[:-1]:
        offsets.append(offsets[-1] + len(line) + 1)
    fstrings: list[int] = []
    for part in tokenize.generate_tokens(io.StringIO(source).readline):
        # Older tokenizers emit the entire f-string as one STRING.
        if part.type == _FSTRING_START:
            if not fstrings:
                yield part
            line, column = part.start
            fstrings.append(offsets[line - 1] + column)
        elif fstrings:
            line, column = part.end
            if offsets[line - 1] + column - fstrings[0] > MAX_FSTRING_CHARS:
                raise _FStringTooLong
            if part.type == _FSTRING_END:
                fstrings.pop()
        else:
            if (part.type == tokenize.STRING and len(part.string) > MAX_FSTRING_CHARS
                    and _FSTRING_PREFIX.match(part.string)):
                raise _FStringTooLong
            yield part


def _nesting_change(part: tokenize.TokenInfo) -> int:
    if part.type == tokenize.INDENT or (part.type == tokenize.OP and part.string in ("(", "[", "{")):
        return 1
    if part.type == tokenize.DEDENT or (part.type == tokenize.OP and part.string in (")", "]", "}")):
        return -1
    return 0


def _within_limits(source: str, max_tokens: int) -> bool:
    tokens = nesting = 0
    try:
        for part in _bounded_tokens(source):
            if part.type not in _IGNORED:
                tokens += 1
            nesting += _nesting_change(part)
            if tokens > max_tokens or nesting > MAX_NESTING:
                return False
    except _FStringTooLong:
        return False
    return True


def parse_python_source(data: bytes, *, max_tokens: int = MAX_TOKENS,
                        propagate_memory: bool = False) -> tuple[ast.Module | None, set[str]]:
    """Parse bounded Python 3.10 syntax without executing source or printing diagnostics."""
    try:
        source = _text(data)
    except UnicodeError:
        return None, {"unsupported_source"}
    try:
        # Keep source-derived parser diagnostics out of stderr. Warning flags
        # must not turn a successfully parsed input into a syntax failure.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            warnings.simplefilter("ignore", SyntaxWarning)
            if not _within_limits(source, max_tokens):
                return None, {"source_too_complex"}
            tree = ast.parse(source, feature_version=PYTHON_GRAMMAR)
    except (SyntaxError, ValueError, tokenize.TokenError):
        return None, {"unparseable_source"}
    except MemoryError:
        if propagate_memory:
            raise
        return None, {"source_too_complex"}
    except RecursionError:
        return None, {"source_too_complex"}

    return tree, set()


@dataclass(frozen=True)
class _DecoratorStatement:
    line: int
    column: int
    end_line: int


def _decorators_match(pending: list[_DecoratorStatement], decorators: tuple[tuple[int, int | None], ...],
                      column: int) -> bool:
    return len(pending) == len(decorators) and all(
        statement.column == column and end is not None and statement.line <= line <= end <= statement.end_line
        for statement, (line, end) in zip(pending, decorators)
    )


def _definition_start(source: str, def_line: int, column: int,
                      decorators: tuple[tuple[int, int | None], ...], max_tokens: int) -> int | None:
    # Only the first token of a logical statement can introduce a decorator.
    # NL (inside brackets), comments and indentation do not start a statement.
    pending: list[_DecoratorStatement] = []
    first: tokenize.TokenInfo | None = None
    count = 0
    for part in _bounded_tokens(source):
        if part.type not in _IGNORED:
            count += 1
            if count > max_tokens:
                return None
            if first is None:
                first = part
        if part.type != tokenize.NEWLINE or first is None:
            continue
        line, indent = first.start
        if line == def_line:
            if first.string not in ("def", "async") or indent != column or not _decorators_match(pending, decorators, column):
                return None
            return pending[0].line if pending else def_line
        if first.type == tokenize.OP and first.string == "@":
            pending.append(_DecoratorStatement(line, indent, part.end[0]))
        else:
            pending.clear()
        first = None
    return None


def definition_start_line(data: bytes, *, def_line: int, column: int,
                          decorators: tuple[tuple[int, int | None], ...], max_tokens: int) -> int | None:
    """Pair the AST's decorator expression ranges with bounded logical @ statements."""
    try:
        return _definition_start(_text(data), def_line, column, decorators, max_tokens)
    except (UnicodeError, ValueError, tokenize.TokenError, SyntaxError, _FStringTooLong, RecursionError, MemoryError):
        return None


def collect_imports(data: bytes, label: str, *, max_tokens: int = MAX_TOKENS) -> tuple[list[ImportRef], set[str]]:
    tree, issues = parse_python_source(data, max_tokens=max_tokens)
    if tree is None:
        return [], issues
    return collect_tree_imports(tree, label)


def resolve_from_import(node: ast.ImportFrom, package: list[str]) -> ImportRef | None:
    if node.level > len(package):
        return None
    module = node.module or ""
    if node.level:
        anchor = package[:len(package) - node.level + 1]
        module = ".".join([*anchor, module]) if module else ".".join(anchor)
    return ImportRef(module, tuple(alias.name for alias in node.names), node.lineno)


def is_dynamic_import_name(name: str) -> bool:
    return name in _DYNAMIC_NAMES


def collect_tree_imports(tree: ast.Module, label: str) -> tuple[list[ImportRef], set[str]]:
    """Collect import facts from an already bounded parse of this repository path."""
    package = label.split("/")[:-1]
    imports: list[ImportRef] = []
    issues: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(ImportRef(alias.name, (), node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            reference = resolve_from_import(node, package)
            if reference is None:
                issues.add("relative_import_unresolved")
                continue
            imports.append(reference)
            if reference.module == "importlib" and "import_module" in reference.members:
                issues.add("dynamic_import_unresolved")
        elif ((isinstance(node, ast.Name) and is_dynamic_import_name(node.id))
              or (isinstance(node, ast.Attribute) and is_dynamic_import_name(node.attr))):
            issues.add("dynamic_import_unresolved")
    return imports, issues
