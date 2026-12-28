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
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Literal, NoReturn

from .git_change_inventory import LocalGit, exact_oid, git_blob_digest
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
from .python_function_inventory import definition_locations
from .python_imports import CONTEXT_MAX_TOKENS
from .quality_report import MAX_SOURCE_BYTES, is_module_component, is_source_label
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


@dataclass(frozen=True)
class _Candidate:
    header: BoundPlanBytes
    stored: BoundPlanBytes
    card: dict

    @property
    def pin(self) -> str:
        return _sha(_canonical(self.card))


def _read_candidate(binding: _Binding, card_id: str, pin: str | None = None, *,
                    header: BoundPlanBytes | None = None) -> _Candidate:
    if header is None:
        header = _read_header(binding)
    observed = _read_private(binding.state, _name(card_id), _MAX_STORED)
    wrapper = decode_local_json(observed.data, max_depth=6)
    card = _card(wrapper.get("card") if isinstance(wrapper, dict) else None)
    candidate = _Candidate(header, observed, card)
    if card["id"] != card_id or observed.data != _wrapper(header, card) or (pin is not None and candidate.pin != pin):
        raise ValueError("Candidate identity unconfirmed.")
    return candidate


def _confirm_candidate(binding: _Binding, scope: LessonGitScope, candidate: _Candidate) -> None:
    scope.confirm()
    _confirm_header(binding, candidate.header)
    if _read_private(binding.state, _name(candidate.card["id"]), _MAX_STORED) != candidate.stored:
        raise ValueError("Candidate changed.")


def _show(binding: _Binding, scope: LessonGitScope, card_id: str) -> dict:
    candidate = _read_candidate(binding, card_id)
    _confirm_candidate(binding, scope, candidate)
    return {"status": "candidate", "project_sha256": candidate.header.digest, "card_sha256": candidate.pin,
            "card": candidate.card}


_RecordKind = Literal["review", "retired"]
_CLAIM_MODES = {"review", "retire", "status"}


def _sidecar_name(candidate: _Candidate, kind: _RecordKind) -> str:
    return f"lesson-{candidate.card['id']}.{kind}.json"


def _read_optional(state: DirectoryBinding, name: str) -> BoundPlanBytes | None:
    with _private_access(state) as parent:
        observed: BoundPlanBytes | None
        try:
            os.lstat(name if parent is not None else _path(state, name), dir_fd=parent)
        except FileNotFoundError:
            observed = None
        else:
            observed = _read_private(state, name, _MAX_STORED)
        # An absent leaf in a moved directory descriptor is not current absence.
        require_project_available(state)
        confirm_state_ancestry(state)
        return observed


def _time_valid(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 25:
        return False
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return False
    return timestamp.tzinfo == timezone.utc and timestamp.isoformat(timespec="seconds") == value


def _reviewer(value: object, card: dict) -> bool:
    return isinstance(value, str) and _label(value) and value.casefold() != card["proposer"].casefold()


def _record_base(candidate: _Candidate, kind: _RecordKind, reason: str, recorded_at: str) -> dict:
    review = kind == "review"
    return {"schema_version": 1, "kind": "lesson_review_claim_v1" if review else "lesson_retirement_v1",
            "id": candidate.card["id"], "project_sha256": candidate.header.digest, "card_sha256": candidate.pin,
            "status": "owner_recorded_review_claim" if review else "retired", "reason": reason,
            "recorded_at": recorded_at}


def _scope_paths(card: dict) -> set[str]:
    return set(card["scope"]) | {card["test_path"]}


def _review_shape(value: dict, card: dict) -> bool:
    tree = value.get("fix_tree")
    response_pin = value.get("response_sha256")
    if (not is_input_revision(response_pin) or response_pin == "0" * 64 or not _reviewer(value.get("reviewer"), card)
            or value.get("fix_commit") != card["fix_commit"] or not isinstance(tree, str) or not exact_oid(tree)):
        return False
    blobs, definition = value.get("blobs"), value.get("test_definition")
    if (not isinstance(blobs, dict) or set(blobs) != _scope_paths(card) or not all(exact_oid(oid) for oid in blobs.values())
            or not isinstance(definition, dict) or type(definition.get("line")) is not int
            or not 1 <= definition["line"] <= MAX_SOURCE_BYTES + 1):
        return False
    return definition == {"path": card["test_path"], "name": card["test_name"],
                          "blob": blobs[card["test_path"]], "line": definition["line"]}


def _record_valid(value: object, candidate: _Candidate, kind: _RecordKind) -> bool:
    if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
            or not _text(value.get("reason"), 240) or not _time_valid(value.get("recorded_at"))):
        return False
    expected = _record_base(candidate, kind, value["reason"], value["recorded_at"])
    if kind == "review":
        if not _review_shape(value, candidate.card):
            return False
        expected.update({key: value[key] for key in ("response_sha256", "reviewer", "fix_commit", "fix_tree",
                                                     "blobs", "test_definition")})
    return value == expected


