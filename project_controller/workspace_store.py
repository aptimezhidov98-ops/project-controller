"""Private, append-only project conversations. No repository reads or dispatch."""

from __future__ import annotations

import ctypes
import os
import re
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Generic, TypeVar
from uuid import UUID, uuid4

from .local_file import validate_local_path
from .windows_probe_pin import lock_directory_path

_BODY_LIMIT = 16 * 1024
_PAGE_LIMIT = 50
_APPLICATION_ID = 0x50435731
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,39})")
_SCHEMA = {
    "projects": """CREATE TABLE projects (
        seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, path TEXT NOT NULL,
        path_key TEXT NOT NULL, device TEXT NOT NULL, inode TEXT NOT NULL, created_at TEXT NOT NULL,
        UNIQUE(path_key, device, inode))""",
    "conversations": """CREATE TABLE conversations (
        seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, project_id TEXT NOT NULL,
        title TEXT NOT NULL, created_at TEXT NOT NULL,
        UNIQUE(project_id, id), FOREIGN KEY(project_id) REFERENCES projects(id))""",
    "messages": """CREATE TABLE messages (
        seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, project_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL, body TEXT NOT NULL, saved_at TEXT NOT NULL,
        CHECK(length(CAST(body AS BLOB)) BETWEEN 1 AND 16384),
        FOREIGN KEY(project_id, conversation_id) REFERENCES conversations(project_id, id))""",
    "conversations_project": "CREATE INDEX conversations_project ON conversations(project_id, seq)",
    "messages_conversation": "CREATE INDEX messages_conversation ON messages(project_id, conversation_id, seq)",
}
_T = TypeVar("_T")


class WorkspaceError(ValueError):
    """The operation was not confirmed. No automatic retry or database reset."""


@dataclass(frozen=True)
class Project:
    seq: int
    id: str
    path: str
    device: str
    inode: str
    created_at: str

    def __post_init__(self) -> None:
        _sequence(self.seq)
        _id(self.id)
        _stored_path(self.path)
        _stored_identity(self.device, positive=False)
        _stored_identity(self.inode, positive=True)
        _timestamp(self.created_at)


@dataclass(frozen=True)
class DirectoryBinding:
    """An observed local directory identity, not a registered project."""

    path: str
    device: str
    inode: str


DirectoryRef = Project | DirectoryBinding


@dataclass(frozen=True)
class Conversation:
    seq: int
    id: str
    project_id: str
    title: str
    created_at: str

    def __post_init__(self) -> None:
        _sequence(self.seq)
        _id(self.id)
        _id(self.project_id)
        if (type(self.title) is not str or not 1 <= len(self.title) <= 60
                or not self.title.isprintable() or self.title != self.title.strip()):
            raise _bad_record()
        _timestamp(self.created_at)


@dataclass(frozen=True)
class Draft:
    seq: int
    id: str
    project_id: str
    conversation_id: str
    body: str
    saved_at: str

    def __post_init__(self) -> None:
        _sequence(self.seq)
        _id(self.id)
        _id(self.project_id)
        _id(self.conversation_id)
        _timestamp(self.saved_at)
        try:
            validate_draft(self.body)
        except WorkspaceError as error:
            raise _bad_record() from error


@dataclass(frozen=True)
class ProjectMessage:
    """One stored draft and its exact parent conversation (not execution)."""

    draft: Draft
    conversation: Conversation

    def __post_init__(self) -> None:
        if (self.draft.project_id, self.draft.conversation_id) != (
                self.conversation.project_id, self.conversation.id):
            raise _bad_record()


@dataclass(frozen=True)
class Page(Generic[_T]):
    items: tuple[_T, ...]
    next_before: int | None


def workspace_directory() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise WorkspaceError("Локальная папка данных Windows недоступна.")
        return _absolute(base) / "Project Controller" / "workspace-v1"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return _absolute(base) / "project-controller" / "workspace-v1"


