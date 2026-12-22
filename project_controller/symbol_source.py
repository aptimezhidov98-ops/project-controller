"""Read one explicitly requested Python definition from a pinned local Git tree."""

import argparse
import hashlib
import json
import keyword
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Literal, TypedDict

from .git_change_inventory import LocalGit, exact_oid
from .handoff import looks_sensitive
from .local_file import validate_local_path
from .python_function_inventory import definition_locations
from .python_imports import CONTEXT_MAX_TOKENS, definition_start_line
from .quality import MAX_SOURCE_BYTES

_MAX_PATH_BYTES = 512
_MAX_SOURCE_SLICE = 4096
_MAX_WIRE_BYTES = 16384
_PHYSICAL_LINES = re.compile(rb"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$")
_SENSITIVE_PARTS = {".git", ".ssh", ".aws", ".codex", ".env", ".config", "secret", "secrets", "credential",
                    "credentials", "password", "passwords", "token", "tokens", "private_key", "private_keys",
                    "api_key", "api_keys", "api-key", "api-keys", "private-keys", "private-key"}
_UNAVAILABLE = (OSError, ValueError, subprocess.SubprocessError)


@dataclass(frozen=True)
class SymbolRequest:
    repository: str
    commit: str
    path: str
    definition: str
    expect_line: int | None


@dataclass(frozen=True)
class SourceSlice:
    def_line: int
    start_line: int
    end_line: int
    data: bytes


class SymbolReport(TypedDict):
    schema_version: int
    status: Literal["available", "unavailable"]
    reason: str
    commit: str | None
    tree: str | None
    blob: str | None
    path: str | None
    definition: str | None
    def_line: int | None
    start_line: int | None
    end_line: int | None
    file_bytes: int | None
    source_bytes: int | None
    source_sha256: str | None
    source: str | None
    authorization: Literal["not_evaluated"]
    acceptance: Literal["not_evaluated"]


class _Unavailable(ValueError):
    """A fixed reason code; never a source-derived diagnostic."""


def _bounded_label(value: str, limit: int) -> bool:
    try:
        return bool(value) and value.isprintable() and len(value.encode("utf-8")) <= limit
    except UnicodeError:
        return False


def _literal_path(path: str) -> bool:
    if (not _bounded_label(path, _MAX_PATH_BYTES) or not path.endswith(".py")
            or "\\" in path or ":" in path or looks_sensitive(path)):
        return False
    parts = path.split("/")
    return all(part not in {"", ".", ".."} and part.casefold().removesuffix(".py") not in _SENSITIVE_PARTS
               for part in parts)


def _qualified_name(value: str) -> bool:
    if not _bounded_label(value, _MAX_PATH_BYTES) or looks_sensitive(value):
        return False
    parts = value.split(".")
    if parts[0] == "<locals>" or parts[-1] == "<locals>" or ".<locals>.<locals>." in value:
        return False
    return all(part == "<locals>" or (part.isidentifier() and not keyword.iskeyword(part)) for part in parts)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid symbol-source arguments; see symbol-source --help.")


def _arguments(argv: list[str]) -> SymbolRequest:
    parser = _Parser(prog="project_controller symbol-source", allow_abbrev=False,
                     description="Read one explicitly selected Python function from an exact local commit.")
    for key in ("repository", "commit", "path", "definition"):
        parser.add_argument("--" + key, required=True, action="append")
    parser.add_argument("--expect-line", action="append", help="require the exact def line (not the decorator start)")
    args = parser.parse_args(argv)
    if any(len(value) != 1 for value in (args.repository, args.commit, args.path, args.definition)):
        parser.error("Ambiguous argument.")
    repo, commit, path, definition = args.repository[0], args.commit[0], args.path[0], args.definition[0]
    try:
        validate_local_path(repo)
    except ValueError:
        parser.error("Invalid repository path.")
    if not _bounded_label(repo, 4096) or not exact_oid(commit) or not _literal_path(path) or not _qualified_name(definition):
        parser.error("Invalid local identity.")
    line = None
    if args.expect_line is not None:
        if len(args.expect_line) != 1 or not re.fullmatch(r"[1-9][0-9]{0,4}", args.expect_line[0]):
            parser.error("Invalid expected line.")
        line = int(args.expect_line[0])
        if line > MAX_SOURCE_BYTES + 1:
            parser.error("Expected line out of range.")
    return SymbolRequest(repo, commit, path, definition, line)


