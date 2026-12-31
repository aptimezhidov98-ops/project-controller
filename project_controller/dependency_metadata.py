"""Bounded, reusable lexical facts; no source text or executable objects are stored."""

import ast
import hashlib
import json
import sys
from dataclasses import dataclass
from typing import Any

from .context_imports import _module
from .dependency_lexical import (
    Alias,
    LexicalIndex,
    MutationIndex,
    ReachableCalls,
    position,
    target,
)
from .git_change_inventory import exact_oid
from .python_function_inventory import MAP_FUNCTION_LIMIT, map_definition_locations
from .python_imports import CONTEXT_MAX_TOKENS, parse_python_source, resolve_from_import
from .quality_report import MAX_SOURCE_BYTES, is_module_component
from .source_paths import permitted_manifest_path

Record = dict[str, Any]


class DependencyLimit(ValueError):
    """The new dependency artifact exceeded its explicit resource boundary."""

class StepExpired(DependencyLimit):
    """The current step exhausted its time or its publication reserve."""


@dataclass(frozen=True)
class DependencyProfile:
    name: str
    max_tokens: int
    analyzer: str
    function_limit: int
    import_limit: int
    call_limit: int

    @property
    def scoped_calls(self) -> bool:
        return self.analyzer.startswith("python-3.10-lexical-v7-")

    @property
    def source_bytes(self) -> int:
        return LARGE_SOURCE_BYTES if self.name == "large" else MAX_SOURCE_BYTES


def _profile(name: str, max_tokens: int, *, version: int = 7) -> DependencyProfile:
    functions = 64 if version == 3 else MAP_FUNCTION_LIMIT
    imports, calls = (128, 128) if version < 5 else (max_tokens, MAX_SOURCE_BYTES)
    return DependencyProfile(name, max_tokens, f"python-3.10-lexical-v{version}-t{max_tokens}-{sys.implementation.name}-"
                             f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}", functions, imports, calls)


COMPACT_PROFILE = _profile("compact", CONTEXT_MAX_TOKENS)
BROAD_PROFILE = _profile("broad", 6144)
LARGE_SOURCE_BYTES = 512 * 1024
LARGE_PROFILE = _profile("large", 65536)
PROFILES = {profile.name: profile for profile in (COMPACT_PROFILE, BROAD_PROFILE, LARGE_PROFILE)}
ANALYZER = COMPACT_PROFILE.analyzer
_READ_PROFILES = (COMPACT_PROFILE, BROAD_PROFILE, LARGE_PROFILE, *(_profile(name, tokens, version=version)
                  for version in (3, 4, 5) for name, tokens in (("compact", CONTEXT_MAX_TOKENS), ("broad", 6144))),
                  _profile("large", 65536, version=6))


def profile_for_analyzer(value: object) -> DependencyProfile | None:
    """Recognize only exact-runtime current or read-only legacy analyzers."""
    return next((profile for profile in _READ_PROFILES if value == profile.analyzer), None)

_SCOPED_ISSUES = {"unreachable_definition"}
LARGE_ISSUES = {"source_missing", "source_size_limit", "parser_unavailable", "parser_timeout",
                "parser_memory_limit", "parser_result_limit", "parser_failed", "parser_io_unavailable"}
_ISSUES = {"unsupported_source", "unparseable_source", "source_too_complex", "relative_import_unresolved",
           "dynamic_import_unresolved", "wildcard_import_unresolved", "ambiguous_function_name", "function_limit",
           "redacted_or_unsupported_label", "fact_limit", "lexical_call_unresolved", "conditional_import",
           "unsupported_entry", "read_unavailable_or_size_limit", "module_ambiguous", "module_unavailable",
           "ambiguous_function_binding",
           "member_unresolved", "call_target_unresolved", "shared_resources_not_analyzed"} | LARGE_ISSUES | _SCOPED_ISSUES
_STATUS = {"parsed", "unparsed", "unreadable", "unsupported"}


