"""One explicitly chosen, new definitions-only JSON file in a registered root."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar
from uuid import uuid4

from .local_file import is_windows_reserved, validate_local_path
from .plan_authoring import PlanDraft, serialize_plan
from .project_plan_view import (
    FileStamp,
    PlanObservation,
    PlanViewError,
    load_plan,
    project_root_access,
    read_bound_file,
    read_bound_plan,
    read_observed_plan,
    require_project_available,
    selected_project_path,
)
from .source_paths import permitted_manifest_path
from .task_plan import MAX_BYTES
from .workspace_store import (
    DirectoryBinding,
    DirectoryRef,
    Project,
    WorkspaceError,
    _publish_no_replace,
    bind_local_directory,
)

_EXISTS = "Файл с таким именем уже существует. Выберите новое имя; перезапись запрещена."
_UNCERTAIN = ("Сохранение не подтверждено: файл мог быть создан. Не повторяйте запись наугад. "
              "Проверьте выбранное имя и откройте план заново; существующие файлы не удалены.")


def _name(project: DirectoryRef, path: str) -> str:
    relative = selected_project_path(project, path)
    if len(relative.parts) != 1 or relative.suffix.lower() != ".json":
        raise PlanViewError("Выберите новое имя .json непосредственно в папке проекта, без вложенных папок.")
    return relative.name


def _at(project: DirectoryRef, name: str, parent: int | None) -> str:
    return name if parent is not None else str(Path(project.path) / name)


def _ensure_absent(target: str, parent: int | None) -> None:
    try:
        os.lstat(target, dir_fd=parent)
    except FileNotFoundError:
        return
    raise PlanViewError(_EXISTS)


def require_new_plan_path(directory: DirectoryRef, path: str) -> None:
    name = _name(directory, path)
    with project_root_access(directory) as parent:
        _ensure_absent(_at(directory, name, parent), parent)


@dataclass(frozen=True)
class PlanCopyPaths:
    directory: DirectoryBinding
    source: str
    output: str


def _plan_path(value: str) -> Path:
    validate_local_path(value)
    path = Path(value)
    if ".." in path.parts or (path.drive and not path.is_absolute()):
        raise ValueError("Invalid selected plan name.")
    absolute = path.absolute()
    if (len(str(absolute).encode("utf-8")) > 4096 or absolute.suffix.lower() != ".json"
            or any(part.startswith(".") or not permitted_manifest_path(part) or is_windows_reserved(part)
                   for part in absolute.parts[1:])):
        raise ValueError("Invalid selected plan name.")
    return absolute


def bind_plan_copy(source_path: str, output_path: str, *, absent: bool) -> PlanCopyPaths:
    """Bind the same new sibling name contract for explicit plan transitions."""
    source, output = _plan_path(source_path), _plan_path(output_path)
    if source.parent != output.parent or source.name.casefold() == output.name.casefold():
        raise ValueError("Choose a distinct new plan in the source directory.")
    directory = bind_local_directory(str(source.parent))
    if absent:
        require_new_plan_path(directory, str(output))
    return PlanCopyPaths(directory, str(source), str(output))


def _write_bytes(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError("Incomplete plan write")
        remaining = remaining[written:]
    os.fsync(fd)


@contextmanager
def _temporary(project: DirectoryRef, parent: int | None, data: bytes, *,
               consume: bool = False) -> Iterator[tuple[str, tuple[int, int]]]:
    name = _at(project, f".pc-plan-{uuid4().hex}.tmp", parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(name, flags, 0o600, dir_fd=parent)
    identity: tuple[int, int] | None = None
    try:
        try:
            info = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            _write_bytes(fd, data)
        finally:
            # Close before publication and cleanup, including on Windows.
            os.close(fd)
        assert identity is not None
        yield name, identity
    finally:
        try:
            info = os.lstat(name, dir_fd=parent)
            if (identity is None or (info.st_dev, info.st_ino) != identity or not stat.S_ISREG(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise PlanViewError("Временная запись заменена; чужой файл не удалён.")
            os.unlink(name, dir_fd=parent)
        except FileNotFoundError:
            # A successful rename consumes the temporary name, unlike a POSIX hard link.
            if parent is not None and not consume:
                raise


class AtomicPublicationUnavailable(PlanViewError):
    """The consuming no-replace operation is unavailable; never fall back to links."""


def _publish(temp: str, target: str, parent: int | None, *, consume: bool = False) -> None:
    try:
        if consume:
            try:
                _publish_no_replace(Path(temp), Path(target), parent)
            except WorkspaceError as error:
                raise AtomicPublicationUnavailable("Безопасная атомарная публикация недоступна.") from error
            except OSError as error:
                if error.errno in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
                    raise AtomicPublicationUnavailable("Безопасная атомарная публикация недоступна.") from error
                raise
        elif parent is None:
            # On Windows rename to an existing destination fails; never use replace.
            os.rename(temp, target)
        else:
            os.link(temp, target, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
    except FileExistsError as error:
        raise PlanViewError(_EXISTS) from error


def _source_current(project: Project, source: PlanObservation | None) -> None:
    if source is not None:
        read_observed_plan(project, source)
    require_project_available(project)


class PublicationUnconfirmed(PlanViewError):
    """The target may exist; do not delete, overwrite or silently retry."""


class _PublishedObservation(Protocol):
    @property
    def digest(self) -> str: ...
    @property
    def stamp(self) -> FileStamp: ...


_T = TypeVar("_T", bound=_PublishedObservation)


def _before_publish(check: Callable[[], None] | None) -> None:
    if check is not None:
        check()


def publish_plan_bytes(project: DirectoryRef, path: str, data: bytes, *,
                       current: Callable[[], None], reopen: Callable[[], _T], max_bytes: int = MAX_BYTES,
                       before_publish: Callable[[], None] | None = None, consume: bool = False) -> _T:
    """Publish one new file; opt-in consuming move avoids a crash-stranded hardlink."""
    name = _name(project, path)
    digest = hashlib.sha256(data).hexdigest()
    publication_possible = False
    try:
        with project_root_access(project) as parent:
            target = _at(project, name, parent)
            current()
            _ensure_absent(target, parent)
            with _temporary(project, parent, data, consume=consume) as (temp, identity):
                current()
                staged_path = str(Path(project.path) / Path(temp).name)
                staged = (read_bound_plan(project, staged_path) if max_bytes == MAX_BYTES
                          else read_bound_file(project, staged_path, max_bytes))
                if staged.digest != digest or (staged.stamp.device, staged.stamp.inode) != identity:
                    raise PlanViewError("Временная запись не подтверждена.")
                _before_publish(before_publish)
                publication_possible = True
                try:
                    _publish(temp, target, parent, **({"consume": True} if consume else {}))
                except PlanViewError:
                    publication_possible = False
                    raise
            require_project_available(project)
            observation = reopen()
            if observation.digest != digest or (observation.stamp.device, observation.stamp.inode) != identity:
                raise PlanViewError(_UNCERTAIN)
            return observation
    except KeyboardInterrupt as error:
        if publication_possible:
            raise PublicationUnconfirmed(_UNCERTAIN) from error
        raise
    except Exception as error:  # noqa: BLE001 - any post-publication failure leaves the outcome unconfirmed.
        if publication_possible:
            raise PublicationUnconfirmed(_UNCERTAIN) from error
        if isinstance(error, PlanViewError):
            raise
        if isinstance(error, (OSError, ValueError, NotImplementedError)):
            raise PlanViewError("Не удалось записать новый план. Проверьте доступ к папке; исходный файл не перезаписывался.") from error
        raise


def save_plan(project: Project, draft: PlanDraft, path: str, *,
              source: PlanObservation | None = None) -> PlanObservation:
    """Preserve definitions-only authoring and its existing source and reopen checks."""
    data = serialize_plan(draft)
    name = _name(project, path)
    return publish_plan_bytes(project, path, data, current=lambda: _source_current(project, source),
                              reopen=lambda: load_plan(project, str(Path(project.path) / name)))
