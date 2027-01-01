"""Store the last complete report per repository and target."""

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from .github import positive_integer
from .history_attempts import (
    ATTEMPT_CONFLICT,
    ATTEMPT_DETAILS,
    ATTEMPT_EVIDENCE_ERROR,
    ATTEMPT_REGRESSION,
    HISTORY_SIZE_LIMIT,
    AttemptEvidenceError,
    AttemptMemory,
    TerminalObservation,
)
from .history_lock import history_lock
from .json_input import unambiguous_loads
from .summary import summarize_runs

NEXT_STEPS = {
    "passed": "The observed runs passed.",
    "failed": "Inspect the failed run or request --diagnose.",
    "pending": "Check again after the pending runs complete.",
    "no_runs": "Check whether GitHub has started a run for this revision.",
    "inconclusive": "Inspect the run outcomes in GitHub.",
}


_UNREADABLE = object()
_TOO_LARGE = object()
_NOT_CAPTURED = object()
ATTEMPT_REGRESSION_DETAIL = ATTEMPT_DETAILS[ATTEMPT_REGRESSION]
_CONFLICT_STEP = "Recheck the target before updating history."
_MAX_GENERATION = (1 << 63) - 1
_MAX_ARCHIVED_HEADS = 16
# Fits a full archive (16 * 4096 conflicts), all current attempt evidence and
# 1000 unusually large workflow names/URLs in the existing JSON encoding.
# Historical formats don't bound every string/number; a bigger valid file is
# possible and must be preserved, not treated as an empty history.
_MAX_HISTORY_BYTES = 32 * 1024 * 1024
_HISTORY_CHUNK_BYTES = 64 * 1024


class _HistoryTooLarge(OSError):
    """The snapshot cannot be read or published within the same byte limit."""


def _target(repository, pull_request, branch):
    target = ["branch", branch] if branch is not None else ["pull_request", pull_request]
    return [repository.lower(), *target]


def _snapshot_path(directory, identity):
    key = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
    return directory / f"{key}.json"


def _read_bounded(stream) -> bytearray:
    data = bytearray()
    while True:
        size = min(_HISTORY_CHUNK_BYTES, _MAX_HISTORY_BYTES + 1 - len(data))
        chunk = stream.read(size)
        if not chunk:
            return data
        if len(data) + len(chunk) > _MAX_HISTORY_BYTES:
            raise _HistoryTooLarge()
        data.extend(chunk)


def _read_bytes(path) -> bytearray | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Invalid history snapshot file.")
    # A file already observed to exist but lost before/during opening is an
    # unreadable baseline, not a confirmed absent one.
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise OSError("Invalid history snapshot file.")
        if opened.st_size > _MAX_HISTORY_BYTES:
            raise _HistoryTooLarge()
        data = _read_bounded(stream)
        after = os.fstat(stream.fileno())
        if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(data) != after.st_size:
            raise OSError("History snapshot changed during reading.")
        return data


def _read_observed_snapshot(path, *, previously_observed: bool) -> bytearray | None:
    contents = _read_bytes(path)
    if contents is None and previously_observed:
        # Do not recreate an empty anchor or treat a previous observation as
        # superseded merely because its on-disk evidence disappeared.
        raise AttemptEvidenceError()
    return contents


def _snapshot_token(contents):
    return None if contents is None else hashlib.sha256(contents).digest()


def capture_baseline(directory, repository, pull_request, *, branch=None):
    """Read without creating history or holding a lock during later network requests."""
    path = _snapshot_path(directory, _target(repository, pull_request, branch))
    return _capture_token(path)


def _capture_token(path):
    try:
        return _snapshot_token(_read_bytes(path))
    except _HistoryTooLarge:
        return _TOO_LARGE
    except OSError:
        return _UNREADABLE


def _next_generation(generation: int) -> int:
    if generation == _MAX_GENERATION:
        raise OSError("History generation is exhausted.")
    return generation + 1


def _write_history(path, record, generation, payload, archive):
    record = {**record, "generation": _next_generation(generation)}
    record.pop("attempt_evidence", None)
    record.pop("conflicts_by_head", None)
    saturated = record.get("archive_saturated", False) or len(archive) == _MAX_ARCHIVED_HEADS
    record["version"] = 3 if archive or saturated else (1 if "workflow_runs" in record else 2)
    if payload is not None:
        record["attempt_evidence"] = payload
    if record["version"] == 3:
        _validate_archive(archive, record["head_sha"], saturated)
        record["conflicts_by_head"] = archive
        if saturated:
            record["archive_saturated"] = True
    write_snapshot(path, record)


