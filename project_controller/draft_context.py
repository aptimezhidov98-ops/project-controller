"""Preview one strict manual draft with metadata from its one explicitly scoped file."""

import argparse
import hashlib
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypedDict

from .diff_complexity import compare_function_file
from .git_change_inventory import LocalGit, exact_oid, git_blob_digest
from .handoff import looks_sensitive
from .local_file import validate_local_path
from .manual_draft import compact_json
from .python_function_inventory import FunctionFile, definition_inventory
from .python_imports import CONTEXT_MAX_TOKENS
from .quality import MAX_SOURCE_BYTES
from .quality_report import is_source_label
from .source_paths import bounded_label, permitted_manifest_path
from .task_plan import is_input_revision

_CONTEXT_BYTES = 4096
_FLAGS = ("--preview-context-file", "--context-repository")


@dataclass(frozen=True)
class PreviewRequest:
    file: str
    repository: str


def add_preview_arguments(parser: argparse.ArgumentParser, argv: list[str]) -> None:
    if any(arg.partition("=")[0] in _FLAGS for arg in argv):
        for flag in _FLAGS:
            parser.add_argument(flag, action="append")


def preview_request(args: argparse.Namespace, parser: argparse.ArgumentParser, *, before_dispatch: bool) -> PreviewRequest | None:
    labels = getattr(args, "preview_context_file", None)
    roots = getattr(args, "context_repository", None)
    if labels is None and roots is None:
        return None
    if not before_dispatch or not labels or len(labels) != 1 or not roots or len(roots) != 1:
        parser.error("Context preview requires one selected file and root with strict before-dispatch.")
    if not is_source_label(labels[0]) or not permitted_manifest_path(labels[0]):
        parser.error("Invalid local context label.")
    if not bounded_label(roots[0], 4096):
        parser.error("Invalid local context root.")
    try:
        validate_local_path(roots[0])
    except ValueError:
        parser.error("Invalid local context root.")
    return PreviewRequest(labels[0], roots[0])


class _Unavailable(ValueError):
    """Carries only a fixed diagnostic code, never source, paths or exceptions."""


def _sensitive(value: object) -> bool:
    if isinstance(value, str):
        return looks_sensitive(value) or any(looks_sensitive(word) for word in value.split())
    if isinstance(value, dict):
        return any(_sensitive(item) for item in value.values())
    if isinstance(value, list):
        return any(_sensitive(item) for item in value)
    return False


@dataclass(frozen=True)
class _Inputs:
    base: str
    head: str
    original_sha256: str | None


def _input_commit(value: object) -> str:
    if not isinstance(value, str) or not exact_oid(value):
        raise _Unavailable("context_commits_unconfirmed")
    return value


def _inputs(label: str, task: Mapping[str, object], draft: Mapping[str, object]) -> _Inputs:
    if task["scope"] != [label] or draft["scope"] != [label]:
        raise _Unavailable("context_scope_mismatch")
    if _sensitive(draft):
        raise _Unavailable("context_copy_content_unavailable")
    inputs = task["inputs"]
    if not isinstance(inputs, dict):
        raise _Unavailable("context_commits_unconfirmed")
    base = _input_commit(inputs.get("context_base_commit"))
    head = _input_commit(inputs.get("context_head_commit"))
    rule = draft.get("quality_after_result")
    if rule is None:
        return _Inputs(base, head, None)
    if not isinstance(rule, dict) or rule.get("file") != label or not is_input_revision(rule.get("original_sha256")):
        raise _Unavailable("context_rule_unconfirmed")
    return _Inputs(base, head, rule["original_sha256"])


class _Definition(TypedDict):
    name: str
    change: str
    before_line: int | None
    after_line: int | None


def _definitions(label: str, old: bytes, new: bytes) -> list[_Definition]:
    before, old_issue = definition_inventory(old, max_tokens=CONTEXT_MAX_TOKENS)
    after, new_issue = definition_inventory(new, max_tokens=CONTEXT_MAX_TOKENS)
    comparison = compare_function_file(FunctionFile(label, before, after, old_issue, new_issue))
    if comparison["status"] != "compared":
        raise _Unavailable("context_syntax_unconfirmed")
    details: list[_Definition] = []
    for row in comparison["functions"]:
        if not bounded_label(row["name"], 512) or looks_sensitive(row["name"]):
            raise _Unavailable("context_name_unavailable")
        details.append({"name": row["name"], "change": row["change"],
                        "before_line": row["before_line"], "after_line": row["after_line"]})
    return details


def _bytes(repo: LocalGit, blob: str) -> bytes:
    data = repo.blob(blob, MAX_SOURCE_BYTES)
    if len(data) > MAX_SOURCE_BYTES or git_blob_digest(data).hex() != blob:
        raise _Unavailable("context_blob_unconfirmed")
    return data


def _observe(request: PreviewRequest, inputs: _Inputs) -> dict[str, object]:
    repo = LocalGit(request.repository)
    base_tree, head_tree = repo.tree(inputs.base), repo.tree(inputs.head)
    base_blob = repo.regular_blob_at(base_tree, request.file)
    head_blob = repo.regular_blob_at(head_tree, request.file)
    old, new = _bytes(repo, base_blob), _bytes(repo, head_blob)
    if inputs.original_sha256 is not None and hashlib.sha256(new).hexdigest() != inputs.original_sha256:
        raise _Unavailable("context_head_original_mismatch")
    definitions = _definitions(request.file, old, new)
    context: dict[str, object] = {"scope": "one_regular_file_definition_syntax", "file": request.file,
               "base_commit": inputs.base, "base_tree": base_tree, "base_blob": base_blob,
               "head_commit": inputs.head, "head_tree": head_tree, "head_blob": head_blob,
               "content": "same_bytes" if old == new else "different_bytes",
               "definition_changes": len(definitions), "definitions": definitions}
    if len(compact_json(context).encode("ascii")) > _CONTEXT_BYTES:
        raise _Unavailable("context_output_limit")
    return context


def preview_denial(report: dict[str, object]) -> dict[str, object]:
    """Ordinary denials stay verbatim unless even a task identifier looks sensitive."""
    if not _sensitive(report):
        return report
    admission = report.get("admission")
    return {"schema_version": 1, "status": "not_prepared", "reason": report["reason"],
            "admission": {"status": admission.get("status") if isinstance(admission, dict) else "recheck"},
            "authorization": "not_evaluated", "draft": None, "context": None}


def context_preview(request: PreviewRequest, task: Mapping[str, object],
                    draft: Mapping[str, object]) -> tuple[dict[str, object], int]:
    """Only invoked after canonical before-dispatch preparation has produced this exact draft."""
    report: dict[str, object] = {"schema_version": 1, "kind": "strict_manual_context_preview",
                                 "authorization": "not_evaluated", "acceptance": "not_evaluated",
                                 "execution": "not_performed", "transmission": "not_performed",
                                 "status": "not_prepared", "draft": None, "context": None}
    try:
        context = _observe(request, _inputs(request.file, task, draft))
    except _Unavailable as error:
        return {**report, "reason": str(error)}, 4
    except (OSError, ValueError, subprocess.SubprocessError):
        return {**report, "reason": "context_unavailable"}, 4
    return {**report, "status": "preview_ready", "draft": draft, "context": context}, 0
