"""Collect Python import syntax as data; never import or execute the source."""

import ast
import io
import re
import token
import tokenize
import warnings
from dataclasses import dataclass

MAX_TOKENS = 1024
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


def _within_limits(source):
    tokens = indent = grouping = 0
    offsets = [0]
    for line in source.split("\n")[:-1]:
        offsets.append(offsets[-1] + len(line) + 1)
    fstrings: list[int] = []
    for part in tokenize.generate_tokens(io.StringIO(source).readline):
        # Older tokenizers emit the entire f-string as one STRING. Count the
        # same span as one token on newer versions and cap it before AST work.
        if part.type == _FSTRING_START:
            if not fstrings:
                tokens += 1
                if tokens > MAX_TOKENS:
                    return False
            line, column = part.start
            fstrings.append(offsets[line - 1] + column)
            continue
        if fstrings:
            line, column = part.end
            if offsets[line - 1] + column - fstrings[0] > MAX_FSTRING_CHARS:
                return False
            if part.type == _FSTRING_END:
                fstrings.pop()
            continue
        if (part.type == tokenize.STRING and len(part.string) > MAX_FSTRING_CHARS
                and _FSTRING_PREFIX.match(part.string)):
            return False
        if part.type not in _IGNORED:
            tokens += 1
        if part.type == tokenize.INDENT:
            indent += 1
        elif part.type == tokenize.DEDENT:
            indent -= 1
        elif part.type == tokenize.OP:
            if part.string in ("(", "[", "{"):
                grouping += 1
            elif part.string in (")", "]", "}"):
                grouping -= 1
        if tokens > MAX_TOKENS or indent + grouping > MAX_NESTING:
            return False
    return True


def collect_imports(data, label):
    try:
        source = _text(data)
    except UnicodeError:
        return [], {"unsupported_source"}
    try:
        # Keep source-derived parser diagnostics out of stderr. Warning flags
        # must not turn a successfully parsed input into a syntax failure.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            warnings.simplefilter("ignore", SyntaxWarning)
            if not _within_limits(source):
                return [], {"source_too_complex"}
            tree = ast.parse(source, feature_version=(3, 10))
    except (SyntaxError, ValueError, tokenize.TokenError):
        return [], {"unparseable_source"}
    except (RecursionError, MemoryError):
        return [], {"source_too_complex"}

    package = label.split("/")[:-1]
    imports: list[ImportRef] = []
    issues: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(ImportRef(alias.name, (), node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(package):
                issues.add("relative_import_unresolved")
                continue
            module = node.module or ""
            if node.level:
                anchor = package[:len(package) - node.level + 1]
                module = ".".join([*anchor, module]) if module else ".".join(anchor)
            members = tuple(alias.name for alias in node.names)
            imports.append(ImportRef(module, members, node.lineno))
            if module == "importlib" and "import_module" in members:
                issues.add("dynamic_import_unresolved")
        elif ((isinstance(node, ast.Name) and node.id in _DYNAMIC_NAMES)
              or (isinstance(node, ast.Attribute) and node.attr in _DYNAMIC_NAMES)):
            issues.add("dynamic_import_unresolved")
    return imports, issues
