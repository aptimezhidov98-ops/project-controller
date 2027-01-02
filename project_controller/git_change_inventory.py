"""Read a bounded change inventory from two exact commits in a local Git repository."""

import hashlib
import os
import subprocess
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as ReaderTimeout
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic
from typing import IO, Literal, TypeVar

from .git_blob_batch import confirm_blob_batch, pinned_blob_size, read_blob_batch
from .git_blob_batch import exact_oid as exact_oid
from .local_file import validate_local_path
from .python_paths import has_python_suffix

MAX_CHANGES = 256
_OUTPUT_BYTES = 192 * 1024
_TIMEOUT_SECONDS = 8
COMPARISON_SECONDS = 25
_MAX_PATH_BYTES = 512
_MODES = {"000000", "100644", "100755", "120000", "160000"}
_ZERO = "0" * 40
_T = TypeVar("_T")
_Status = Literal["added", "modified", "deleted", "type_changed"]
_STATUS: dict[str, _Status] = {
    "A": "added", "M": "modified", "D": "deleted", "T": "type_changed",
}


def git_blob_digest(data: bytes) -> bytes:
    """Object identity for the supported 40-character Git format, not a signature."""
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data, usedforsecurity=False).digest()


class InventoryError(ValueError):
    """The local comparison cannot provide a complete, trustworthy inventory."""


class GitTimeout(InventoryError):
    """An individual Git read or comparison ran out of time."""


@dataclass(frozen=True)
class ChangedPath:
    path: str
    status: _Status
    base_mode: str
    result_mode: str
    base_blob: str
    result_blob: str

    @property
    def is_regular_modification(self) -> bool:
        return (self.status == "modified" and self.base_mode == self.result_mode
                and self.result_mode in {"100644", "100755"})

    @property
    def supports_file_review(self) -> bool:
        return self.is_regular_modification and has_python_suffix(self.path)


@dataclass(frozen=True)
class TreePythonFile:
    path: str
    blob: str | None


def _find_git(root: Path) -> str:
    name = "git.exe" if os.name == "nt" else "git"
    for entry in os.get_exec_path():
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        executable = (directory / name).resolve()
        if (executable.is_relative_to(root) or executable.parent == Path.cwd()
                or not executable.is_file() or not os.access(executable, os.X_OK)):
            continue
        return str(executable)
    raise InventoryError("An installed Git executable is required outside the selected repository.")