def _lexical_path(value: str) -> Path:
    if type(value) is not str or len(value) > 4096 or "\x00" in value or len(value.encode("utf-8")) > 4096:
        raise WorkspaceError("Недопустимый локальный путь.")
    validate_local_path(value)
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise WorkspaceError("Выберите абсолютный локальный путь.")
    return Path(os.path.normpath(value))


def _absolute(value: str) -> Path:
    try:
        path = _lexical_path(value)
        if os.name == "nt":
            drive_type = getattr(ctypes, "WinDLL")("kernel32").GetDriveTypeW
            drive_type.argtypes = (ctypes.c_wchar_p,)
            drive_type.restype = ctypes.c_uint
            if drive_type(path.anchor) not in (2, 3, 5, 6):
                raise WorkspaceError("Сетевые и неизвестные диски не поддерживаются.")
        return path
    except (OSError, ValueError) as error:
        raise WorkspaceError("Недопустимый локальный путь.") from error


def _bad_record() -> WorkspaceError:
    return WorkspaceError("Некорректная запись локального хранилища. Данные не сброшены.")


def _stored_path(value: str) -> None:
    # Historical records must remain readable even when the directory or disk is absent.
    # This checks lexical canonical form only, not filesystem or drive availability.
    try:
        if str(_lexical_path(value)) == value:
            return
    except (OSError, ValueError):
        pass
    raise _bad_record()


def _stored_identity(value: str, *, positive: bool) -> None:
    if type(value) is not str or not _DECIMAL.fullmatch(value) or (positive and value == "0"):
        raise _bad_record()


def _sequence(value: int) -> None:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise _bad_record()


def _timestamp(value: str) -> None:
    if type(value) is str and len(value) == 25:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo == timezone.utc and parsed.isoformat(timespec="seconds") == value:
                return
        except ValueError:
            pass
    raise _bad_record()


def _is_redirected(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory_info(path: Path, *, create: bool = False) -> os.stat_result:
    # Metadata only; never resolve through links or enumerate selected contents.
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if not create:
                raise
            try:
                part.mkdir(mode=0o700)
            except FileExistsError:
                pass  # A cooperating creator may have won the race.
            info = part.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_redirected(info):
            raise WorkspaceError("Папка недоступна или перенаправлена.")
    return info


def _private(info: os.stat_result) -> None:
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise WorkspaceError("Хранилище не является приватным для текущего пользователя.")


def _identity(path: Path) -> tuple[str, str]:
    info = _directory_info(path)
    if not info.st_ino:
        raise WorkspaceError("Не удалось установить идентификатор папки.")
    return str(info.st_dev), str(info.st_ino)


def bind_local_directory(value: str) -> DirectoryBinding:
    path = _absolute(value)
    device, inode = _identity(path)
    return DirectoryBinding(str(path), device, inode)


def _regular_identity(info: os.stat_result) -> tuple[int, int]:
    if not stat.S_ISREG(info.st_mode) or _is_redirected(info) or info.st_nlink != 1 or not info.st_ino:
        raise WorkspaceError("Небезопасный файл локального хранилища.")
    _private(info)
    return info.st_dev, info.st_ino


def _file_identity(path: Path) -> tuple[int, int]:
    return _regular_identity(path.lstat())


def _optional_file_identity(path: Path) -> tuple[int, int] | None:
    try:
        return _file_identity(path)
    except FileNotFoundError:
        return None


def _directory_stamp(info: os.stat_result) -> tuple[int, int]:
    _private(info)
    if not stat.S_ISDIR(info.st_mode) or _is_redirected(info) or not info.st_ino:
        raise WorkspaceError("Не удалось подтвердить папку хранилища.")
    return info.st_dev, info.st_ino


def _confirm_directory(path: Path, expected: tuple[int, int]) -> None:
    if _directory_stamp(_directory_info(path)) != expected:
        raise WorkspaceError("Папка хранилища заменена.")


@contextmanager
def _bound_workspace_parent(directory: Path, stamp: tuple[int, int]) -> Iterator[int | None]:
    """Pin the confirmed local directory for a bounded file operation."""
    if os.name == "nt":
        with lock_directory_path(directory):
            _confirm_directory(directory, stamp)
            yield None
        return
    if sys.platform != "linux" or not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
        raise WorkspaceError("Безопасное создание нового хранилища на этой платформе недоступно.")
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if _directory_stamp(os.fstat(parent)) != stamp:
            raise WorkspaceError("Папка хранилища заменена.")
        _confirm_directory(directory, stamp)
        yield parent
    finally:
        os.close(parent)


def _entry_identity(path: Path, parent: int | None) -> tuple[int, int]:
    return (_file_identity(path) if parent is None
            else _regular_identity(os.stat(path.name, dir_fd=parent, follow_symlinks=False)))


def _publish_no_replace(temp: Path, final: Path, parent: int | None) -> None:
    """Consume the private sibling name atomically, never replace an existing final."""
    if os.name == "nt" and parent is None:
        os.rename(temp, final)
        return
    if sys.platform != "linux" or parent is None:
        raise WorkspaceError("Безопасная публикация хранилища недоступна.")
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as error:
        raise WorkspaceError("Системная операция публикации без замены недоступна.") from error
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(temp.name), parent, os.fsencode(final.name), 1) != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number))