@dataclass(frozen=True)
class _Sidecar:
    file: BoundPlanBytes | None = None
    valid: bool = True

    @property
    def pin(self) -> str | None:
        return self.file.digest if self.valid and self.file is not None else None


def _observe_sidecar(binding: _Binding, candidate: _Candidate, kind: _RecordKind) -> _Sidecar:
    observed = None
    try:
        observed = _read_optional(binding.state, _sidecar_name(candidate, kind))
        if observed is None:
            return _Sidecar()
        record = decode_local_json(observed.data, max_depth=6)
        return _Sidecar(observed, _record_valid(record, candidate, kind) and observed.data == _canonical(record))
    except (OSError, ValueError, NotImplementedError):
        return _Sidecar(observed, valid=False)


@dataclass(frozen=True)
class _Sidecars:
    review: _Sidecar
    retired: _Sidecar

    @property
    def integrity(self) -> bool:
        return self.review.valid and self.retired.valid

    @property
    def status(self) -> str:
        if self.retired.pin is not None:
            return "retired"
        if not self.integrity:
            return "unconfirmed"
        return "owner_recorded_review_claim" if self.review.pin is not None else "candidate"

    def metadata(self, candidate: _Candidate) -> dict:
        return {"status": self.status, "integrity": "confirmed" if self.integrity else "unconfirmed",
                "project_sha256": candidate.header.digest, "card_sha256": candidate.pin,
                "review_claim_sha256": self.review.pin, "retirement_sha256": self.retired.pin,
                "test_definition_observed": self.review.pin is not None if self.review.valid else None}

    def require_new(self, kind: _RecordKind) -> None:
        if not self.integrity or self.retired.file is not None or (kind == "review" and self.review.file is not None):
            raise ValueError("Receipt unavailable or already recorded.")


def _observe_sidecars(binding: _Binding, candidate: _Candidate) -> _Sidecars:
    return _Sidecars(_observe_sidecar(binding, candidate, "review"), _observe_sidecar(binding, candidate, "retired"))


def _claim_inputs(binding: _Binding, args: argparse.Namespace) -> tuple[_Candidate, _Sidecars]:
    candidate = _read_candidate(binding, args.id[0], args.card_sha256[0])
    return candidate, _observe_sidecars(binding, candidate)


def _status(binding: _Binding, scope: LessonGitScope, args: argparse.Namespace) -> dict:
    candidate, sidecars = _claim_inputs(binding, args)
    if _observe_sidecars(binding, candidate) != sidecars:
        raise ValueError("Receipt status changed.")
    _confirm_candidate(binding, scope, candidate)
    return sidecars.metadata(candidate)


def _response(reader: PinnedEvidenceReader, candidate: _Candidate, args: argparse.Namespace) -> dict:
    raw = reader(args.response[0], _MAX_CARD, expected_sha256=args.response_sha256[0])
    value = decode_local_json(raw, max_depth=4)
    if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
            or not _reviewer(value.get("reviewer"), candidate.card) or not _text(value.get("reason"), 240)):
        raise ValueError("Review response unconfirmed.")
    expected = {"schema_version": 1, "kind": "lesson_review_response_v1", "id": candidate.card["id"],
                "project_sha256": candidate.header.digest, "card_sha256": candidate.pin,
                "fix_commit": candidate.card["fix_commit"], "test_path": candidate.card["test_path"],
                "test_name": candidate.card["test_name"], "reviewer": value["reviewer"],
                "decision": "approve_for_manual_suggestion", "reason": value["reason"]}
    if value != expected:
        raise ValueError("Review response does not match the candidate.")
    return expected