def _persist_conflict(path, stored, current, generation, memory, archive):
    if stored is not None and stored["head_sha"] != current["head_sha"]:
        facts = memory.conflict_rows()
        if archive.get(current["head_sha"]) != facts:
            updated = {**archive, current["head_sha"]: facts}
            _write_history(path, stored, generation, stored.get("attempt_evidence"), updated)
        return
    record = stored if stored is not None else {key: current[key] for key in ("identity", "head_sha")}
    previous = stored if stored is not None and "workflow_runs" in stored else None
    payload = memory.payload(previous)
    if payload != record.get("attempt_evidence"):
        _write_history(path, record, generation, payload, archive)


def _snapshot_memory(stored):
    runs = stored.get("workflow_runs", []) if stored is not None else []
    memory = AttemptMemory.from_runs(runs)
    if stored is not None and "attempt_evidence" in stored:
        memory.decode(stored["attempt_evidence"])
    return memory


def _classify_history(path, current, report, *, baseline, contents, conflicts_only,
                      terminal_observations: tuple[TerminalObservation, ...]):
    stored, generation, archive = _decode_snapshot(contents, current["identity"])
    previous = stored if stored is not None and "workflow_runs" in stored else None
    head = current["head_sha"]
    same_head = stored is not None and stored["head_sha"] == head
    stored_memory = _snapshot_memory(stored)
    memory = stored_memory if same_head else AttemptMemory()
    if not same_head:
        _restore_other_head(memory, archive, head, bool(stored and stored.get("archive_saturated")))
    memory.note_conflicts(report, terminal_observations)
    reason = (ATTEMPT_CONFLICT if conflicts_only and memory.conflicts else memory.blocking_reason(report))
    if reason == ATTEMPT_CONFLICT:
        _persist_conflict(path, stored, current, generation, memory, archive)
    if reason is not None or conflicts_only:
        return _not_saved(reason)
    if baseline != _snapshot_token(contents) and not _dominates(current, previous):
        return _not_saved(None)
    updated = _remaining_conflicts(archive, head, stored, stored_memory)
    return _save_complete(path, stored, current, memory, updated, generation)


def _restore_other_head(memory, archive, head, saturated):
    # An unlisted revision stays unverified after saturation, even if a slot is freed.
    if saturated and head not in archive:
        raise AttemptEvidenceError()
    memory.restore_conflicts(archive.get(head, []))


def _remaining_conflicts(archive, head, stored, stored_memory):
    updated = {key: rows for key, rows in archive.items() if key != head}
    if stored is not None and stored["head_sha"] != head and stored_memory.conflicts:
        updated[stored["head_sha"]] = stored_memory.conflict_rows()
    return updated


def _not_saved(reason):
    result = {"status": "not_saved", "next_step": _CONFLICT_STEP}
    return {**result, "reason": reason} if reason is not None else result


def _save_complete(path, stored, current, memory, archive, generation):
    previous = stored if stored is not None and "workflow_runs" in stored else None
    if stored is not None and stored.get("archive_saturated"):
        current = {**current, "archive_saturated": True}
    result = compare_snapshots(previous, current)
    memory.accept(current["workflow_runs"])
    payload = memory.payload(current)
    old_payload = previous.get("attempt_evidence") if previous is not None else None
    if result["status"] != "unchanged" or payload != old_payload:
        _write_history(path, current, generation, payload, archive)
    return {**result, "next_step": NEXT_STEPS[current["summary"]]}


