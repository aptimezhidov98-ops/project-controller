"""Identify a local working copy and validate guarded reservation records."""

import os
import re
import stat
from pathlib import Path
from typing import TypedDict

from .git_change_inventory import LocalGit
from .local_file import validate_local_path
from .task_plan import is_input_revision, is_task_id


class Worktree(TypedDict):
    root_path: str
    root_id: str
    metadata_path: str
    metadata_id: str


class GuardedReservation(TypedDict):
    input_revision: str
    attempt_id: str
    worktree: Worktree


_WORKTREE_KEYS = {"root_path", "root_id", "metadata_path", "metadata_id"}
_IDENTITY = re.compile(r"[0-9]{1,24}:[1-9][0-9]{0,38}")


def _identity(path: Path) -> str:
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_ino <= 0 or info.st_dev < 0:
        raise ValueError("Physical directory identity is unavailable.")
    return f"{info.st_dev}:{info.st_ino}"


def capture_worktree(raw: str) -> Worktree:
    if not raw:
        raise ValueError("An explicit Git working copy is required.")
    validate_local_path(raw)
    try:
        root = Path(raw).resolve(strict=True)
    except RuntimeError as error:
        raise ValueError("Invalid working copy path.") from error
    before = _identity(root)
    repository = LocalGit(str(root))
    metadata = repository.worktree_metadata()
    if not os.path.samefile(raw, root) or _identity(root) != before:
        raise ValueError("Working copy changed during inspection.")
    snapshot = Worktree(root_path=os.path.normcase(str(root)), root_id=before,
                        metadata_path=os.path.normcase(str(metadata)), metadata_id=_identity(metadata))
    if not _valid_worktree(snapshot):
        raise ValueError("Invalid working copy identity.")
    return snapshot


def ensure_current(raw: str, expected: Worktree) -> None:
    if capture_worktree(raw) != expected:
        raise ValueError("Working copy changed during reservation.")


def _valid_path(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 4096 and value.isprintable() and Path(value).is_absolute()


def _valid_identity(value: object) -> bool:
    return isinstance(value, str) and _IDENTITY.fullmatch(value) is not None


def _valid_worktree(value: object) -> bool:
    return (isinstance(value, dict) and value.keys() == _WORKTREE_KEYS
            and all(_valid_path(value[name]) for name in ("root_path", "metadata_path"))
            and all(_valid_identity(value[name]) for name in ("root_id", "metadata_id")))


def _valid_reservation(value: object) -> bool:
    return (isinstance(value, dict) and value.keys() == {"input_revision", "attempt_id", "worktree"}
            and is_input_revision(value["input_revision"]) and is_task_id(value["attempt_id"])
            and _valid_worktree(value["worktree"]))


def overlaps(left: Worktree, right: Worktree) -> bool:
    """A shared identity or a replaced slot at the same path needs exclusion."""
    return (left["root_id"] == right["root_id"] or left["root_path"] == right["root_path"]
            or left["metadata_id"] == right["metadata_id"] or left["metadata_path"] == right["metadata_path"])


def _guarded_slots_are_unique(claims: dict[str, GuardedReservation]) -> bool:
    roots, paths, metadata, metadata_paths = set(), set(), set(), set()
    for claim in claims.values():
        scope = claim["worktree"]
        root, path = scope["root_id"], scope["root_path"]
        admin, admin_path = scope["metadata_id"], scope["metadata_path"]
        if root in roots or path in paths or admin in metadata or admin_path in metadata_paths:
            return False
        roots.add(root)
        paths.add(path)
        metadata.add(admin)
        metadata_paths.add(admin_path)
    return True


def _valid_retirements(closed: object) -> bool:
    return isinstance(closed, dict) and all(
        is_task_id(task) and isinstance(attempts, dict) and bool(attempts)
        and all(_valid_reservation(value) and value["attempt_id"] == attempt
                for attempt, value in attempts.items())
        for task, attempts in closed.items()
    )


def decode_guarded(data: object) -> tuple[dict, dict]:
    if (not isinstance(data, dict) or data.keys() != {"schema_version", "claims", "closed"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 3):
        raise ValueError("Guarded reservations require a separate, new state directory.")
    claims, closed = data["claims"], data["closed"]
    if (not isinstance(claims, dict) or not _valid_retirements(closed)
            or not all(is_task_id(task) and _valid_reservation(record)
                       and record["attempt_id"] not in closed.get(task, {}) for task, record in claims.items())
            or not _guarded_slots_are_unique(claims)):
        raise ValueError("Invalid guarded reservations.")
    return claims, closed