def _review_evidence(repository: LocalGit, card: dict) -> dict:
    fix = card["fix_commit"]
    tree = repository.tree(fix)
    blobs: dict[str, str] = {}
    test_data = None
    for path in sorted(_scope_paths(card)):
        oid = repository.regular_blob_at(tree, path, expected_mode="100644")
        data = repository.blob(oid, MAX_SOURCE_BYTES)
        if len(data) > MAX_SOURCE_BYTES or git_blob_digest(data).hex() != oid:
            raise ValueError("Pinned Python blob unconfirmed.")
        blobs[path] = oid
        if path == card["test_path"]:
            test_data = data
    if test_data is None:
        raise ValueError("Test source unconfirmed.")
    locations, issue = definition_locations(test_data, max_tokens=CONTEXT_MAX_TOKENS)
    selected = locations.get(card["test_name"])
    if issue is not None or selected is None or selected.conditional or monotonic() >= repository.deadline:
        raise ValueError("Named static test definition unconfirmed.")
    return {"fix_commit": fix, "fix_tree": tree, "blobs": blobs,
            "test_definition": {"path": card["test_path"], "name": card["test_name"],
                                "blob": blobs[card["test_path"]], "line": selected.def_line}}


@dataclass(frozen=True)
class _RecordRequest:
    candidate: _Candidate
    prior: _Sidecars
    kind: _RecordKind
    record: dict
    reader: PinnedEvidenceReader | None = None


def _publish_record(binding: _Binding, scope: LessonGitScope, request: _RecordRequest) -> dict:
    candidate, prior, kind = request.candidate, request.prior, request.kind
    name = _sidecar_name(candidate, kind)
    data = _canonical(request.record)
    if len(data) > _MAX_STORED:
        raise ValueError("Receipt exceeds storage limit.")

    def inputs_current() -> None:
        _confirm_candidate(binding, scope, candidate)
        if request.reader is not None:
            request.reader.confirm()

    def current() -> None:
        if _observe_sidecars(binding, candidate) != prior:
            raise ValueError("Receipt slots changed before publication.")
        inputs_current()

    def reopen() -> BoundPlanBytes:
        after = _observe_sidecars(binding, candidate)
        target, other, expected_other = ((after.review, after.retired, prior.retired) if kind == "review"
                                         else (after.retired, after.review, prior.review))
        if not target.valid or target.file is None or target.file.data != data or other != expected_other:
            raise ValueError("Receipt slots changed after possible publication.")
        inputs_current()
        return target.file

    saved = publish_plan_bytes(binding.state, _path(binding.state, name), data, current=current, reopen=reopen)
    observed = _Sidecar(saved)
    result = _Sidecars(observed, prior.retired) if kind == "review" else _Sidecars(prior.review, observed)
    return result.metadata(candidate)


def _review(binding: _Binding, repository: LocalGit, scope: LessonGitScope, args: argparse.Namespace) -> dict:
    candidate, prior = _claim_inputs(binding, args)
    prior.require_new("review")
    reader = PinnedEvidenceReader()
    response = _response(reader, candidate, args)
    observed = _review_evidence(repository, candidate.card)
    record = _record_base(candidate, "review", response["reason"], datetime.now(timezone.utc).isoformat(timespec="seconds"))
    record.update(response_sha256=args.response_sha256[0], reviewer=response["reviewer"], **observed)
    return _publish_record(binding, scope, _RecordRequest(candidate, prior, "review", record, reader))