def _check_sidecars(path: Path) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        try:
            info = sidecar.lstat()
            if (suffix == "-journal" and info.st_nlink == 0 and info.st_ino
                    and stat.S_ISREG(info.st_mode) and not _is_redirected(info)):
                # A cooperating DELETE-mode transaction can unlink its journal
                # while metadata is being read. Confirm once, not retry SQL.
                _private(info)
                info = sidecar.lstat()
        except FileNotFoundError:
            continue
        _regular_identity(info)
        if suffix != "-journal":
            raise WorkspaceError("Неожиданный режим локального хранилища.")


def _require_no_sidecars(path: Path, parent: int | None) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        name = path.with_name(path.name + suffix)
        try:
            if parent is None:
                name.lstat()
            else:
                os.stat(name.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise WorkspaceError("Найдена отдельная запись SQLite. Данные не сброшены.")


@dataclass(frozen=True)
class _DatabaseLocation:
    path: Path
    identity: tuple[int, int]
    directory_stamp: tuple[int, int] | None = None


def _confirm_readonly_header(location: _DatabaseLocation) -> None:
    """Reject non-rollback journal formats before SQLite can create sidecars.

    SQLite mode=ro can still create WAL shared-memory and log files. Only a
    bounded prefix is needed here; ordinary schema/integrity checks follow.
    """
    stamp = location.directory_stamp
    if stamp is None:
        raise WorkspaceError("Не подтверждена папка локального хранилища.")
    path = location.path
    with _bound_workspace_parent(path.parent, stamp) as parent:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path if parent is None else path.name, flags, dir_fd=parent)
        try:
            before = os.fstat(fd)
            if _regular_identity(before) != location.identity or _entry_identity(path, parent) != location.identity:
                raise WorkspaceError("Файл хранилища заменён.")
            header = os.read(fd, 100)
            after = os.fstat(fd)
            if (_regular_identity(after) != location.identity or
                    (before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
                    (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise WorkspaceError("Файл хранилища изменился при проверке.")
            _confirm_directory(path.parent, stamp)
            if _entry_identity(path, parent) != location.identity or _file_identity(path) != location.identity:
                raise WorkspaceError("Файл хранилища заменён.")
        finally:
            os.close(fd)
    if len(header) != 100 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise WorkspaceError("Не подтверждён формат SQLite с обычным журналом; данные не изменены.")


def _verify_new_file(location: _DatabaseLocation, parent: int | None) -> None:
    assert location.directory_stamp is not None
    _confirm_directory(location.path.parent, location.directory_stamp)
    if (_file_identity(location.path) != location.identity or _entry_identity(location.path, parent) != location.identity):
        raise WorkspaceError("Временная запись хранилища заменена.")
    _require_no_sidecars(location.path, parent)


def _cleanup_sibling(location: _DatabaseLocation, parent: int | None) -> None:
    # Only this invocation's unchanged private file, and never its sidecars.
    # An absent name is normal after successful publication. An unknown
    # remainder is deliberately preserved, not repaired or swept later.
    try:
        _verify_new_file(location, parent)
        if parent is None:
            location.path.unlink()
        else:
            os.unlink(location.path.name, dir_fd=parent)
    except (OSError, WorkspaceError):
        return


@contextmanager
def _initializing_sibling(directory: Path, stamp: tuple[int, int], parent: int | None) -> Iterator[_DatabaseLocation]:
    _confirm_directory(directory, stamp)
    path = directory / (".workspace-" + uuid4().hex + ".sqlite3.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path if parent is None else path.name, flags, 0o600, dir_fd=parent)
    try:
        identity = _regular_identity(os.fstat(fd))
    finally:
        os.close(fd)
    location = _DatabaseLocation(path, identity, stamp)
    try:
        _verify_new_file(location, parent)
        yield location
    finally:
        _cleanup_sibling(location, parent)


def _id(value: str) -> None:
    try:
        if type(value) is str and len(value) == 36 and str(UUID(value)) == value:
            return
    except (ValueError, AttributeError, TypeError):
        pass
    raise WorkspaceError("Недопустимый идентификатор записи.")


def validate_draft(body: str) -> None:
    try:
        if type(body) is str and len(body) <= _BODY_LIMIT and body.strip() and len(body.encode("utf-8")) <= _BODY_LIMIT:
            return
    except UnicodeError:
        pass
    raise WorkspaceError("Введите поручение не более 16 КиБ текста UTF-8.")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _title(body: str) -> str:
    first = body.strip().splitlines()[0][:60]
    return "".join(char if char.isprintable() else " " for char in first).strip() or "Беседа"


def _bounds(before: int | None, limit: int) -> None:
    if (type(limit) is not int or not 1 <= limit <= _PAGE_LIMIT
            or (before is not None and (type(before) is not int or not 1 <= before <= 2**63 - 1))):
        raise WorkspaceError("Недопустимая страница записей.")


def _upper(before: int | None) -> int:
    return before - 1 if before is not None else 2**63 - 1


def _page(rows: list[tuple], limit: int, convert: Callable[..., _T]) -> Page[_T]:
    # Validate the lookahead row too; it is evidence that a next page exists.
    records = tuple(convert(*row) for row in rows)
    return Page(records[:limit], rows[limit - 1][0] if len(records) > limit else None)


def _project_row(seq: int, project_id: str, path: str, device: str, inode: str,
                 created_at: str, path_key: str) -> Project:
    project = Project(seq, project_id, path, device, inode, created_at)
    if type(path_key) is not str or path_key != os.path.normcase(project.path):
        raise _bad_record()
    return project


def _project_message_row(*values) -> ProjectMessage:
    # LEFT JOIN deliberately retains a missing or foreign parent as an error,
    # including the lookahead record that establishes the next page.
    return ProjectMessage(Draft(*values[:6]), Conversation(*values[6:]))


class WorkspaceStore:
    """One local SQLite database. Each operation owns its bounded transaction."""

    def __init__(self, directory: Path, *, create: bool = True, _expected: _DatabaseLocation | None = None) -> None:
        # Preview-only callers open an existing registry without creation or writes.
        self._create = create
        self.directory = _absolute(str(directory))
        self.path = self.directory / "workspace.sqlite3"
        if create and _expected is not None:
            raise WorkspaceError("Переданная привязка требует открытия только для чтения.")
        try:
            directory_info = _directory_info(self.directory, create=create)
            _private(directory_info)
            # Keep the original directory identity for future read-only views;
            # existing writer transactions retain their established contract.
            self._opening_stamp = directory_info.st_dev, directory_info.st_ino
            self._readonly_stamp = None if create else _directory_stamp(directory_info)
            existing = _optional_file_identity(self.path)
            if _expected is not None and (create or _expected.path != self.path or
                    _expected.identity != existing or _expected.directory_stamp != self._readonly_stamp):
                raise WorkspaceError("Файл или папка хранилища заменены.")
            if existing is None:
                if not create:
                    raise WorkspaceError("Локальное хранилище не найдено.")
                self._file = self._initialize_new(_directory_stamp(directory_info))
            else:
                self._file = existing
                self._validate_database(_DatabaseLocation(self.path, existing, self._readonly_stamp))
        except (OSError, sqlite3.Error) as error:
            raise WorkspaceError("Не удалось открыть локальное хранилище.") from error

    def _validate_database(self, location: _DatabaseLocation) -> None:
        with self._transaction(location=location) as db:
            if db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
                raise WorkspaceError("Повреждено локальное хранилище.")
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise WorkspaceError("Нарушена привязка записей.")

    def _initialize_sibling(self, location: _DatabaseLocation, parent: int | None) -> None:
        with self._transaction(write=True, initializing=True, location=location) as db:
            for statement in _SCHEMA.values():
                db.execute(statement)
            db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
            db.execute("PRAGMA user_version = 1")
        # No final name yet. Check the closed database through the same schema
        # and integrity checks used for a normal reopen, then close again.
        _verify_new_file(location, parent)
        self._validate_database(location)
        _verify_new_file(location, parent)

    def _publish_sibling(self, location: _DatabaseLocation, parent: int | None) -> tuple[int, int]:
        _verify_new_file(location, parent)
        winner = _optional_file_identity(self.path)
        if winner is not None:
            return winner
        _require_no_sidecars(self.path, parent)
        try:
            _publish_no_replace(location.path, self.path, parent)
        except FileExistsError:
            # A cooperating first opener may have published its checked file.
            # Do not retry publication; validate the actual winner instead.
            return _file_identity(self.path)
        published = _DatabaseLocation(self.path, location.identity, location.directory_stamp)
        _verify_new_file(published, parent)
        return published.identity

    def _initialize_new(self, stamp: tuple[int, int]) -> tuple[int, int]:
        with _bound_workspace_parent(self.directory, stamp) as parent:
            existing = _optional_file_identity(self.path)
            if existing is None:
                _require_no_sidecars(self.path, parent)
                with _initializing_sibling(self.directory, stamp, parent) as location:
                    self._initialize_sibling(location, parent)
                    existing = self._publish_sibling(location, parent)
            final = _DatabaseLocation(self.path, existing, stamp)
            self._validate_database(final)
            self._verify_storage(final)
            return existing

    def _verify_storage(self, location: _DatabaseLocation) -> None:
        if location.directory_stamp is None:
            _private(_directory_info(self.directory))
        else:
            _confirm_directory(self.directory, location.directory_stamp)
        if _file_identity(location.path) != location.identity:
            raise WorkspaceError("Файл хранилища заменён.")
        _check_sidecars(location.path)

    @staticmethod
    def _schema(db: sqlite3.Connection) -> None:
        version = db.execute("PRAGMA user_version").fetchone()
        application = db.execute("PRAGMA application_id").fetchone()
        definitions = db.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT ?",
            (len(_SCHEMA) + 1,),
        ).fetchall()
        expected = {("table" if sql.startswith("CREATE TABLE") else "index", name, sql)
                    for name, sql in _SCHEMA.items()}
        if (version != (1,) or application != (_APPLICATION_ID,)
                or len(definitions) != len(expected) or set(definitions) != expected):
            raise WorkspaceError("Неизвестный формат локального хранилища. Данные не сброшены.")

    @contextmanager
    def _transaction(self, *, write: bool = False, initializing: bool = False,
                     location: _DatabaseLocation | None = None) -> Iterator[sqlite3.Connection]:
        if write and not self._create:
            raise WorkspaceError("Локальное хранилище открыто только для чтения.")
        db: sqlite3.Connection | None = None
        location = location if location is not None else _DatabaseLocation(self.path, self._file, self._readonly_stamp)
        try:
            self._verify_storage(location)
            if not self._create:
                _confirm_readonly_header(location)
                self._verify_storage(location)
            mode = "rw" if self._create else "ro"
            db = sqlite3.connect(location.path.as_uri() + "?mode=" + mode, uri=True, timeout=0.25, isolation_level=None)
            self._verify_storage(location)
            if not self._create:
                _confirm_readonly_header(location)
            deadline = monotonic() + 2
            db.set_progress_handler(lambda: int(monotonic() > deadline), 1000)
            db.execute("PRAGMA trusted_schema = OFF")
            db.execute("PRAGMA foreign_keys = ON")
            if db.execute("PRAGMA foreign_keys").fetchone() != (1,):
                raise WorkspaceError("SQLite не поддерживает проверку привязок.")
            db.execute("PRAGMA synchronous = FULL")
            if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise WorkspaceError("Неожиданный режим локального хранилища.")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if not initializing:
                self._schema(db)
            yield db
            db.commit()
        except (OSError, sqlite3.Error) as error:
            raise WorkspaceError("Операция с локальным хранилищем не подтверждена.") from error
        finally:
            if db is not None:
                db.close()  # Uncommitted transactions roll back; never retry implicitly.

    def add_project(self, value: str) -> Project:
        path = _absolute(value)
        if path.is_relative_to(self.directory) or self.directory.is_relative_to(path):
            raise WorkspaceError("Папка проекта не должна включать хранилище приложения.")
        try:
            device, inode = _identity(path)
        except OSError as error:
            raise WorkspaceError("Папка проекта недоступна.") from error
        key = os.path.normcase(str(path))
        with self._transaction(write=True) as db:
            matched: Project | None = None
            # Validate older identities for this path too. A corrupted identity
            # must not be bypassed by registering a misleading replacement.
            for row in db.execute(
                "SELECT seq,id,path,device,inode,created_at,path_key FROM projects WHERE path_key=? OR path=?",
                (key, str(path)),
            ):
                candidate = _project_row(*row)
                if (candidate.device, candidate.inode) == (device, inode):
                    if matched is not None:
                        raise _bad_record()
                    matched = candidate
            if matched is not None:
                return matched
            project_id, created = str(uuid4()), _now()
            cursor = db.execute("INSERT INTO projects(id,path,path_key,device,inode,created_at) VALUES(?,?,?,?,?,?)",
                                (project_id, str(path), key, device, inode, created))
            return Project(int(cursor.lastrowid or 0), project_id, str(path), device, inode, created)

    @staticmethod
    def project_available(project: DirectoryRef) -> bool:
        try:
            return _identity(_absolute(project.path)) == (project.device, project.inode)
        except (OSError, WorkspaceError):
            return False

    def projects(self, *, before: int | None = None, limit: int = 30) -> Page[Project]:
        _bounds(before, limit)
        with self._transaction() as db:
            rows = db.execute(
                "SELECT seq,id,path,device,inode,created_at,path_key FROM projects "
                "WHERE seq<=? ORDER BY seq DESC LIMIT ?", (_upper(before), limit + 1),
            ).fetchall()
        return _page(rows, limit, _project_row)

    @staticmethod
    def _project(db: sqlite3.Connection, project_id: str) -> Project:
        _id(project_id)
        row = db.execute("SELECT seq,id,path,device,inode,created_at,path_key FROM projects WHERE id=?",
                         (project_id,)).fetchone()
        if not row:
            raise WorkspaceError("Проект не найден.")
        return _project_row(*row)

    def read_only_view(self) -> WorkspaceStore:
        """Open the exact existing registry read-only, never adopt a replacement."""
        try:
            if not self._create:
                self._verify_storage(_DatabaseLocation(self.path, self._file, self._readonly_stamp))
                return self
            location = _DatabaseLocation(self.path, self._file, self._opening_stamp)
            self._verify_storage(location)
            reader = WorkspaceStore(self.directory, create=False, _expected=location)
            self._verify_storage(location)
            return reader
        except OSError as error:
            raise WorkspaceError("Локальное хранилище недоступно.") from error

    def get_project(self, project_id: str) -> Project:
        """Look up one exact registered project, without creating or changing it."""
        with self._transaction() as db:
            return self._project(db, project_id)

    def conversations(self, project_id: str, *, before: int | None = None,
                      limit: int = 30) -> Page[Conversation]:
        _bounds(before, limit)
        with self._transaction() as db:
            self._project(db, project_id)
            rows = db.execute(
                "SELECT seq,id,project_id,title,created_at FROM conversations "
                "WHERE project_id=? AND seq<=? ORDER BY seq DESC LIMIT ?",
                (project_id, _upper(before), limit + 1),
            ).fetchall()
        return _page(rows, limit, Conversation)

    @staticmethod
    def _conversation(db: sqlite3.Connection, conversation_id: str) -> Conversation | None:
        _id(conversation_id)
        row = db.execute("SELECT seq,id,project_id,title,created_at FROM conversations WHERE id=?",
                         (conversation_id,)).fetchone()
        return Conversation(*row) if row else None

    def messages(self, project_id: str, conversation_id: str, *, before: int | None = None,
                 limit: int = 20) -> Page[Draft]:
        _bounds(before, limit)
        _id(project_id)
        with self._transaction() as db:
            self._project(db, project_id)
            conversation = self._conversation(db, conversation_id)
            if conversation is None or conversation.project_id != project_id:
                raise WorkspaceError("Беседа не относится к выбранному проекту.")
            rows = db.execute(
                "SELECT seq,id,project_id,conversation_id,body,saved_at FROM messages "
                "WHERE project_id=? AND conversation_id=? AND seq<=? ORDER BY seq DESC LIMIT ?",
                (project_id, conversation_id, _upper(before), limit + 1),
            ).fetchall()
        return _page(rows, limit, Draft)

    def project_messages(self, project_id: str, *, before: int | None = None, limit: int = 20,
                         expected_project: Project | None = None) -> Page[ProjectMessage]:
        """One bounded page across conversations, in saved sequence order."""
        _bounds(before, limit)
        with self.read_only_view()._transaction() as db:
            project = self._project(db, project_id)
            if expected_project is not None and project != expected_project:
                raise WorkspaceError("Выбранная запись проекта изменилась.")
            rows = db.execute(
                "SELECT m.seq,m.id,m.project_id,m.conversation_id,m.body,m.saved_at,"
                "c.seq,c.id,c.project_id,c.title,c.created_at FROM messages AS m "
                "LEFT JOIN conversations AS c ON c.id=m.conversation_id "
                "WHERE m.project_id=? AND m.seq<=? ORDER BY m.seq DESC LIMIT ?",
                (project_id, _upper(before), limit + 1),
            ).fetchall()
        return _page(rows, limit, _project_message_row)

    def save_draft(self, project_id: str, conversation_id: str, message_id: str, body: str,
                   *, new_conversation: bool) -> Draft:
        _id(project_id)
        _id(conversation_id)
        _id(message_id)
        validate_draft(body)
        with self._transaction(write=True) as db:
            row = db.execute(
                "SELECT seq,id,project_id,conversation_id,body,saved_at FROM messages WHERE id=?", (message_id,),
            ).fetchone()
            if row:
                draft = Draft(*row)
                if (draft.project_id, draft.conversation_id, draft.body) != (project_id, conversation_id, body):
                    raise WorkspaceError("Идентификатор поручения уже связан с другой записью.")
                self._project(db, project_id)
                conversation = self._conversation(db, conversation_id)
                if conversation is None or conversation.project_id != project_id:
                    raise _bad_record()
                return draft
            project = self._project(db, project_id)
            if not self.project_available(project):
                raise WorkspaceError("Папка проекта исчезла или была заменена.")
            current = self._conversation(db, conversation_id)
            saved_at = _now()
            if new_conversation and current is None:
                db.execute("INSERT INTO conversations(id,project_id,title,created_at) VALUES(?,?,?,?)",
                           (conversation_id, project_id, _title(body), saved_at))
            elif new_conversation or current is None or current.project_id != project_id:
                raise WorkspaceError("Беседа не относится к этой операции.")
            cursor = db.execute("INSERT INTO messages(id,project_id,conversation_id,body,saved_at) VALUES(?,?,?,?,?)",
                                (message_id, project_id, conversation_id, body, saved_at))
            return Draft(int(cursor.lastrowid or 0), message_id, project_id, conversation_id, body, saved_at)
