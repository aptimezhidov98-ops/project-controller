"""Map an existing direct observation to a unique line alignment of two pinned Git blobs."""

import hashlib
import subprocess
from time import monotonic
from typing import Literal, TypedDict

from .finding_locations import FindingLocations
from .git_change_inventory import LocalChangeSet, LocalGit, git_blob_digest
from .quality import MAX_SOURCE_BYTES

_MAX_LINES = 1024
_MAX_CELLS = 64 * 1024
_MAX_REMOVED_RANGES = 64


class _Position(TypedDict):
    line: int
    relation: Literal["inside_change", "outside_change"]


class FindingDiffLines(TypedDict):
    state: Literal["mapped", "unavailable"]
    reason: str
    binding: dict[str, str] | None
    positions: list[_Position] | None
    removed_base_ranges: list[tuple[int, int]] | None


class _CannotMap(Exception):
    """Fixed diagnostic codes only; never include source or paths."""


def _unavailable(reason: str) -> FindingDiffLines:
    return {"state": "unavailable", "reason": reason, "binding": None, "positions": None, "removed_base_ranges": None}


def _before_deadline(deadline: float) -> None:
    if monotonic() >= deadline:
        raise _CannotMap("deadline_exceeded")


def _lines(repository: LocalGit, oid: str, candidate_pin: str | None = None) -> list[bytes]:
    data = repository.blob(oid, MAX_SOURCE_BYTES)
    if len(data) > MAX_SOURCE_BYTES or git_blob_digest(data).hex() != oid:
        raise _CannotMap("blob_mismatch")
    if candidate_pin is not None and hashlib.sha256(data).hexdigest() != candidate_pin:
        raise _CannotMap("blob_mismatch")
    # Python normalizes bare CR to a newline, but a Git text line is LF-delimited.
    if b"\r" in data.replace(b"\r\n", b""):
        raise _CannotMap("ambiguous_line_endings")
    if data.count(b"\n") + int(bool(data) and not data.endswith(b"\n")) > _MAX_LINES:
        raise _CannotMap("comparison_limit")
    return data.splitlines(keepends=True)


def _prefix_lengths(base: list[bytes], result: list[bytes], deadline: float) -> list[list[int]]:
    """Longest common subsequence lengths for each pair of prefixes."""
    table = [[0] * (len(result) + 1)]
    for line in base:
        _before_deadline(deadline)
        previous = table[-1]
        row = [0]
        for j, other in enumerate(result):
            row.append(previous[j] + 1 if line == other else max(previous[j + 1], row[-1]))
        table.append(row)
    return table


def _unchanged(base: list[bytes], result: list[bytes], deadline: float) -> dict[int, tuple[int, int]]:
    if (len(base) + 1) * (len(result) + 1) > _MAX_CELLS:
        raise _CannotMap("comparison_limit")
    prefixes = _prefix_lengths(base, result, deadline)
    suffixes = _prefix_lengths(base[::-1], result[::-1], deadline)
    longest = prefixes[-1][-1]
    matches: dict[int, tuple[int, int]] = {}
    for i, line in enumerate(base):
        _before_deadline(deadline)
        for j, other in enumerate(result):
            rank = prefixes[i][j]
            # This pair can occupy rank in a longest alignment exactly when
            # optimal prefix + this match + optimal suffix reaches longest.
            if line == other and rank + 1 + suffixes[len(base) - i - 1][len(result) - j - 1] == longest:
                if rank in matches:
                    raise _CannotMap("ambiguous_alignment")
                matches[rank] = (i + 1, j + 1)
    return matches


def _removed_ranges(size: int, unchanged: set[int]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for line in range(1, size + 1):
        if line not in unchanged:
            if ranges and ranges[-1][1] == line - 1:
                ranges[-1] = ranges[-1][0], line
            else:
                ranges.append((line, line))
            if len(ranges) > _MAX_REMOVED_RANGES:
                raise _CannotMap("comparison_limit")
    return ranges


def map_finding_lines(diff: LocalChangeSet, locations: FindingLocations, *, current: bool) -> FindingDiffLines:
    """Compare only complete, current direct coordinates, without affecting their assessment."""
    binding = locations["binding"]
    if not current or locations["state"] != "available" or binding is None or binding["tree"] != diff.tree:
        return _unavailable("incomplete_locations")
    change = next((c for c in diff.changes if c.path == locations["file"] and c.supports_file_review), None)
    if change is None:
        return _unavailable("unsupported_change")
    deadline = diff.repository.deadline
    try:
        _before_deadline(deadline)
        base = _lines(diff.repository, change.base_blob)
        result = _lines(diff.repository, change.result_blob, binding["candidate_sha256"])
        if any(not 1 <= line <= len(result) for line in locations["lines"]):
            raise _CannotMap("invalid_coordinate")
        matched = _unchanged(base, result, deadline).values()
        kept = {new for _, new in matched}
        positions: list[_Position] = [{"line": n, "relation": "outside_change" if n in kept else "inside_change"}
                                      for n in locations["lines"]]
        removed = _removed_ranges(len(base), {old for old, _ in matched})
        _before_deadline(deadline)
    except _CannotMap as error:
        return _unavailable(str(error))
    except (OSError, ValueError, subprocess.SubprocessError):
        return _unavailable("pinned_blob_unavailable")
    return {"state": "mapped", "reason": "unique_line_alignment", "positions": positions, "removed_base_ranges": removed,
            "binding": {"base_blob": change.base_blob, "result_blob": change.result_blob}}
