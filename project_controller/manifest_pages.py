"""Page through permitted manifest details without storing a second index or exposing source."""

import hashlib
import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .context_imports import ReadMode
from .context_manifest import (
    MANIFEST_MAX_BYTES,
    ContextPins,
    ManifestSnapshot,
    observe_source_manifest,
)
from .git_change_inventory import InventoryError, LocalGit

# The inventory contains at most 256 changes plus a 48-file scan. The cursor is
# a consistency marker for another observation, not an authorization credential.
_TOKEN = re.compile(r"v1\.([1-9][0-9]{0,2})\.([0-9a-f]{64})", re.ASCII)


@dataclass(frozen=True)
class PageRequest:
    start: int
    check: str | None


def parse_page(token: str) -> PageRequest:
    if token == "first":
        return PageRequest(0, None)
    matched = _TOKEN.fullmatch(token) if len(token) <= 71 else None
    if matched is None:
        raise ValueError("Invalid source manifest page.")
    return PageRequest(int(matched[1]), matched[2])


def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _directory_identity(path: Path) -> tuple[str, int, int]:
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_ino <= 0 or info.st_dev < 0:
        raise InventoryError("Local directory identity unavailable.")
    return os.path.normcase(str(path)), info.st_dev, info.st_ino


def _identity(repository: LocalGit) -> tuple[object, ...]:
    admin = repository.metadata_root
    if admin is None:
        raise InventoryError("Local repository identity unavailable.")
    identity = _directory_identity(repository.root), _directory_identity(admin)
    if repository.root == admin:
        return identity  # A bare repository has no working-copy .git entry.
    # A linked working copy can redirect its .git file to a different admin directory.
    marker = (repository.root / ".git").lstat()
    marker_version = (marker.st_size, marker.st_mtime_ns) if not stat.S_ISDIR(marker.st_mode) else ()
    return (*identity, marker.st_dev, marker.st_ino, marker_version)


def _check(snapshot_id: str, offset: int) -> str:
    return hashlib.sha256(f"v1:{offset}:{snapshot_id}".encode("ascii")).hexdigest()


def _render_page(snapshot: ManifestSnapshot, request: PageRequest, snapshot_id: str) -> str:
    start, total = request.start, len(snapshot.rows)
    if request.check is not None and (start >= total or request.check != _check(snapshot_id, start)):
        raise InventoryError("Page no longer matches the observation.")

    def encode(end: int) -> str:
        next_token = f"v1.{end}.{_check(snapshot_id, end)}" if end < total else None
        page = {"start": start, "shown": end - start, "eligible": total, "next": next_token,
                "rows": snapshot.rows[start:end]}
        return _encode({**snapshot.summary, "kind": "context_source_manifest_page", "status": "available", "page": page})

    # The last page loses its cursor, so its total encoded size is not necessarily
    # monotone with its predecessor. Handle it separately before binary search.
    last = encode(total)
    if len(last) + 2 <= MANIFEST_MAX_BYTES:
        return last
    low, high = start, total - 1
    while low < high:
        middle = (low + high + 1) // 2
        if len(encode(middle)) + 2 <= MANIFEST_MAX_BYTES:
            low = middle
        else:
            high = middle - 1
    if low == start:
        raise InventoryError("A bounded page cannot advance.")
    return encode(low)


def manifest_page_report(path: str, base: str, result: str, request: PageRequest, *,
                         imports: bool, mode: ReadMode) -> tuple[str, int]:
    try:
        repository = LocalGit(path, identify_root=True)
        identity = _identity(repository)
        pins = ContextPins(base, repository.tree(base), result, repository.tree(result))
        changes = repository.changes(pins.base_tree, pins.result_tree)
        snapshot = observe_source_manifest(repository, pins, changes, imports=imports, mode=mode)
        if _identity(repository) != identity:
            raise InventoryError("Local repository changed during observation.")
        binding = ("context_source_manifest_page_v1", identity, imports, mode, snapshot.summary, snapshot.rows)
        snapshot_id = hashlib.sha256(_encode(binding).encode("ascii")).hexdigest()
        return _render_page(snapshot, request, snapshot_id), 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return _encode({"schema_version": 1, "kind": "context_source_manifest_page", "status": "unavailable",
                        "authorization": "not_evaluated", "acceptance": "not_evaluated"}), 4
