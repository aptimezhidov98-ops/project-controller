"""Bounded manual selection of owner-recorded lesson claims at an exact commit."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field

from . import lessons as registry
from .git_change_inventory import LocalGit
from .json_input import decode_local_json
from .lesson_git_scope import LessonGitScope, confirm_state_ancestry
from .project_plan_view import (
    BoundPlanBytes,
    confirm_bound_file,
    require_project_available,
)
from .workspace_store import DirectoryBinding

_MAX_ENTRIES = 256
_MAX_CARDS = 64
_MAX_CHECKS = 12
_MAX_SUGGESTIONS = 3
_MAX_TEXT_CHARS = 1500
_MAX_OUTPUT_BYTES = 4096
_REGISTRY_NAME = re.compile(r"lesson-([a-z0-9][a-z0-9_-]{0,47})(?:\.(review|retired))?\.json")
_TEXT_FIELDS = ("condition", "action", "exception", "invalidate_on")
_DirStamp = tuple[int, int, int, int]


class _Unconfirmed(ValueError):
    def __init__(self, issue: str):
        super().__init__(issue)
        self.issue = issue


@dataclass(frozen=True)
class _Listing:
    names: tuple[str, ...]
    stamp: _DirStamp


def _dir_stamp(state: DirectoryBinding, parent: int | None) -> _DirStamp:
    info = os.fstat(parent) if parent is not None else os.lstat(state.path)
    if (str(info.st_dev), str(info.st_ino)) != (state.device, state.inode):
        raise _Unconfirmed("registry_changed")
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _directory_snapshot(state: DirectoryBinding) -> _Listing:
    names: list[str] = []
    with registry._private_access(state) as parent:
        stamp = _dir_stamp(state, parent)
        with os.scandir(parent if parent is not None else state.path) as entries:
            for entry in entries:
                names.append(entry.name)
                if len(names) > _MAX_ENTRIES:
                    raise _Unconfirmed("registry_entry_cap")
        if _dir_stamp(state, parent) != stamp or len(set(names)) != len(names):
            raise _Unconfirmed("registry_changed")
        require_project_available(state)
        confirm_state_ancestry(state)
    return _Listing(tuple(sorted(names)), stamp)


def _confirm_directory_stamp(state: DirectoryBinding, expected: _Listing) -> None:
    with registry._private_access(state) as parent:
        if _dir_stamp(state, parent) != expected.stamp:
            raise _Unconfirmed("registry_changed")
        require_project_available(state)
        confirm_state_ancestry(state)


def _identities(listing: _Listing) -> dict[str, set[str]]:
    identities: dict[str, set[str]] = {}
    if registry._HEADER not in listing.names:
        raise _Unconfirmed("registry_unconfirmed")
    for name in listing.names:
        if name == registry._HEADER:
            continue
        lower = name.casefold()
        if lower.startswith(".pc-plan-"):
            raise _Unconfirmed("pending_registry_entry")
        if not lower.startswith("lesson-"):
            continue  # count ordinary unrecognized names, never open or echo them
        match = _REGISTRY_NAME.fullmatch(name)
        if match is None or not registry._lesson_id(match[1]):
            raise _Unconfirmed("malformed_registry_name")
        identities.setdefault(match[1], set()).add(match[2] or "card")
    if len(identities) > _MAX_CARDS:
        raise _Unconfirmed("candidate_cap")
    if any("card" not in kinds for kinds in identities.values()):
        raise _Unconfirmed("orphan_receipt")
    return identities


@dataclass(frozen=True)
class _Entry:
    candidate: registry._Candidate
    sidecars: registry._Sidecars


def _read_records(binding: registry._Binding, header: BoundPlanBytes, identities: dict[str, set[str]]) -> list[_Entry]:
    records = []
    for card_id, kinds in sorted(identities.items()):
        candidate = registry._read_candidate(binding, card_id, header=header)
        sidecars = registry._observe_sidecars(binding, candidate)
        if not sidecars.integrity:
            raise _Unconfirmed("registry_unconfirmed")
        if ((sidecars.review.file is not None) != ("review" in kinds)
                or (sidecars.retired.file is not None) != ("retired" in kinds)):
            raise _Unconfirmed("registry_changed")
        records.append(_Entry(candidate, sidecars))
    return records


def _confirm_members(binding: registry._Binding, records: list[_Entry]) -> None:
    for entry in records:
        candidate = entry.candidate
        confirm_bound_file(binding.state, registry._path(binding.state, registry._name(candidate.card["id"])),
                           candidate.stored.stamp)
        # Present receipts are re-confirmed after the final directory enumeration;
        # absent receipts are represented by the checked names and directory stamp.
        for kind, sidecar in (("review", entry.sidecars.review), ("retired", entry.sidecars.retired)):
            if sidecar.file is not None:
                name = f"lesson-{candidate.card['id']}.{kind}.json"
                confirm_bound_file(binding.state, registry._path(binding.state, name), sidecar.file.stamp)


def _confirm_scan(binding: registry._Binding, scope: LessonGitScope, header: BoundPlanBytes,
                  listing: _Listing, records: list[_Entry]) -> None:
    for entry in records:
        if registry._observe_sidecars(binding, entry.candidate) != entry.sidecars:
            raise _Unconfirmed("registry_changed")
    if _directory_snapshot(binding.state) != listing:
        raise _Unconfirmed("registry_changed")
    _confirm_members(binding, records)
    scope.confirm()
    registry._confirm_header(binding, header)
    _confirm_directory_stamp(binding.state, listing)


@dataclass(frozen=True)
class _Match:
    rank: int
    kind: str
    entry: _Entry


def _match(entry: _Entry, topic: str | None, path: str | None) -> _Match | None:
    card = entry.candidate.card
    topic_hit = topic is not None and card["topic"].casefold() == topic.casefold()
    prefix = path is not None and path.endswith("/")
    path_hit = path is not None and any(label.startswith(path) if prefix else label == path for label in card["scope"])
    if topic_hit and path_hit:
        return _Match(0, "both", entry)
    if path_hit:
        return _Match(2, "directory_prefix", entry) if prefix else _Match(1, "exact_path", entry)
    if topic_hit:
        return _Match(3, "topic", entry)
    if topic is None and path is None:
        return _Match(4, "unfiltered", entry)
    return None


def _rank_records(records: list[_Entry], topic: str | None, path: str | None) -> tuple[list[_Match], dict[str, int]]:
    reviewed = [entry for entry in records if entry.sidecars.status == "owner_recorded_review_claim"]
    subjects = Counter(entry.candidate.card["subject"].casefold() for entry in reviewed)
    conflicts = {subject for subject, count in subjects.items() if count > 1}
    matches = []
    for entry in reviewed:
        if entry.candidate.card["subject"].casefold() not in conflicts:
            match = _match(entry, topic, path)
            if match is not None:
                matches.append(match)
    matches.sort(key=lambda item: (item.rank, item.entry.candidate.card["id"]))
    counts = {"candidates": len(records), "reviewed": len(reviewed),
              "retired": sum(entry.sidecars.status == "retired" for entry in records),
              "pending": sum(entry.sidecars.status == "candidate" for entry in records),
              "conflict_subjects": len(conflicts), "conflict_claims": sum(subjects[key] for key in conflicts),
              "matched": len(matches)}
    return matches, counts


@dataclass
class _Evidence:
    repository: LocalGit
    tree: str
    fixes: dict[tuple[str, ...], dict] = field(default_factory=dict)
    target: dict[str, str | None] = field(default_factory=dict)

    def matches(self, entry: _Entry) -> bool:
        card = entry.candidate.card
        review = entry.sidecars.review.file
        if review is None:
            raise _Unconfirmed("review_evidence_unconfirmed")
        claim = decode_local_json(review.data, max_depth=6)
        key = (card["fix_commit"], card["test_path"], card["test_name"], *sorted(card["scope"]))
        if key not in self.fixes:
            self.fixes[key] = registry._review_evidence(self.repository, card)
        observed = self.fixes[key]
        if any(claim[field] != observed[field] for field in ("fix_commit", "fix_tree", "blobs", "test_definition")):
            raise _Unconfirmed("review_evidence_unconfirmed")
        for path, oid in observed["blobs"].items():
            if path not in self.target:
                self.target[path] = self.repository.normal_blob_or_missing(self.tree, path)
            if self.target[path] != oid:
                return False
        # Equal literal normal-mode Git OIDs refer to the same already verified bytes.
        return True


def _suggestion(match: _Match, include: bool) -> dict:
    entry, kind = match.entry, match.kind
    item = {"id": entry.candidate.card["id"], "card_sha256": entry.candidate.pin,
            "review_claim_sha256": entry.sidecars.review.pin, "match": kind, "scope_evidence": "same_verified_blobs"}
    if include:
        item["text"] = {key: entry.candidate.card[key] for key in _TEXT_FIELDS}
    return item


def _evaluate(repository: LocalGit, tree: str, ranked: list[_Match], include: bool) -> tuple[list[dict], dict[str, int]]:
    evidence = _Evidence(repository, tree)
    checked = ranked[:_MAX_CHECKS]
    eligible = []
    try:
        for match in checked:
            if evidence.matches(match.entry):
                eligible.append(_suggestion(match, include))
    except _Unconfirmed:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise _Unconfirmed("review_evidence_unconfirmed") from error
    return eligible, {"checked": len(checked), "eligible": len(eligible), "stale": len(checked) - len(eligible),
                      "unconfirmed": 0, "omitted_checks": len(ranked) - len(checked), "omitted_suggestions": len(eligible)}


def _failure(revision: str, issue: str) -> dict:
    return {"status": "unconfirmed", "integrity": "unconfirmed", "issue": issue,
            "revision": revision, "tree": None, "counts": None, "suggestions": []}


def suggest(binding: registry._Binding, repository: LocalGit, scope: LessonGitScope, args: argparse.Namespace) -> dict:
    revision = args.revision[0]
    try:
        tree = repository.tree(revision)
    except (OSError, ValueError, subprocess.SubprocessError):
        return _failure(revision, "target_unconfirmed")
    try:
        listing = _directory_snapshot(binding.state)
        identities = _identities(listing)
        header = registry._read_header(binding)
        records = _read_records(binding, header, identities)
        ranked, counts = _rank_records(records, args.topic[0] if args.topic else None, args.path[0] if args.path else None)
        eligible, evaluated = _evaluate(repository, tree, ranked, bool(args.include_text))
        _confirm_scan(binding, scope, header, listing, records)
    except _Unconfirmed as error:
        return _failure(revision, error.issue)
    except (OSError, ValueError, subprocess.SubprocessError, NotImplementedError):
        return _failure(revision, "registry_unconfirmed")
    conflict, capped = bool(counts["conflict_subjects"]), bool(evaluated["omitted_checks"])
    issue = "conflict_and_evidence_cap" if conflict and capped else "conflicting_subjects" if conflict else "evidence_cap" if capped else None
    result = {"status": "incomplete" if issue else "observed", "integrity": "confirmed", "issue": issue,
              "revision": revision, "tree": tree, "project_sha256": header.digest,
              "counts": {"entries": len(listing.names), **counts, **evaluated}, "suggestions": eligible}
    if counts["candidates"] == _MAX_CARDS:
        result["capacity_warning"] = {"scope": "suggest_cards", "status": "limit_reached", "limit": _MAX_CARDS}
    return result


def _output_size(report: dict, result: dict) -> int:
    # Use the exact same compact ASCII-escaped UTF-8 output as the CLI; reserve CRLF.
    return len(json.dumps({**report, **result}, ensure_ascii=True, separators=(",", ":")).encode("utf-8")) + 2


def bound_suggestions(report: dict, result: dict) -> dict:
    if result["counts"] is None:
        return result
    eligible = result["suggestions"]
    selected: list[dict] = []
    counts = {**result["counts"], "omitted_suggestions": len(eligible)}
    view = {**result, "counts": counts, "suggestions": selected}
    chars = 0
    for item in eligible[:_MAX_SUGGESTIONS]:
        cost = sum(len(value) for value in item.get("text", {}).values())
        proposed = {**view, "suggestions": [*selected, item]}
        if chars + cost > _MAX_TEXT_CHARS or _output_size(report, proposed) > _MAX_OUTPUT_BYTES:
            break
        selected.append(item)
        chars += cost
        counts["omitted_suggestions"] -= 1
    return view