def compare_and_save(directory, report, *, baseline=_NOT_CAPTURED, conflicts_only=False,
                     terminal_observations: tuple[TerminalObservation, ...] = ()):
    """Compare atomically; partial observations can preserve conflicts, not replace reports."""
    wait = report.get("wait_reason", "completed")
    incomplete_wait = wait in ("timeout", "request_limit")
    conflicts_only = conflicts_only or incomplete_wait
    if not conflicts_only and wait not in ("completed", "attempt_conflict"):
        return _resume_wait()

    identity = _target(report["repository"], report.get("pull_request"), report.get("branch"))
    path = _snapshot_path(directory, identity)
    if baseline is _NOT_CAPTURED:
        baseline = _capture_token(path)
    current = {"version": 1, "identity": identity, "head_sha": report["head_sha"],
               "summary": report["summary"], "workflow_runs": report["workflow_runs"]}
    try:
        if baseline is _TOO_LARGE:
            raise _HistoryTooLarge()
        if baseline is _UNREADABLE:
            raise OSError("Could not read the initial history baseline.")
        observed = baseline is not None
        if conflicts_only and not report.get("attempt_conflicts"):
            observed = _read_observed_snapshot(path, previously_observed=observed) is not None
            if not observed:
                return _resume_wait() if incomplete_wait else _not_saved(None)
        with history_lock(path):
            result = _classify_history(path, current, report, baseline=baseline,
                                       contents=_read_observed_snapshot(path, previously_observed=observed),
                                       conflicts_only=conflicts_only,
                                       terminal_observations=terminal_observations)
            return _resume_wait() if incomplete_wait and "reason" not in result else result
    except _HistoryTooLarge:
        return {"status": "unavailable", "reason": HISTORY_SIZE_LIMIT,
                "next_step": f"Snapshot size limit is {_MAX_HISTORY_BYTES} bytes. Preserve existing history."}
    except AttemptEvidenceError:
        return {"status": "unavailable", "reason": ATTEMPT_EVIDENCE_ERROR,
                "next_step": "Check or recover the existing history snapshot before using this result."}
    except OSError:
        return {"status": "unavailable", "reason": ATTEMPT_EVIDENCE_ERROR,
                "next_step": "Check access to the history directory."}


def _resume_wait():
    return {"status": "not_saved", "next_step": "Resume the check to confirm the outcome."}


