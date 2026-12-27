"""Bound the private lesson folder away from known local Git storage."""

from dataclasses import dataclass
from pathlib import Path

from .git_change_inventory import LocalGit
from .workspace_store import DirectoryBinding, bind_local_directory

# A missing or corrupt HEAD does not make a recognizable admin path safe.
_MARKERS = (".git", "HEAD", "commondir", "gitdir", "objects", "refs")


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def confirm_state_ancestry(state: DirectoryBinding) -> None:
    """Only inspect fixed markers on the state path's own ancestor chain."""
    path = Path(state.path)
    for ancestor in (path, *path.parents):
        if any(_exists(ancestor / marker) for marker in _MARKERS):
            raise ValueError("Private state intersects a possible Git boundary.")


def _known_binding(path: Path) -> DirectoryBinding | None:
    try:
        return bind_local_directory(str(path))
    except FileNotFoundError:
        # A stale listed worktree still reserves its known path, without claiming identity.
        return None


def _overlaps(state: DirectoryBinding, path: Path, bound: DirectoryBinding | None) -> bool:
    root = Path(state.path)
    return (root.is_relative_to(path) or path.is_relative_to(root)
            or (bound is not None and (state.device, state.inode) == (bound.device, bound.inode)))


@dataclass(frozen=True)
class _Locations:
    actual: DirectoryBinding
    common: DirectoryBinding
    worktrees: tuple[tuple[Path, DirectoryBinding | None], ...]


def _observe(repository: LocalGit, state: DirectoryBinding) -> _Locations:
    actual, common, paths = repository.repository_locations()
    actual_binding = bind_local_directory(str(actual))
    common_binding = actual_binding if common == actual else bind_local_directory(str(common))
    worktrees = tuple((path, _known_binding(path)) for path in paths)
    if any(_overlaps(state, path, bound) for path, bound in
           ((actual, actual_binding), (common, common_binding), *worktrees)):
        raise ValueError("Private state intersects local Git storage.")
    return _Locations(actual_binding, common_binding, worktrees)


@dataclass(frozen=True)
class LessonGitScope:
    repository: LocalGit
    state: DirectoryBinding
    locations: _Locations

    @classmethod
    def bind(cls, repository: LocalGit, state: DirectoryBinding) -> "LessonGitScope":
        return cls(repository, state, _observe(repository, state))

    def confirm(self) -> None:
        # LocalGit's root callback checks physical binding and ancestry only; it
        # does not invoke this method. Recheck the bounded Git metadata separately.
        if _observe(self.repository, self.state) != self.locations:
            raise ValueError("Local Git boundaries changed.")