def _unavailable(reason: str) -> SymbolReport:
    return {"schema_version": 1, "status": "unavailable", "reason": reason,
            "commit": None, "tree": None, "blob": None, "path": None, "definition": None,
            "def_line": None, "start_line": None, "end_line": None, "file_bytes": None,
            "source_bytes": None, "source_sha256": None, "source": None,
            "authorization": "not_evaluated", "acceptance": "not_evaluated"}


def _extract(data: bytes, request: SymbolRequest) -> SourceSlice:
    locations, issue = definition_locations(data, max_tokens=CONTEXT_MAX_TOKENS)
    if issue is not None:
        raise _Unavailable(issue)
    selected = locations.get(request.definition)
    if selected is None:
        raise _Unavailable("definition_not_found")
    if selected.conditional:
        raise _Unavailable("ambiguous_definition")
    if request.expect_line is not None and request.expect_line != selected.def_line:
        raise _Unavailable("line_mismatch")
    start = definition_start_line(data, def_line=selected.def_line, column=selected.column,
                                  decorators=selected.decorators, max_tokens=CONTEXT_MAX_TOKENS)
    end = selected.end_line
    lines = _PHYSICAL_LINES.findall(data)
    if start is None or end is None or not 1 <= start <= selected.def_line <= end <= len(lines):
        raise _Unavailable("definition_range_unverified")
    source = b"".join(lines[start - 1:end])
    if len(source) > _MAX_SOURCE_SLICE:
        raise _Unavailable("source_limit")
    return SourceSlice(selected.def_line, start, end, source)


def _observe(request: SymbolRequest) -> SymbolReport:
    try:
        repository = LocalGit(request.repository)
        tree = repository.tree(request.commit)
        blob = repository.regular_blob_at(tree, request.path)
        data = repository.blob(blob, MAX_SOURCE_BYTES)
        # Independently confirm the complete object bytes returned by Git before
        # selecting a physical slice. The tree and commit still come from Git.
        if len(data) > MAX_SOURCE_BYTES:
            return _unavailable("file_limit")
        framed = f"blob {len(data)}\0".encode("ascii") + data
        if hashlib.sha1(framed, usedforsecurity=False).hexdigest() != blob:
            return _unavailable("blob_identity_mismatch")
        selected = _extract(data, request)
        source = selected.data.decode("utf-8")  # Keep a first-line BOM in the exact bytes.
    except _Unavailable as error:
        return _unavailable(str(error))
    except _UNAVAILABLE:
        return _unavailable("local_git_unverified")
    return {"schema_version": 1, "status": "available", "reason": "exact_definition",
            "commit": request.commit, "tree": tree, "blob": blob, "path": request.path, "definition": request.definition,
            "def_line": selected.def_line, "start_line": selected.start_line, "end_line": selected.end_line,
            "file_bytes": len(data), "source_bytes": len(selected.data),
            "source_sha256": hashlib.sha256(selected.data).hexdigest(), "source": source,
            "authorization": "not_evaluated", "acceptance": "not_evaluated"}


def symbol_source_command(argv: list[str]) -> int:
    request = _arguments(argv)
    try:
        report = _observe(request)
        encoded = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
        if len(encoded.encode("ascii")) + 2 > _MAX_WIRE_BYTES:
            report = _unavailable("output_limit")
            encoded = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(encoded)
    return 0 if report["status"] == "available" else 4