def _decode_snapshot(contents, identity):
    if contents is None:
        return None, 0, {}
    try:
        data = unambiguous_loads(contents.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise AttemptEvidenceError() from error
    generation = _snapshot_generation(data)
    if not _valid_envelope(data, identity):
        raise AttemptEvidenceError()
    payload = data.get("attempt_evidence")
    if "attempt_evidence" in data and not isinstance(payload, dict):
        raise AttemptEvidenceError()
    if data["version"] == 2:
        if set(data) != {"identity", "head_sha", "generation", "version", "attempt_evidence"}:
            raise AttemptEvidenceError()
        return data, generation, {}
    archive = _decode_archive(data)
    _validate_report(data)
    return data, generation, archive


def _decode_archive(data):
    if data["version"] != 3:
        if "conflicts_by_head" in data or "archive_saturated" in data:
            raise AttemptEvidenceError()
        return {}
    if "conflicts_by_head" not in data or "generation" not in data:
        raise AttemptEvidenceError()
    archive = data["conflicts_by_head"]
    _validate_archive(archive, data["head_sha"], data.get("archive_saturated", False))
    return archive


def _validate_report(data):
    if data["version"] == 3 and "workflow_runs" not in data:
        if set(data) - {"archive_saturated"} != {"identity", "head_sha", "generation", "version",
                                                 "attempt_evidence", "conflicts_by_head"}:
            raise AttemptEvidenceError()
    elif not _valid_snapshot(data):
        raise AttemptEvidenceError()


def _validate_archive(archive, head, saturated):
    # Saturation must remain visible even after conflicts in known revisions are resolved.
    if not isinstance(archive, dict) or len(archive) > _MAX_ARCHIVED_HEADS or head in archive:
        raise AttemptEvidenceError()
    if type(saturated) is not bool or (not saturated and (not archive or len(archive) == _MAX_ARCHIVED_HEADS)):
        raise AttemptEvidenceError()
    for key, rows in archive.items():
        if re.fullmatch(r"[0-9a-f]{40}", key) is None:
            raise AttemptEvidenceError()
        memory = AttemptMemory()
        memory.restore_conflicts(rows)
        if not memory.conflicts:
            raise AttemptEvidenceError()


def _snapshot_generation(data) -> int:
    if not isinstance(data, dict) or "generation" not in data:
        return 0
    value = data["generation"]
    if not positive_integer(value) or value > _MAX_GENERATION:
        raise OSError("Invalid history generation.")
    return value


def _valid_envelope(data, identity) -> bool:
    return (isinstance(data, dict) and type(data.get("version")) is int
            and data["version"] in (1, 2, 3) and data.get("identity") == identity
            and type(data["identity"][-1]) is type(identity[-1])
            and isinstance(data.get("head_sha"), str)
            and re.fullmatch(r"[0-9a-f]{40}", data["head_sha"]) is not None)


def _valid_snapshot(data) -> bool:
    runs = data.get("workflow_runs")
    return (isinstance(runs, list) and all(valid_saved_run(run) for run in runs)
            and len({run["id"] for run in runs}) == len(runs)
            and data.get("summary") == summarize_runs(runs))


def valid_saved_run(run):
    return (isinstance(run, dict) and positive_integer(run.get("id"))
            and all(isinstance(run.get(key), str) and run[key]
                    for key in ("name", "status", "url"))
            and "run_attempt" in run
            and (run["run_attempt"] is None or positive_integer(run["run_attempt"]))
            and "conclusion" in run
            and (run["conclusion"] is None or isinstance(run["conclusion"], str)))


def _comparable_runs(snapshot):
    runs = snapshot["workflow_runs"]
    for run in runs:
        if not valid_saved_run(run) or not positive_integer(run["run_attempt"]):
            return None
        outcome = summarize_runs([run])
        if outcome == "inconclusive" or (outcome == "pending" and run["conclusion"] is not None):
            return None
    by_id = {run["id"]: run for run in runs}
    return by_id if len(by_id) == len(runs) else None


def _same_revision(candidate, other):
    return (candidate is not None and other is not None
            and candidate["identity"] == other["identity"]
            and candidate["head_sha"] == other["head_sha"])


def _dominates(candidate, other):
    """Prove newer attempts, not newer wall-clock time, SHA, or workflow IDs."""
    if not _same_revision(candidate, other):
        return False
    newer, older = _comparable_runs(candidate), _comparable_runs(other)
    if not newer or not older or newer.keys() != older.keys():
        return False
    greater = False
    for run_id, run in newer.items():
        prior = older[run_id]
        if run["run_attempt"] < prior["run_attempt"]:
            return False
        if run["run_attempt"] > prior["run_attempt"]:
            greater = True
        elif any(run[field] != prior[field] for field in ("name", "status", "conclusion", "url")):
            return False
    return greater


def compare_snapshots(previous, current):
    if previous is None:
        return {"status": "first"}

    before = {run["id"]: run for run in previous["workflow_runs"]}
    after = {run["id"]: run for run in current["workflow_runs"]}
    added = [run for key, run in after.items() if key not in before]
    removed = [run for key, run in before.items() if key not in after]
    changed = [
        {"run": run, "previous_attempt": before[key]["run_attempt"],
         "previous_status": before[key]["status"],
         "previous_conclusion": before[key]["conclusion"]}
        for key, run in after.items() if key in before and run != before[key]
    ]
    different = (added or removed or changed or previous["head_sha"] != current["head_sha"]
                 or previous["summary"] != current["summary"])
    return {"status": "changed" if different else "unchanged",
            "previous_head_sha": previous["head_sha"], "previous_summary": previous["summary"],
            "added_runs": added, "removed_runs": removed, "changed_runs": changed}


def _write_snapshot_body(stream, snapshot) -> bytes:
    written = 0
    digest = hashlib.sha256()
    try:
        # Keep the existing wire format (default JSON encoder, ASCII escaping).
        # Count each encoded piece before writing; never build a second entire
        # serialized document or publish bytes beyond the reader's limit.
        for piece in json.JSONEncoder().iterencode(snapshot):
            if len(piece) > _MAX_HISTORY_BYTES - written:
                raise _HistoryTooLarge()
            data = piece.encode("ascii")
            if stream.write(data) != len(data):
                raise OSError("Incomplete history snapshot write.")
            written += len(data)
            digest.update(data)
    except (ValueError, TypeError, RecursionError) as error:
        raise AttemptEvidenceError() from error
    return digest.digest()


def _validate_staged_snapshot(path, identity, expected_digest: bytes) -> None:
    contents = _read_bytes(path)
    if contents is None or _snapshot_token(contents) != expected_digest:
        raise OSError("History snapshot staging could not be verified.")
    stored, _, _ = _decode_snapshot(contents, identity)
    _snapshot_memory(stored)


def write_snapshot(path, snapshot):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        # Keep the temporary file beside the destination for an atomic replacement.
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            digest = _write_snapshot_body(stream, snapshot)
        _validate_staged_snapshot(temporary, snapshot["identity"], digest)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