def _environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    return {**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


@contextmanager
def _git_stdin(data: bytes | None) -> Iterator[IO[bytes] | int]:
    if data is None:
        yield subprocess.DEVNULL
        return
    # A short, anonymous input file avoids a pipe writer blocking behind Git's stdout.
    with TemporaryFile() as stream:
        stream.write(data)
        stream.seek(0)
        yield stream


def _run_git(executable: str, root: Path, args: tuple[str, ...], limit: int, deadline: float,
             *, input_data: bytes | None = None) -> bytes:
    def bounded(stream: IO[bytes]) -> bytes:
        output = stream.read(limit + 1)
        if len(output) > limit:
            raise InventoryError("Local Git output exceeds the comparison limit.")
        return output

    return _consume_git(executable, root, args, bounded, deadline, input_data=input_data)


def _consume_git(executable: str, root: Path, args: tuple[str, ...], consume: Callable[[IO[bytes]], _T],
                 deadline: float, *, input_data: bytes | None = None) -> _T:
    command = [executable, "--no-pager", "-c", "protocol.allow=never", "-c", "core.fsmonitor=false", *args]
    with (_git_stdin(input_data) as stdin,
          subprocess.Popen(command, cwd=root, env=_environment(), stdin=stdin,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process):
        stream = process.stdout
        if stream is None:
            raise InventoryError("Cannot read local Git output.")
        with ThreadPoolExecutor(max_workers=1) as reader:
            try:
                try:
                    pending = reader.submit(consume, stream)
                except RuntimeError as error:
                    # CPython reports a failed native thread start as this exact error.
                    # Do not relabel an unrelated executor or consumer failure as unavailable Git.
                    if error.args != ("can't start new thread",):
                        raise
                    raise InventoryError("Local Git reader could not start.") from error
                output = pending.result(timeout=max(0, deadline - monotonic()))
                if process.wait(timeout=max(0, deadline - monotonic())) != 0:
                    raise InventoryError("Local Git could not read the pinned objects.")
            except (ReaderTimeout, subprocess.TimeoutExpired) as error:
                raise GitTimeout("Local Git did not finish within the comparison deadline.") from error
            finally:
                # Close a producer that timed out or hit the cap before joining its reader.
                if process.poll() is None:
                    process.kill()
                    process.wait()
        return output


def _repository_location(output: bytes) -> tuple[bytes, Path]:
    """Accept exactly two records; never trim characters from a repository path."""
    records = output.split(b"\n")
    if len(records) != 3 or records[2]:
        raise InventoryError("Local repository identity unavailable.")
    bare, raw_metadata = records[:2]
    if bare.endswith(b"\r") and raw_metadata.endswith(b"\r"):
        bare, raw_metadata = bare[:-1], raw_metadata[:-1]
    admin = Path(raw_metadata.decode("utf-8"))
    validate_local_path(str(admin))
    if not admin.is_absolute() or not str(admin).isprintable():
        raise InventoryError("Local repository identity unavailable.")
    try:
        admin = admin.resolve(strict=True)
    except RuntimeError as error:
        raise InventoryError("Local repository identity unavailable.") from error
    validate_local_path(str(admin))
    return bare, admin


def _absolute_git_location(raw: bytes) -> Path:
    if not raw or len(raw) > 4096:
        raise InventoryError("Unconfirmed local Git location.")
    value = raw.decode("utf-8")
    validate_local_path(value)
    path = Path(value)
    if not path.is_absolute() or not value.isprintable() or ".." in path.parts:
        raise InventoryError("Unconfirmed local Git location.")
    try:
        resolved = path.resolve(strict=False)
    except RuntimeError as error:
        raise InventoryError("Unconfirmed local Git location.") from error
    validate_local_path(str(resolved))
    if not str(resolved).isprintable():
        raise InventoryError("Unconfirmed local Git location.")
    return resolved


def _worktree_location(record: bytes) -> Path:
    fields = record.split(b"\0")
    if len(fields) < 2 or not fields[0].startswith(b"worktree "):
        raise InventoryError("Unconfirmed local worktree record.")
    head = fields[1]
    if head == b"bare":
        if len(fields) != 2:
            raise InventoryError("Unconfirmed local worktree record.")
    else:
        if not head.startswith(b"HEAD ") or len(fields) < 3:
            raise InventoryError("Unconfirmed local worktree record.")
        oid = head[5:].decode("ascii")
        branch = fields[2]
        if ((oid != _ZERO and not exact_oid(oid))
                or (branch != b"detached" and not (branch.startswith(b"branch refs/heads/")
                                                    and len(branch) > len(b"branch refs/heads/")))):
            raise InventoryError("Unconfirmed local worktree record.")
        if any(field not in (b"locked", b"prunable") and not field.startswith((b"locked ", b"prunable "))
               for field in fields[3:]):
            raise InventoryError("Unconfirmed local worktree record.")
    return _absolute_git_location(fields[0][len(b"worktree "):])


def _worktree_locations(data: bytes) -> tuple[Path, ...]:
    if not data.endswith(b"\0\0"):
        raise InventoryError("Unconfirmed local worktree inventory.")
    records = data[:-2].split(b"\0\0")
    if not 1 <= len(records) <= 128:
        raise InventoryError("Local worktree inventory exceeds its limit.")
    paths = tuple(_worktree_location(record) for record in records)
    if len(set(paths)) != len(paths):
        raise InventoryError("Unconfirmed local worktree inventory.")
    return tuple(sorted(paths))


class LocalGit:
    """Only fixed read-only plumbing commands, never repository hooks or filters."""

    def __init__(self, path: str, *, identify_root: bool = False,
                 root_check: Callable[[], None] | None = None, deadline: float | None = None) -> None:
        self._root_check = root_check
        if root_check is not None:
            root_check()
        validate_local_path(path)
        try:
            self.root = Path(path).resolve(strict=True)
            validate_local_path(str(self.root))
            self.executable = _find_git(self.root)
        except RuntimeError as error:
            raise InventoryError("Cannot resolve the selected local repository.") from error
        self.deadline = monotonic() + COMPARISON_SECONDS
        if deadline is not None:
            self.deadline = min(self.deadline, deadline)
        self.metadata_root: Path | None = None
        self._bare = self._check_root(identify_root=identify_root)

    def _check_root(self, *, identify_root: bool) -> bool:
        if not self.root.is_dir():
            raise InventoryError("Select the root of an existing local Git repository.")
        if identify_root:
            # One existing call, not a second Git scan; the ordinary path is unchanged.
            output = self._read(("rev-parse", "--is-bare-repository", "--absolute-git-dir"), 8192)
            bare, self.metadata_root = _repository_location(output)
        else:
            bare = self._read(("rev-parse", "--is-bare-repository"), 16).strip()
        if bare not in (b"true", b"false"):
            raise InventoryError("Local Git returned an invalid repository type.")
        query = "--absolute-git-dir" if bare == b"true" else "--show-toplevel"
        path = self._read(("rev-parse", query), 4096).rstrip(b"\r\n").decode("utf-8")
        try:
            expected_root = Path(path).resolve(strict=True)
        except RuntimeError as error:
            raise InventoryError("Cannot resolve the selected local repository.") from error
        if expected_root != self.root:
            raise InventoryError("Select the root of an existing local Git repository.")
        return bare == b"true"

    def repository_locations(self) -> tuple[Path, Path, tuple[Path, ...]]:
        """Current Git admin, common admin and known worktree roots; no config or source reads."""
        # The initially observed type only chooses a valid command shape (--show-toplevel
        # fails on bare repositories). Re-observe the type and every path on every call.
        options = ("--path-format=absolute", "--is-bare-repository", "--absolute-git-dir", "--git-common-dir")
        query = options if self._bare else (*options, "--show-toplevel")
        rows = self._read(("rev-parse", *query), 16384).split(b"\n")
        if len(rows) != (4 if self._bare else 5) or rows[-1]:
            raise InventoryError("Unconfirmed local Git locations.")
        records = rows[:-1]
        if all(row.endswith(b"\r") for row in records):
            records = [row[:-1] for row in records]
        if records[0] != (b"true" if self._bare else b"false"):
            raise InventoryError("Unconfirmed local repository type.")
        actual, common = _absolute_git_location(records[1]), _absolute_git_location(records[2])
        selected = actual if self._bare else _absolute_git_location(records[3])
        if selected != self.root:
            raise InventoryError("Selected local repository root changed.")
        listed = _worktree_locations(self._read(("worktree", "list", "--porcelain", "-z"), _OUTPUT_BYTES))
        # With --separate-git-dir Git may report the main admin path rather than
        # the selected working root; both are independently known boundaries.
        return actual, common, tuple(sorted(set(listed) | {selected}))

    def worktree_metadata(self) -> Path:
        """Resolve this working copy's own metadata, not the shared Git directory."""
        if self._read(("rev-parse", "--is-inside-work-tree"), 16).strip() != b"true":
            raise InventoryError("Select the root of a Git working copy.")
        raw = self._read(("rev-parse", "--absolute-git-dir"), 4096).rstrip(b"\r\n").decode("utf-8")
        validate_local_path(raw)
        if not Path(raw).is_absolute():
            raise InventoryError("Git returned an ambiguous metadata path.")
        try:
            path = Path(raw).resolve(strict=True)
        except RuntimeError as error:
            raise InventoryError("Cannot resolve working copy metadata.") from error
        validate_local_path(str(path))
        return path

    def head_commit(self) -> str:
        """Resolve only the current HEAD for explicit local definition authoring."""
        commit = self._read(("rev-parse", "--verify", "HEAD"), 48).strip().decode("ascii")
        if not exact_oid(commit):
            raise InventoryError("Cannot determine the exact current commit.")
        return commit

    def tree(self, commit: str) -> str:
        if not exact_oid(commit):
            raise InventoryError("Expected complete 40-character commit IDs.")
        if self._read(("cat-file", "-t", commit), 16).strip() != b"commit":
            raise InventoryError("Expected a Git commit, not a tree or tag.")
        tree = self._read(("rev-parse", "--verify", f"{commit}^{{tree}}"), 48).strip().decode("ascii")
        if not exact_oid(tree):
            raise InventoryError("Cannot determine the exact Git tree.")
        return tree

    def changes(self, base: str, result: str) -> list[ChangedPath]:
        return _parse_changes(self._read(_diff_args(base, result), _OUTPUT_BYTES))

    def read_change_stream(self, base: str, result: str, consume: Callable[[IO[bytes]], _T]) -> _T:
        """Read one raw stream for two already resolved trees, never a path subset."""
        if not exact_oid(base) or not exact_oid(result):
            raise InventoryError("Invalid local comparison trees.")
        return self._consume(_diff_args(base, result), consume)

    def python_module(self, tree: str, module: str) -> tuple[str, str] | None:
        """Find one unambiguous in-tree Python file, never resolving links."""
        parts = module.split(".")
        if (not exact_oid(tree) or not parts or len(module) > 160
                or not all(part.isascii() and part.isidentifier() for part in parts)):
            raise InventoryError("Invalid local module identity.")
        stem = "/".join(parts)
        paths = (stem + ".py", stem + "/__init__.py")
        output = self._read(("ls-tree", "-z", "--full-tree", tree, "--", *paths), 1024)
        return _one_python_blob(output, paths)

    def _literal_entries(self, tree: str, paths: tuple[str, ...]) -> bytes:
        if not exact_oid(tree) or not 1 <= len(paths) <= 8 or len(set(paths)) != len(paths):
            raise InventoryError("Invalid local tree selection.")
        for path in paths:
            if (not path.isprintable() or len(path.encode("utf-8")) > _MAX_PATH_BYTES
                    or any(part in {"", ".", ".."} for part in path.split("/"))):
                raise InventoryError("Invalid local tree path.")
        literals = tuple(":(literal)" + path for path in paths)
        return self._read(("ls-tree", "-z", "--full-tree", tree, "--", *literals), 2048 * len(paths))

    def _literal_entry(self, tree: str, path: str) -> bytes:
        return self._literal_entries(tree, (path,))

    def regular_entries_at(self, tree: str, paths: tuple[str, ...]) -> dict[str, tuple[str, str]]:
        """Return mode and object ID by literal path, never trusting output order."""
        rows = self._literal_entries(tree, paths).split(b"\0")
        if rows.pop() or len(rows) != len(paths):
            raise InventoryError("Incomplete tracked selection.")
        entries: dict[str, tuple[str, str]] = {}
        for row in rows:
            file = _tree_python_file(row)
            if file.path not in paths or file.path in entries or file.blob is None:
                raise InventoryError("Expected distinct regular tracked files.")
            entries[file.path] = (row.partition(b" ")[0].decode("ascii"), file.blob)
        return entries

    def regular_blobs_at(self, tree: str, paths: tuple[str, ...]) -> dict[str, str]:
        return {path: oid for path, (_, oid) in self.regular_entries_at(tree, paths).items()}

    def path_absent(self, tree: str, path: str) -> bool:
        """Only a successful empty literal query proves absence; errors propagate."""
        return self._literal_entry(tree, path) == b""

    def regular_blob_at(self, tree: str, path: str, *, expected_mode: str | None = None) -> str:
        """Resolve one literal regular file, optionally cross-checking its raw diff mode."""
        row, separator, extra = self._literal_entry(tree, path).partition(b"\0")
        if not separator or extra:
            raise InventoryError("Expected one exact tracked file.")
        file = _tree_python_file(row)
        if expected_mode is not None and row.partition(b" ")[0].decode("ascii") != expected_mode:
            raise InventoryError("Local tree mode differs from the changed entry.")
        if file.path != path or file.blob is None:
            raise InventoryError("Expected a regular tracked file.")
        return file.blob

    def normal_blob_or_missing(self, tree: str, path: str) -> str | None:
        """One exact literal entry: normal 100644 blob, or confirmed absence/other type."""
        output = self._literal_entry(tree, path)
        if not output:
            return None
        row, separator, extra = output.partition(b"\0")
        meta, tab, raw_path = row.partition(b"\t")
        fields = meta.decode("ascii").split(" ")
        if (not separator or extra or not tab or len(fields) != 3 or not exact_oid(fields[2])
                or raw_path.decode("utf-8") != path):
            raise InventoryError("Unconfirmed literal tree entry.")
        mode, kind, oid = fields
        if (mode, kind) == ("100644", "blob"):
            return oid
        if (mode, kind) in (("100755", "blob"), ("120000", "blob"), ("160000", "commit"), ("040000", "tree")):
            return None
        raise InventoryError("Unconfirmed literal tree mode or type.")

    def python_files(self, tree: str) -> list[TreePythonFile]:
        """List bounded Python paths as stored in one exact tree, including unsupported modes."""
        if not exact_oid(tree):
            raise InventoryError("Invalid local tree identity.")
        output = self._read(("ls-tree", "-r", "-z", "--full-tree", tree, "--"), 256 * 1024)
        return [_tree_python_file(row) for row in output.split(b"\0") if row.endswith(b".py")]

    def read_map_tree(self, tree: str, consume: Callable[[IO[bytes]], _T]) -> _T:
        """Consume the exact recursive listing; return only after exit and root checks."""
        if not exact_oid(tree):
            raise InventoryError("Invalid local tree identity.")
        return self._consume(("ls-tree", "-r", "-z", "--full-tree", tree, "--"), consume)

    def _consume(self, args: tuple[str, ...], consume: Callable[[IO[bytes]], _T]) -> _T:
        deadline = self._read_deadline()
        result = _consume_git(self.executable, self.root, args, consume, deadline)
        if self._root_check is not None:
            self._root_check()
        if monotonic() >= deadline:
            raise GitTimeout("Local Git comparison deadline exceeded.")
        return result

    def pinned_blob_size(self, oid: str) -> int | None:
        if not exact_oid(oid):
            raise InventoryError("Expected a complete blob ID.")
        data = self._read(("cat-file", "--batch-check"), 96, input_data=(oid + "\n").encode("ascii"))
        return pinned_blob_size(data, oid)

    def blob(self, oid: str, limit: int) -> bytes:
        if not exact_oid(oid):
            raise InventoryError("Expected a complete blob ID.")
        return self._read(("cat-file", "blob", oid), limit)

    def _blob_batch_read(self, args: tuple[str, ...], cap: int, queries: bytes) -> bytes:
        return self._read(("cat-file", *args), cap, input_data=queries)

    def blobs(self, oids: tuple[str, ...], limit: int, *, require_present: bool = False) -> dict[str, bytes | None]:
        """Read only identified, size-checked blobs under the existing comparison deadline."""
        return read_blob_batch(oids, limit, self._blob_batch_read, require_present=require_present)

    def confirm_cached_blobs(self, oids: tuple[str, ...], limit: int) -> None:
        """Metadata only for facts whose exact blob contents were verified before."""
        confirm_blob_batch(oids, limit, self._blob_batch_read)

    def _read_deadline(self) -> float:
        now = monotonic()
        if now >= self.deadline:
            raise GitTimeout("Local Git comparison deadline exceeded.")
        if self._root_check is not None:
            self._root_check()
        return min(self.deadline, now + _TIMEOUT_SECONDS)

    def _read(self, args: tuple[str, ...], limit: int, *, input_data: bytes | None = None) -> bytes:
        output = _run_git(self.executable, self.root, args, limit, self._read_deadline(),
                          input_data=input_data)
        if self._root_check is not None:
            self._root_check()
        return output


@dataclass(frozen=True)
class LocalChangeSet:
    """One bounded read of two exact commits, their trees and actual changed paths."""

    repository: LocalGit
    base_commit: str
    result_commit: str
    base_tree: str
    tree: str
    changes: list[ChangedPath]

    @classmethod
    def read(cls, repository: LocalGit, base: str, result: str) -> "LocalChangeSet":
        base_tree, tree = repository.tree(base), repository.tree(result)
        return cls(repository, base, result, base_tree, tree, repository.changes(base_tree, tree))


def _tree_python_file(row: bytes) -> TreePythonFile:
    meta, sep, raw_path = row.partition(b"\t")
    fields = meta.decode("ascii").split(" ")
    if not sep or len(fields) != 3 or not exact_oid(fields[2]):
        raise InventoryError("Malformed local tree entry.")
    path = raw_path.decode("utf-8")
    regular = fields[0] in {"100644", "100755"} and fields[1] == "blob"
    return TreePythonFile(path, fields[2] if regular and path.isprintable() and len(raw_path) <= _MAX_PATH_BYTES else None)


def _one_python_blob(output: bytes, paths: tuple[str, str]) -> tuple[str, str] | None:
    if not output:
        return None
    row, separator, extra = output.partition(b"\0")
    meta, tab, raw_path = row.partition(b"\t")
    fields = meta.decode("ascii").split(" ")
    path = raw_path.decode("ascii")
    if (not separator or extra or not tab or len(fields) != 3 or path not in paths
            or fields[0] not in {"100644", "100755"} or fields[1] != "blob" or not exact_oid(fields[2])):
        raise InventoryError("Ambiguous or unsupported in-tree Python module.")
    return path, fields[2]


def _diff_args(base: str, result: str) -> tuple[str, ...]:
    return ("diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-commit-id",
            "--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", base, result, "--")


def _parse_change(metadata: bytes, raw_path: bytes) -> ChangedPath:
    fields = metadata.decode("ascii").removeprefix(":").split(" ")
    if not metadata.startswith(b":") or len(fields) != 5:
        raise InventoryError("Malformed local Git change record.")
    base_mode, result_mode, base_oid, result_oid, raw_status = fields
    status = _STATUS.get(raw_status)
    if status is None or any(mode not in _MODES for mode in (base_mode, result_mode)):
        raise InventoryError("Unsupported local Git change record.")
    if not _valid_objects(status, base_mode, result_mode, base_oid, result_oid):
        raise InventoryError("Invalid local Git object identity.")
    path = raw_path.decode("utf-8")
    if len(raw_path) > _MAX_PATH_BYTES or not path.isprintable():
        raise InventoryError("A changed path cannot be represented safely.")
    return ChangedPath(path, status, base_mode, result_mode, base_oid, result_oid)


def _valid_objects(status: _Status, base_mode: str, result_mode: str, base: str, result: str) -> bool:
    if status == "added":
        return base_mode == "000000" and base == _ZERO and result_mode != "000000" and exact_oid(result)
    if status == "deleted":
        return result_mode == "000000" and result == _ZERO and base_mode != "000000" and exact_oid(base)
    return "000000" not in (base_mode, result_mode) and exact_oid(base) and exact_oid(result)


def _parse_changes(output: bytes) -> list[ChangedPath]:
    if not output:
        return []
    parts = output.split(b"\0")
    count, remainder = divmod(len(parts) - 1, 2)
    if parts[-1] or remainder or count > MAX_CHANGES:
        raise InventoryError("Local Git changes are malformed or exceed 256 paths.")
    changes = [_parse_change(head, path) for head, path in zip(parts[:-1:2], parts[1::2])]
    if len({item.path for item in changes}) != count:
        raise InventoryError("Local Git reported duplicate changed paths.")
    return sorted(changes, key=lambda item: item.path)