def canonical(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def safe_path(value: object) -> bool:
    return isinstance(value, str) and permitted_manifest_path(value)


def safe_name(value: object, *, qualified: bool = True) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= 160:
        return False
    return all((part == "<locals>" and qualified) or (is_module_component(part) and permitted_manifest_path(part))
               for part in (value.split(".") if qualified else (value,)))


def safe_module(value: object) -> bool:
    return isinstance(value, str) and safe_name(value) and "<locals>" not in value


def span(value: object, profile: DependencyProfile = COMPACT_PROFILE) -> bool:
    return (isinstance(value, list) and len(value) == 2 and all(type(item) is int for item in value)
            and 1 <= value[0] <= value[1] <= profile.source_bytes + 1)


def _position(node: ast.AST) -> list[int]:
    start = node.lineno  # type: ignore[attr-defined]
    return [start, node.end_lineno or start]  # type: ignore[attr-defined]


def empty_file(path: str, oid: str | None, status: str, issue: str) -> Record:
    return {"path": path, "blob": oid, "status": status, "unique_module": False, "functions": [], "imports": [],
            "calls": [], "issues": [issue]}


def _plain_import(node: ast.Import, direct: bool, facts: list, aliases: dict[str, Alias],
                  issues: set[str]) -> None:
    for alias in node.names:
        if not safe_module(alias.name):
            issues.add("redacted_or_unsupported_label")
            continue
        facts.append([alias.name, [], _position(node)])
        if direct and alias.asname and safe_name(alias.asname, qualified=False):
            aliases[alias.asname] = (alias.name, "", position(node))
        elif direct and not alias.asname and "." not in alias.name:
            aliases[alias.name] = (alias.name, "", position(node))


def _from_import(node: ast.ImportFrom, direct: bool, path: str, facts: list,
                 aliases: dict[str, Alias], issues: set[str], mutation_bases: list[tuple[str, str]]) -> None:
    ref = resolve_from_import(node, path.split("/")[:-1])
    if ref is None:
        issues.add("relative_import_unresolved")
        return
    if not safe_module(ref.module) or not all(name == "*" or safe_name(name, qualified=False) for name in ref.members):
        issues.add("redacted_or_unsupported_label")
        return
    facts.append([ref.module, list(ref.members), _position(node)])
    if "*" in ref.members:
        issues.add("wildcard_import_unresolved")
    for alias in node.names:
        if alias.name != "*" and safe_name(alias.asname or alias.name, qualified=False):
            bound = alias.asname or alias.name
            # A from-import may be a submodule or another object. Treat the
            # possible submodule as mutation-taint, never as a module call.
            mutation_bases.append((bound, f"{ref.module}.{alias.name}"))
            if direct:
                aliases[bound] = (ref.module, alias.name, position(node))


def _imports(tree: ast.Module, path: str, index: LexicalIndex, issues: set[str]) -> list:
    facts: list = []
    for node in ast.walk(tree):
        scope = index.direct_imports.get(node)
        if isinstance(node, ast.Import):
            _plain_import(node, scope is not None, facts, scope.aliases if scope else {}, issues)
        elif isinstance(node, ast.ImportFrom):
            _from_import(node, scope is not None, path, facts, scope.aliases if scope else {}, issues, index.mutation_bases)
        else:
            continue
        if scope is not index.module:
            issues.add("conditional_import")
    return facts


def _calls(tree: ast.Module, module: str, index: LexicalIndex, functions: list, issues: set[str]) -> list:
    if {"dynamic_import_unresolved", "wildcard_import_unresolved"} & issues:
        return []
    admitted = {name for name, _, _, uncertain in functions if not uncertain}
    walker = ReachableCalls(index, admitted)
    try:
        occurrences = walker.read(tree)
    except RecursionError:
        # The bounded source may still have deep elif chains. Do not report
        # partial traversal as complete lexical evidence.
        issues.update(("source_too_complex", "lexical_call_unresolved"))
        for row in functions:
            row[3] = True
        return []
    for row in functions:
        # Already uncertain conditional definitions may be in an unsupported
        # statement container (for example match). Non-observation is not
        # proof of unreachability there.
        if not row[3] and row[0] not in walker.reached:
            row[3] = True
            issues.add("unreachable_definition")
            admitted.discard(row[0])
        if not row[3] and row[0] in index.decorated_nested:
            # Keep the already observed lexical body, but a decorator can
            # replace the newly supported nested callable binding entirely.
            row[3] = True
            issues.add("ambiguous_function_binding")
            admitted.discard(row[0])
    found = []
    mutations = MutationIndex(index)
    for scope, node in occurrences:
        resolved = target(scope, node, index, module, admitted, mutations)
        if resolved and safe_module(resolved[0]) and safe_name(resolved[1]):
            found.append([scope.source, resolved[0], resolved[1], _position(node)])
    if len(found) < index.all_calls:
        issues.add("lexical_call_unresolved")
    return found


def _function_rows(tree: ast.Module, index: LexicalIndex, issues: set[str], *, propagate_memory: bool) -> list:
    locations, issue = map_definition_locations(tree, propagate_memory=propagate_memory)
    if issue is not None:
        issues.add(issue)
        if issue != "function_limit":
            return []
    functions = []
    for name, row in locations.items():
        if not safe_name(name):
            issues.add("redacted_or_unsupported_label")
            continue
        rebound = index.rebound(name)
        if rebound:
            issues.add("ambiguous_function_binding")
        uncertain = row.conditional or rebound or bool({"dynamic_import_unresolved", "wildcard_import_unresolved"} & issues)
        functions.append([name, row.def_line, row.end_line or row.def_line, uncertain])
    return functions


def parse_file(path: str, oid: str, data: bytes, *, profile: DependencyProfile = COMPACT_PROFILE,
               propagate_memory: bool = False) -> Record:
    if profile not in PROFILES.values():
        raise ValueError("Historical analyzer cannot produce new file facts.")
    tokens = BROAD_PROFILE.max_tokens if profile == LARGE_PROFILE and len(data) <= MAX_SOURCE_BYTES else profile.max_tokens
    tree, parse_issues = parse_python_source(data, max_tokens=tokens, propagate_memory=propagate_memory)
    if tree is None:
        return empty_file(path, oid, "unparsed", min(parse_issues, default="unparseable_source"))
    issues: set[str] = set()
    index = LexicalIndex.read(tree)
    if index.dynamic:
        issues.add("dynamic_import_unresolved")
    imports = _imports(tree, path, index, issues)
    functions = _function_rows(tree, index, issues, propagate_memory=propagate_memory)
    module = _module(path)
    calls = _calls(tree, module, index, functions, issues) if module and safe_module(module) else []
    return {"path": path, "blob": oid, "status": "parsed", "unique_module": False,
            "functions": sorted(functions), "imports": sorted(imports),
            "calls": sorted(calls), "issues": sorted(issues)}


def _function(value: object, profile: DependencyProfile) -> bool:
    return (isinstance(value, list) and len(value) == 4 and safe_name(value[0]) and span(value[1:3], profile)
            and type(value[3]) is bool)


def _import(value: object, profile: DependencyProfile) -> bool:
    return (isinstance(value, list) and len(value) == 3 and safe_module(value[0]) and isinstance(value[1], list)
            and len(value[1]) <= profile.import_limit and all(v == "*" or safe_name(v, qualified=False) for v in value[1]) and span(value[2], profile))


def _valid_imports(rows: object, profile: DependencyProfile) -> bool:
    return (isinstance(rows, list) and len(rows) <= profile.import_limit
            and all(_import(row, profile) for row in rows)
            # Every current row and member needs at least one lexical token.
            # Historical profiles retain their original per-list limits.
            and (profile.import_limit != profile.max_tokens
                 or len(rows) + sum(len(row[1]) for row in rows) <= profile.max_tokens))


def _call(value: object, profile: DependencyProfile) -> bool:
    return (isinstance(value, list) and len(value) == 4 and (value[0] == "<module>" or safe_name(value[0]))
            and safe_module(value[1]) and safe_name(value[2], qualified=profile.scoped_calls) and span(value[3], profile))


def valid_file(value: object, *, profile: DependencyProfile = COMPACT_PROFILE) -> bool:
    if (not isinstance(value, dict) or set(value) != {"path", "blob", "status", "unique_module", "functions", "imports", "calls", "issues"}
            or not safe_path(value["path"]) or not value["path"].endswith(".py") or not isinstance(value["status"], str) or value["status"] not in _STATUS
            or type(value["unique_module"]) is not bool):
        return False
    if value["status"] == "unsupported":
        if value["blob"] is not None:
            return False
    elif not exact_oid(value["blob"]):
        return False
    if not _valid_imports(value["imports"], profile) or not all(
            isinstance(value[key], list) and len(value[key]) <= limit and all(check(item, profile) for item in value[key])
            for key, check, limit in (("functions", _function, profile.function_limit), ("calls", _call, profile.call_limit))):
        return False
    issues = value["issues"]
    names = {f[0] for f in value["functions"]}
    allowed = _ISSUES if profile.name == "large" else _ISSUES - LARGE_ISSUES
    if not profile.scoped_calls:
        allowed = allowed - _SCOPED_ISSUES
    targets = {f[0] for f in value["functions"] if not f[3]}
    return (isinstance(issues, list) and len(issues) <= len(allowed) and all(isinstance(i, str) and i in allowed for i in issues)
            and (value["status"] == "parsed" or (not value["functions"] and not value["imports"] and not value["calls"] and bool(issues)))
            and len(names) == len(value["functions"])
            and all(value[key] == sorted(value[key]) for key in ("functions", "imports", "calls"))
            and all(call[0] == "<module>" or call[0] in names for call in value["calls"])
            and all("." not in call[2] or (profile.scoped_calls and "<locals>" in call[2].split(".")
                    and call[1] == _module(value["path"]) and call[2] in targets) for call in value["calls"]))
