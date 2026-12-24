"""One explicitly chosen, new definitions-only JSON file in a registered root."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol, TypeVar
from uuid import uuid4

from .plan_authoring import PlanDraft, serialize_plan
from .project_plan_view import (
    FileStamp,
    PlanObservation,
    PlanViewError,
    load_plan,
    project_root_access,
    read_bound_plan,
    read_observed_plan,
    require_project_available,
    selected_project_path,
)
from .workspace_store import DirectoryRef, Project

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


def _write_bytes(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError("Incomplete plan write")
        remaining = remaining[written:]
    os.fsync(fd)


@contextmanager
def _temporary(project: DirectoryRef, parent: int | None, data: bytes) -> Iterator[tuple[str, tuple[int, int]]]:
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
            # A successful Windows no-clobber rename consumed this temporary name.
            if parent is not None:
                raise


def _publish(temp: str, target: str, parent: int | None) -> None:
    try:
        if parent is None:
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


def publish_plan_bytes(project: DirectoryRef, path: str, data: bytes, *,
                       current: Callable[[], None], reopen: Callable[[], _T]) -> _T:
    """Publish exactly one new plan; callers provide their own fresh source verification."""
    name = _name(project, path)
    digest = hashlib.sha256(data).hexdigest()
    publication_possible = False
    try:
        with project_root_access(project) as parent:
            target = _at(project, name, parent)
            current()
            _ensure_absent(target, parent)
            with _temporary(project, parent, data) as (temp, identity):
                current()
                staged = read_bound_plan(project, str(Path(project.path) / Path(temp).name))
                if staged.digest != digest or (staged.stamp.device, staged.stamp.inode) != identity:
                    raise PlanViewError("Временная запись не подтверждена.")
                publication_possible = True
                try:
                    _publish(temp, target, parent)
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
