"""One size-checked immutable Git blob, one bounded parser process, never execute source."""

import subprocess
import sys
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as ReaderTimeout
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event
from time import monotonic

from .dependency_metadata import (
    LARGE_ISSUES,
    LARGE_PROFILE,
    LARGE_SOURCE_BYTES,
    Record,
    StepExpired,
    canonical,
    empty_file,
    valid_file,
)
from .git_blob_batch import SourceUnavailable
from .git_change_inventory import InventoryError, LocalGit, git_blob_digest
from .json_input import decode_local_json
from .quality_report import MAX_SOURCE_BYTES

MAX_RESULT = 1024 * 1024
PARSER_SECONDS = 4.0
_WORKER = Path(__file__).with_name("dependency_large_worker.py").resolve()
_EXIT_REASONS = {20: "parser_unavailable", 21: "parser_memory_limit", 22: "parser_result_limit"}
_POLL = .05


def _stopping(cancel: Event | None, step_end: float, worker_end: float = float("inf")) -> float:
    if cancel is not None and cancel.is_set():
        raise CancelledError
    now = monotonic()
    if now >= step_end and step_end <= worker_end:
        raise StepExpired("Insufficient time left in this step for isolated parsing.")
    if now >= worker_end:
        return 0
    return min(_POLL, worker_end - now, step_end - now)


def _receive(process: subprocess.Popen, result: Future[bytes], cancel: Event | None,
             step_end: float, worker_end: float) -> tuple[str | None, bytes]:
    while wait := _stopping(cancel, step_end, worker_end):
        try:
            output = result.result(timeout=wait)
            wait = _stopping(cancel, step_end, worker_end)
            if not wait:
                break
            if len(output) > MAX_RESULT:
                return "parser_result_limit", b""
            status = process.wait(timeout=wait)
            if not _stopping(cancel, step_end, worker_end):
                break
            return (_EXIT_REASONS.get(status, "parser_failed") if status else None), output
        except (ReaderTimeout, subprocess.TimeoutExpired):
            continue
    return "parser_timeout", b""


def _collect(process: subprocess.Popen, cancel: Event | None, step_end: float,
             worker_end: float) -> tuple[str | None, bytes]:
    assert process.stdout is not None
    reader = None
    try:
        try:
            reader = ThreadPoolExecutor(max_workers=1)
            result = reader.submit(process.stdout.read, MAX_RESULT + 1)
        except (MemoryError, OSError, RuntimeError):
            return "parser_unavailable", b""
        return _receive(process, result, cancel, step_end, worker_end)
    finally:
        # Even if the reader failed to start, reap the child before joining a
        # reader potentially blocked on a pipe whose writer is still running.
        if process.poll() is None:
            process.kill()
        process.wait()
        if reader is not None:
            reader.shutdown()


def _isolated(path: str, oid: str, data: bytes, cancel: Event | None, step_end: float) -> Record:
    end = monotonic() + PARSER_SECONDS
    _stopping(cancel, step_end, end)
    try:
        with TemporaryFile() as source:
            source.write(data)
            source.seek(0)
            if not _stopping(cancel, step_end, end):
                return empty_file(path, oid, "unparsed", "parser_timeout")
            try:
                worker = subprocess.Popen([sys.executable, "-I", "-B", "-S", str(_WORKER), path, oid],
                                          stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                          cwd=_WORKER.parent)
            except OSError:
                return empty_file(path, oid, "unparsed", "parser_unavailable")
            with worker:
                issue, output = _collect(worker, cancel, step_end, end)
    except OSError:
        return empty_file(path, oid, "unparsed", "parser_io_unavailable")
    if issue is not None:
        return empty_file(path, oid, "unparsed", issue)
    row = _validated_reply(path, oid, data, output)
    return row if _stopping(cancel, step_end, end) else empty_file(path, oid, "unparsed", "parser_timeout")


def _blob_coordinates(row: Record, data: bytes) -> bool:
    # The parser normalizes CR, LF and CRLF. Scope coordinate checks to this
    # actual whole module, not merely the maximum possible bytes per profile.
    last = 1 + data.count(b"\r") + data.count(b"\n") - data.count(b"\r\n")
    return (all(f[2] <= last for f in row["functions"])
            and all(item[-1][1] <= last for key in ("imports", "calls") for item in row[key]))


def _validated_reply(path: str, oid: str, data: bytes, output: bytes) -> Record:
    try:
        row = decode_local_json(output, max_depth=12)
        if (isinstance(row, dict) and valid_file(row, profile=LARGE_PROFILE)
                and row["path"] == path and row["blob"] == oid and row["status"] in ("parsed", "unparsed")
                and row["unique_module"] is False and LARGE_ISSUES.isdisjoint(row["issues"])
                and _blob_coordinates(row, data) and canonical(row) == output):
            return row
    except (ValueError, UnicodeError, TypeError, RecursionError):
        pass
    return empty_file(path, oid, "unparsed", "parser_failed")


def read_large_file(repository: LocalGit, path: str, oid: str, *, cancel: Event | None,
                    require_present: bool) -> Record:
    """Reached only when ordinary batch preflight supplied no content."""
    step_end = repository.deadline - 1
    _stopping(cancel, step_end)
    size = repository.pinned_blob_size(oid)
    _stopping(cancel, step_end)
    if size is None:
        if require_present:
            raise SourceUnavailable("Pinned source missing during large-file preflight.")
        return empty_file(path, oid, "unreadable", "source_missing")
    if size > LARGE_SOURCE_BYTES:
        return empty_file(path, oid, "unreadable", "source_size_limit")
    if size <= MAX_SOURCE_BYTES:
        raise InventoryError("Ordinary source was not confirmed by its batch.")
    data = repository.blob(oid, size)
    if len(data) != size or git_blob_digest(data).hex() != oid:
        raise InventoryError("Large-file bytes differ from the pinned source.")
    return _isolated(path, oid, data, cancel, step_end)
