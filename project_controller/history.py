"""Store the last complete report per repository and target."""

import hashlib
import json
from pathlib import Path
import re
import tempfile

from .github import positive_integer
from .json_input import unambiguous_loads
from .summary import summarize_runs


NEXT_STEPS = {
    "passed": "The observed runs passed.",
    "failed": "Inspect the failed run or request --diagnose.",
    "pending": "Check again after the pending runs complete.",
    "no_runs": "Check whether GitHub has started a run for this revision.",
    "inconclusive": "Inspect the run outcomes in GitHub.",
}


def compare_and_save(directory, report):
    if report.get("wait_reason", "completed") != "completed":
        return {"status": "not_saved", "next_step": "Resume the check to confirm the outcome."}

    target = (["branch", report["branch"]] if "branch" in report
              else ["pull_request", report["pull_request"]])
    identity = [report["repository"].lower(), *target]
    key = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
    path = directory / f"{key}.json"
    current = {"version": 1, "identity": identity, "head_sha": report["head_sha"],
               "summary": report["summary"], "workflow_runs": report["workflow_runs"]}
    try:
        previous = read_snapshot(path, identity)
        result = compare_snapshots(previous, current)
        write_snapshot(path, current)
    except OSError:
        return {"status": "unavailable", "next_step": "Check access to the history directory."}
    return {**result, "next_step": NEXT_STEPS[current["summary"]]}


def read_snapshot(path, identity):
    try:
        data = unambiguous_loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, RecursionError):
        return None
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1 or data.get("identity") != identity
            or not isinstance(data.get("head_sha"), str)
            or re.fullmatch(r"[0-9a-f]{40}", data["head_sha"]) is None
            or not isinstance(data.get("workflow_runs"), list)):
        return None
    # Python considers True and 1.0 equal to 1, but a saved PR number is an integer.
    if type(data["identity"][-1]) is not type(identity[-1]):
        return None
    runs = data["workflow_runs"]
    if not all(valid_saved_run(run) for run in runs):
        return None
    if len({run["id"] for run in runs}) != len(runs):
        return None
    # Compare only against snapshots that agree with the shared summary rules.
    if data.get("summary") != summarize_runs(runs):
        return None
    return data


def valid_saved_run(run):
    return (isinstance(run, dict) and positive_integer(run.get("id"))
            and all(isinstance(run.get(key), str) and run[key]
                    for key in ("name", "status", "url"))
            and "run_attempt" in run
            and (run["run_attempt"] is None or positive_integer(run["run_attempt"]))
            and "conclusion" in run
            and (run["conclusion"] is None or isinstance(run["conclusion"], str)))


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
