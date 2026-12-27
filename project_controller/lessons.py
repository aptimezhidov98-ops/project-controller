"""Owner-local immutable regression candidates, never permission or verified review."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NoReturn

from .git_change_inventory import LocalGit, exact_oid
from .github import GitHubError, validate_repository
from .handoff import looks_sensitive
from .json_input import decode_local_json
from .lesson_git_scope import LessonGitScope, confirm_state_ancestry
from .local_file import is_windows_reserved, validate_local_path
from .plan_transition_evidence import PinnedEvidenceReader
from .project_plan_save import PublicationUnconfirmed, publish_plan_bytes
from .project_plan_view import (
    BoundPlanBytes,
    confirm_bound_file,
    project_root_access,
    read_bound_file,
    require_project_available,
)
from .quality_report import is_module_component, is_source_label
from .source_paths import permitted_manifest_path
from .task_plan import is_input_revision, is_task_id
from .workspace_store import DirectoryBinding, bind_local_directory

_HEADER = "lesson-project.json"
_MAX_CARD = 4096
_MAX_HEADER = 16 * 1024
_MAX_STORED = 8 * 1024
_LESSON_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_TEXT_LIMITS = {"condition": 240, "before": 240, "after": 240, "action": 240, "exception": 120,
                "invalidate_on": 240}
_CARD_KEYS = {"schema_version", "kind", "id", "proposer", "topic", "subject", "scope", "fix_commit",
              "test_path", "test_name", *_TEXT_LIMITS}
_SENSITIVE_TEXT = re.compile(
    r"\b(?:password|credential|secret|token|api[_ -]?key|private[_ -]?key|authorization)\s*[:=]|"
    r"\bbearer\s+\S+|(?:^|[\s('\"=])(?:[A-Za-z]:[\\/]|[\\/]{2}|/[^\s/])|://", re.IGNORECASE | re.ASCII)


def _canonical(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _label(value: object) -> bool:
    return (isinstance(value, str) and is_task_id(value) and permitted_manifest_path(value))


def _lesson_id(value: object) -> bool:
    return isinstance(value, str) and value != "project" and _LESSON_ID.fullmatch(value) is not None and permitted_manifest_path(value)


def _python_path(value: object) -> bool:
    return (isinstance(value, str) and is_source_label(value) and permitted_manifest_path(value)
            and not any(is_windows_reserved(part) for part in value.split("/")))


def _test_name(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 120 and permitted_manifest_path(value)
            and all(is_module_component(part) for part in value.split("."))
            and value.rsplit(".", 1)[-1].startswith("test_") and value.rsplit(".", 1)[-1] != "test_")


def _text(value: object, limit: int) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= limit and value.isprintable()
            and value == value.strip() and not looks_sensitive(value) and _SENSITIVE_TEXT.search(value) is None)


def _card(value: object) -> dict:
    if (not isinstance(value, dict) or set(value) != _CARD_KEYS or type(value["schema_version"]) is not int
            or value["schema_version"] != 1 or value["kind"] != "regression_lesson_v1"):
        raise ValueError("Invalid candidate shape.")
    if not _lesson_id(value["id"]) or not all(_label(value[key]) for key in ("proposer", "topic", "subject")):
        raise ValueError("Invalid candidate labels.")
    scope = value["scope"]
    if (not isinstance(scope, list) or not 1 <= len(scope) <= 4 or not all(_python_path(path) for path in scope)
            or len(set(scope)) != len(scope) or not _python_path(value["test_path"])
            or not _test_name(value["test_name"]) or not exact_oid(value["fix_commit"])):
        raise ValueError("Invalid declared candidate evidence.")
    if not all(_text(value[key], limit) for key, limit in _TEXT_LIMITS.items()) or len(_canonical(value)) > _MAX_CARD:
        raise ValueError("Invalid candidate text or size.")
    return value


def _owner_mode(info: os.stat_result, mode: int) -> bool:
    return info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == mode


@contextmanager
def _private_access(state: DirectoryBinding) -> Iterator[int | None]:
    with project_root_access(state) as parent:
        if parent is not None and not _owner_mode(os.fstat(parent), 0o700):
            raise ValueError("Private state directory unconfirmed.")
        yield parent


def _path(state: DirectoryBinding, name: str) -> str:
    return str(Path(state.path) / name)


def _read_private(state: DirectoryBinding, name: str, limit: int) -> BoundPlanBytes:
    path = _path(state, name)
    with _private_access(state) as parent:
        observed = read_bound_file(state, path, limit)
        if parent is not None:
            info = os.lstat(name, dir_fd=parent)
            if (not _owner_mode(info, 0o600)
                    or (info.st_dev, info.st_ino) != (observed.stamp.device, observed.stamp.inode)):
                raise ValueError("Private state file unconfirmed.")
        confirm_bound_file(state, path, observed.stamp)
        return observed


@dataclass(frozen=True)
class _Binding:
    state: DirectoryBinding
    repository: DirectoryBinding
    label: str

    def confirm(self) -> None:
        require_project_available(self.repository)
        with _private_access(self.state):
            confirm_state_ancestry(self.state)

    def header(self) -> bytes:
        data = _canonical({"schema_version": 1, "kind": "lesson_project_v1", "repo": self.label,
                           "repository": asdict(self.repository), "state": asdict(self.state)})
        if len(data) > _MAX_HEADER:
            raise ValueError("Binding exceeds limit.")
        return data


def _bind(state_path: str, repository_path: str, label: str) -> tuple[_Binding, LocalGit, LessonGitScope]:
    state, repository = bind_local_directory(state_path), bind_local_directory(repository_path)
    state_root, repo_root = Path(state.path), Path(repository.path)
    if (state_root.is_relative_to(repo_root) or repo_root.is_relative_to(state_root)
            or (state.device, state.inode) == (repository.device, repository.inode)):
        raise ValueError("State and repository must be separate.")
    binding = _Binding(state, repository, label)
    git = LocalGit(repository.path, root_check=binding.confirm)
    return binding, git, LessonGitScope.bind(git, state)


def _read_header(binding: _Binding) -> BoundPlanBytes:
    observed = _read_private(binding.state, _HEADER, _MAX_HEADER)
    if observed.data != binding.header():
        raise ValueError("Binding unconfirmed.")
    return observed


def _confirm_header(binding: _Binding, expected: BoundPlanBytes) -> None:
    binding.confirm()
    if _read_header(binding) != expected:
        raise ValueError("Header changed.")


def _name(card_id: str) -> str:
    return f"lesson-{card_id}.json"


def _wrapper(header: BoundPlanBytes, card: dict) -> bytes:
    data = _canonical({"schema_version": 1, "kind": "lesson_candidate_v1", "status": "candidate",
                       "project_sha256": header.digest, "card_sha256": _sha(_canonical(card)), "card": card})
    if len(data) > _MAX_STORED:
        raise ValueError("Candidate exceeds storage limit.")
    return data


def _initialize(binding: _Binding, scope: LessonGitScope) -> dict:
    def reopen() -> BoundPlanBytes:
        scope.confirm()
        return _read_header(binding)

    saved = publish_plan_bytes(binding.state, _path(binding.state, _HEADER), binding.header(),
                               current=scope.confirm, reopen=reopen)
    return {"status": "initialized", "project_sha256": saved.digest}


def _verify_scope(repository: LocalGit, card: dict) -> None:
    tree = repository.tree(card["fix_commit"])
    for path in sorted(set(card["scope"]) | {card["test_path"]}):
        # Only the regular tracked label at the declared commit, not source/test bytes.
        repository.regular_blob_at(tree, path)


def _add(binding: _Binding, repository: LocalGit, scope: LessonGitScope, args: argparse.Namespace) -> dict:
    header = _read_header(binding)
    reader = PinnedEvidenceReader()
    raw = reader(args.file[0], _MAX_CARD, expected_sha256=args.sha256[0])
    card = _card(decode_local_json(raw, max_depth=4))
    _verify_scope(repository, card)
    name = _name(card["id"])
    data = _wrapper(header, card)

    def current() -> None:
        scope.confirm()
        _confirm_header(binding, header)
        reader.confirm()

    def reopen() -> BoundPlanBytes:
        current()
        return _read_private(binding.state, name, _MAX_STORED)

    publish_plan_bytes(binding.state, _path(binding.state, name), data, current=current, reopen=reopen)
    return {"status": "candidate", "project_sha256": header.digest, "card_sha256": _sha(_canonical(card))}


def _show(binding: _Binding, scope: LessonGitScope, card_id: str) -> dict:
    header = _read_header(binding)
    name = _name(card_id)
    observed = _read_private(binding.state, name, _MAX_STORED)
    wrapper = decode_local_json(observed.data, max_depth=6)
    card = _card(wrapper.get("card") if isinstance(wrapper, dict) else None)
    if card["id"] != card_id or observed.data != _wrapper(header, card):
        raise ValueError("Candidate identity unconfirmed.")
    scope.confirm()
    _confirm_header(binding, header)
    confirm_bound_file(binding.state, _path(binding.state, name), observed.stamp)
    return {"status": "candidate", "project_sha256": header.digest, "card_sha256": _sha(_canonical(card)), "card": card}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error("Invalid lessons arguments; see lessons --help.")


def _declared_repo(value: str) -> str:
    validate_repository(value)
    if len(value) > 128 or not permitted_manifest_path(value):
        raise ValueError("Invalid declared repository label.")
    return "github.com/" + value.lower()


def _local_path(value: str, *, absolute: bool) -> None:
    validate_local_path(value)
    path = Path(value)
    if (not value or not value.isprintable() or len(value.encode("utf-8")) > 4096 or ".." in path.parts
            or (absolute and not path.is_absolute()) or (path.drive and not path.is_absolute())):
        raise ValueError("Invalid explicit path.")


def _arguments(argv: list[str]) -> argparse.Namespace:
    parser = _Parser(prog="project_controller lessons", allow_abbrev=False,
                     description="Store owner-local regression candidates without creating approvals.")
    for flag in ("--state-dir", "--repository", "--repo"):
        parser.add_argument(flag, action="append", required=True)
    modes = parser.add_subparsers(dest="operation", required=True)
    modes.add_parser("init", allow_abbrev=False)
    add = modes.add_parser("add", allow_abbrev=False)
    add.add_argument("--file", action="append", required=True)
    add.add_argument("--sha256", action="append", required=True)
    add.add_argument("--confirm-sanitized", action="count", default=0)
    show = modes.add_parser("show", allow_abbrev=False)
    show.add_argument("--id", action="append", required=True)
    args = parser.parse_args(argv)
    if any(len(values) != 1 for values in (args.state_dir, args.repository, args.repo)):
        parser.error("Expected one explicit binding.")
    try:
        args.label = _declared_repo(args.repo[0])
        _local_path(args.state_dir[0], absolute=True)
        _local_path(args.repository[0], absolute=True)
        if args.operation == "add":
            if (len(args.file) != 1 or len(args.sha256) != 1 or not is_input_revision(args.sha256[0])
                    or args.confirm_sanitized != 1):
                parser.error("Expected one pinned and sanitized candidate.")
            _local_path(args.file[0], absolute=False)
        if args.operation == "show" and (len(args.id) != 1 or not _lesson_id(args.id[0])):
            parser.error("Expected one candidate ID.")
    except (ValueError, GitHubError):
        parser.error("Invalid explicit binding or input.")
    return args


def lessons_command(argv: list[str]) -> int:
    args = _arguments(argv)
    report = {"kind": "lesson_registry_v1", "operation": args.operation, "evidence": "unverified",
              "authority": "not_evaluated", "acceptance": "not_evaluated", "authorization": "not_evaluated"}
    try:
        binding, repository, scope = _bind(args.state_dir[0], args.repository[0], args.label)
        if args.operation == "init":
            result = _initialize(binding, scope)
        elif args.operation == "add":
            result = _add(binding, repository, scope, args)
        else:
            result = _show(binding, scope, args.id[0])
    except PublicationUnconfirmed:
        result, code = {"status": "publication_unconfirmed"}, 4
    except (OSError, ValueError, GitHubError, subprocess.SubprocessError, NotImplementedError):
        result, code = {"status": "unconfirmed"}, 4
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    else:
        code = 0
    print(json.dumps({**report, **result}, ensure_ascii=True, separators=(",", ":")))
    return code
