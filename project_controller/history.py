"""Store the last complete report per repository and target."""

import hashlib
import json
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
    AttemptEvidenceError,
    AttemptMemory,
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
_NOT_CAPTURED = object()
ATTEMPT_REGRESSION_DETAIL = ATTEMPT_DETAILS[ATTEMPT_REGRESSION]
_CONFLICT_STEP = "Recheck the target before updating history."
_MAX_GENERATION = (1 << 63) - 1


def _target(repository, pull_request, branch):
    target = ["branch", branch] if branch is not None else ["pull_request", pull_request]
    return [repository.lower(), *target]


def _snapshot_path(directory, identity):
    key = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
    return directory / f"{key}.json"


def _read_bytes(path):
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise OSError("Invalid history snapshot file.")
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _snapshot_token(contents):
    return None if contents is None else hashlib.sha256(contents).digest()


def capture_baseline(directory, repository, pull_request, *, branch=None):
    """Read without creating history or holding a lock during later network requests."""
    path = _snapshot_path(directory, _target(repository, pull_request, branch))
    return _capture_token(path)


def _capture_token(path):
    try:
        return _snapshot_token(_read_bytes(path))
    except OSError:
        return _UNREADABLE


def _next_generation(generation: int) -> int:
    if generation == _MAX_GENERATION:
        raise OSError("History generation is exhausted.")
    return generation + 1


def _persist_state(path, previous, current, generation, memory, old_payload):
    payload = memory.payload(previous)
    if payload == old_payload:
        return
    # A conflict before any trustworthy observation has metadata but no report.
    record = (dict(previous) if previous is not None else
              {key: current[key] for key in ("identity", "head_sha")})
    record.update(version=1 if previous is not None else 2, generation=_next_generation(generation))
    record["attempt_evidence"] = payload
    write_snapshot(path, record)


def _classify_history(path, current, report, *, baseline, contents, conflicts_only=False):
    previous, generation, stored_head, old_payload = _decode_snapshot(contents, current["identity"])
    same_head = stored_head == current["head_sha"]
    memory = AttemptMemory.from_runs(previous["workflow_runs"] if same_head and previous else [])
    if same_head and old_payload is not None:
        memory.decode(old_payload)
    stale_writer = baseline != _snapshot_token(contents)
    wait = report.get("wait_reason", "completed")
    # Partial reports never advance history to another SHA or clear old evidence.
    if not same_head and (conflicts_only or (
            stored_head is not None and (stale_writer or wait != "completed"))):
        return {"status": "not_saved", "next_step": _CONFLICT_STEP}
    memory.note_conflicts(report)
    reason = ATTEMPT_CONFLICT if wait == "attempt_conflict" else memory.blocking_reason(report)
    if reason is not None or conflicts_only:
        if reason == ATTEMPT_CONFLICT or (conflicts_only and memory.conflicts):
            _persist_state(path, previous if same_head else None, current, generation, memory, old_payload)
            reason = ATTEMPT_CONFLICT
        return _not_saved(reason)
    if stale_writer and not _dominates(current, previous):
        return _not_saved(None)
    return _save_complete(path, previous, current, memory, old_payload, generation)


def _not_saved(reason):
    result = {"status": "not_saved", "next_step": _CONFLICT_STEP}
    return {**result, "reason": reason} if reason is not None else result


def _save_complete(path, previous, current, memory, old_payload, generation):
    result = compare_snapshots(previous, current)
    memory.accept(current["workflow_runs"])
    payload = memory.payload(current)
    if result["status"] != "unchanged" or payload != old_payload:
        record = {**current, "generation": _next_generation(generation)}
        if payload is not None:
            record["attempt_evidence"] = payload
        write_snapshot(path, record)
    return {**result, "next_step": NEXT_STEPS[current["summary"]]}


def compare_and_save(directory, report, *, baseline=_NOT_CAPTURED, conflicts_only=False):
    """Compare atomically; partial observations can preserve conflicts, not replace reports."""
    if not conflicts_only and report.get("wait_reason", "completed") not in ("completed", "attempt_conflict"):
        return {"status": "not_saved", "next_step": "Resume the check to confirm the outcome."}

    identity = _target(report["repository"], report.get("pull_request"), report.get("branch"))
    path = _snapshot_path(directory, identity)
    if baseline is _NOT_CAPTURED:
        baseline = _capture_token(path)
    current = {"version": 1, "identity": identity, "head_sha": report["head_sha"],
               "summary": report["summary"], "workflow_runs": report["workflow_runs"]}
    try:
        if baseline is _UNREADABLE:
            raise OSError("Could not read the initial history baseline.")
        if conflicts_only and _read_bytes(path) is None:
            return _not_saved(None)  # No baseline comparison; do not create the lock or history.
        with history_lock(path):
            return _classify_history(path, current, report, baseline=baseline, contents=_read_bytes(path),
                                     conflicts_only=conflicts_only)
    except AttemptEvidenceError:
        return {"status": "unavailable", "reason": ATTEMPT_EVIDENCE_ERROR,
                "next_step": "Check or recover the existing history snapshot before using this result."}
    except OSError:
        return {"status": "unavailable", "reason": ATTEMPT_EVIDENCE_ERROR,
                "next_step": "Check access to the history directory."}


def _decode_snapshot(contents, identity):
    if contents is None:
        return None, 0, None, None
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
    head = data["head_sha"]
    if data["version"] == 2:
        if set(data) != {"identity", "head_sha", "generation", "version", "attempt_evidence"}:
            raise AttemptEvidenceError()
        return None, generation, head, payload
    if not _valid_snapshot(data):
        raise AttemptEvidenceError()
    return data, generation, head, payload


def _snapshot_generation(data) -> int:
    if not isinstance(data, dict) or "generation" not in data:
        return 0
    value = data["generation"]
    if not positive_integer(value) or value > _MAX_GENERATION:
        raise OSError("Invalid history generation.")
    return value


def _valid_envelope(data, identity) -> bool:
    return (isinstance(data, dict) and type(data.get("version")) is int
            and data["version"] in (1, 2) and data.get("identity") == identity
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


def write_snapshot(path, snapshot):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        # Keep the temporary file beside the destination for an atomic replacement.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(snapshot, stream)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
