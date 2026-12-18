"""Store the last complete report per repository and target."""

import hashlib
import json
from pathlib import Path
import re
import stat
import tempfile

from .github import positive_integer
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
ATTEMPT_REGRESSION = "attempt_regression"
ATTEMPT_REGRESSION_DETAIL = (
    "The observation contains an older attempt than local history records for the same run."
)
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


def compare_and_save(directory, report, *, baseline=_NOT_CAPTURED):
    if report.get("wait_reason", "completed") != "completed":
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
        with history_lock(path):
            contents = _read_bytes(path)
            previous, generation = _decode_snapshot(contents, identity)
            # Classify a proven rollback even if another writer changed the baseline.
            if _has_attempt_regression(current, previous):
                return {"status": "not_saved", "reason": ATTEMPT_REGRESSION,
                        "next_step": _CONFLICT_STEP}
            if baseline != _snapshot_token(contents) and not _dominates(current, previous):
                return {"status": "not_saved", "next_step": _CONFLICT_STEP}
            result = compare_snapshots(previous, current)
            if result["status"] != "unchanged":
                if generation == _MAX_GENERATION:
                    raise OSError("History generation is exhausted.")
                write_snapshot(path, {**current, "generation": generation + 1})
    except OSError:
        return {"status": "unavailable", "next_step": "Check access to the history directory."}
    return {**result, "next_step": NEXT_STEPS[current["summary"]]}


def _decode_snapshot(contents, identity):
    if contents is None:
        return None, 0
    try:
        data = unambiguous_loads(contents.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, 0
    generation = 0
    if isinstance(data, dict) and "generation" in data:
        generation = data["generation"]
        if not positive_integer(generation) or generation > _MAX_GENERATION:
            raise OSError("Invalid history generation.")
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1 or data.get("identity") != identity
            or not isinstance(data.get("head_sha"), str)
            or re.fullmatch(r"[0-9a-f]{40}", data["head_sha"]) is None
            or not isinstance(data.get("workflow_runs"), list)):
        return None, generation
    # Python considers True and 1.0 equal to 1, but a saved PR number is an integer.
    if type(data["identity"][-1]) is not type(identity[-1]):
        return None, generation
    runs = data["workflow_runs"]
    if not all(valid_saved_run(run) for run in runs):
        return None, generation
    if len({run["id"] for run in runs}) != len(runs):
        return None, generation
    # Compare only against snapshots that agree with the shared summary rules.
    if data.get("summary") != summarize_runs(runs):
        return None, generation
    return data, generation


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


def _known_attempts(snapshot):
    attempts = {}
    for run in snapshot["workflow_runs"]:
        run_id = run["id"]
        if positive_integer(run_id):
            # A duplicate ID cannot identify one attempt unambiguously.
            attempts[run_id] = None if run_id in attempts else run["run_attempt"]
    return {key: value for key, value in attempts.items() if positive_integer(value)}


def _has_attempt_regression(candidate, previous):
    """One matched run can prove a rollback even when its peers have progressed."""
    if not _same_revision(candidate, previous):
        return False
    before = _known_attempts(previous)
    return any(key in before and attempt < before[key]
               for key, attempt in _known_attempts(candidate).items())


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