def _retire(binding: _Binding, scope: LessonGitScope, args: argparse.Namespace) -> dict:
    candidate, prior = _claim_inputs(binding, args)
    prior.require_new("retired")
    record = _record_base(candidate, "retired", args.reason[0], datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return _publish_record(binding, scope, _RecordRequest(candidate, prior, "retired", record))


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


def _claim_modes(modes) -> None:
    for name in ("review", "retire", "status"):
        mode = modes.add_parser(name, allow_abbrev=False)
        mode.add_argument("--id", action="append", required=True)
        mode.add_argument("--card-sha256", action="append", required=True)
        if name == "review":
            mode.add_argument("--response", action="append", required=True)
            mode.add_argument("--response-sha256", action="append", required=True)
            mode.add_argument("--attest-review-source", action="count", default=0)
        elif name == "retire":
            mode.add_argument("--reason", action="append", required=True)
            mode.add_argument("--confirm-retire", action="count", default=0)


def _claim_arguments(args: argparse.Namespace, parser: _Parser) -> None:
    if args.operation not in _CLAIM_MODES:
        return
    if (len(args.id) != 1 or not _lesson_id(args.id[0]) or len(args.card_sha256) != 1
            or not is_input_revision(args.card_sha256[0])):
        parser.error("Expected one exact pinned candidate.")
    if args.operation == "review":
        if (len(args.response) != 1 or len(args.response_sha256) != 1
                or not is_input_revision(args.response_sha256[0]) or args.attest_review_source != 1):
            parser.error("Expected one pinned and attested response.")
        _local_path(args.response[0], absolute=False)
    elif args.operation == "retire" and (len(args.reason) != 1 or not _text(args.reason[0], 240) or args.confirm_retire != 1):
        parser.error("Expected one explicit retirement reason and confirmation.")


def _suggest_path(value: str) -> bool:
    if not value.endswith("/"):
        return _python_path(value)
    prefix = value[:-1]
    return (len(prefix) <= 160 and permitted_manifest_path(prefix)
            and all(is_module_component(part) and not is_windows_reserved(part) for part in prefix.split("/")))


def _suggest_arguments(args: argparse.Namespace, parser: _Parser) -> None:
    if args.operation != "suggest":
        return
    if len(args.revision) != 1 or not exact_oid(args.revision[0]) or args.include_text > 1:
        parser.error("Expected one exact target revision.")
    if args.topic is not None and (len(args.topic) != 1 or not _label(args.topic[0])):
        parser.error("Expected one exact topic.")
    if args.path is not None and (len(args.path) != 1 or not _suggest_path(args.path[0])):
        parser.error("Expected a safe exact Python path or directory prefix.")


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
    _claim_modes(modes)
    suggest = modes.add_parser("suggest", allow_abbrev=False)
    suggest.add_argument("--revision", action="append", required=True)
    suggest.add_argument("--topic", action="append")
    suggest.add_argument("--path", action="append")
    suggest.add_argument("--include-text", action="count", default=0)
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
        _claim_arguments(args, parser)
        _suggest_arguments(args, parser)
    except (ValueError, GitHubError):
        parser.error("Invalid explicit binding or input.")
    return args


def _execute(args: argparse.Namespace, binding: _Binding, repository: LocalGit, scope: LessonGitScope) -> dict:
    if args.operation == "init":
        return _initialize(binding, scope)
    if args.operation == "add":
        return _add(binding, repository, scope, args)
    if args.operation == "show":
        return _show(binding, scope, args.id[0])
    if args.operation == "review":
        return _review(binding, repository, scope, args)
    if args.operation == "retire":
        return _retire(binding, scope, args)
    if args.operation == "suggest":
        from .lesson_selector import suggest
        return suggest(binding, repository, scope, args)
    return _status(binding, scope, args)


def lessons_command(argv: list[str]) -> int:
    args = _arguments(argv)
    report = {"kind": "lesson_registry_v1", "operation": args.operation, "evidence": "unverified",
              "authority": "not_evaluated", "acceptance": "not_evaluated", "authorization": "not_evaluated"}
    if args.operation in _CLAIM_MODES or args.operation == "suggest":
        report.update(integrity="unconfirmed", freshness="not_evaluated", reviewer_identity="declared_not_authenticated",
                      test_execution="not_observed")
    try:
        binding, repository, scope = _bind(args.state_dir[0], args.repository[0], args.label)
        result = _execute(args, binding, repository, scope)
    except PublicationUnconfirmed:
        result, code = {"status": "publication_unconfirmed"}, 4
    except (OSError, ValueError, GitHubError, subprocess.SubprocessError, NotImplementedError):
        result, code = {"status": "unconfirmed"}, 4
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    else:
        code = 4 if (result.get("integrity") == "unconfirmed"
                     or (args.operation == "suggest" and result.get("status") != "observed")) else 0
    if args.operation in _CLAIM_MODES:
        result.setdefault("test_definition_observed", None)
    if args.operation == "suggest":
        from .lesson_selector import bound_suggestions
        result.setdefault("revision", args.revision[0])
        result.setdefault("tree", None)
        result.setdefault("counts", None)
        result.setdefault("suggestions", [])
        result.setdefault("issue", "binding_unconfirmed")
        result = bound_suggestions(report, result)
    print(json.dumps({**report, **result}, ensure_ascii=True, separators=(",", ":")))
    return code
