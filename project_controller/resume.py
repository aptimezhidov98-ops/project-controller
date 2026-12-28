"""Compare two local resume snapshots; never run or authorize a task."""

import argparse
import json
import sys
from collections import defaultdict

from .github import positive_integer
from .report_target import is_report_repository
from .task_plan import (
    MAX_ENTRIES,
    MAX_TASKS,
    dependency_order,
    is_input_revision,
    is_task_id,
    is_tree_sha,
    read_snapshot,
)

_ENVELOPE = {"schema_version", "project", "tasks"}
_TARGET = ("repository", "pull_request")
_REVISION = ("head_sha", "run_id", "run_attempt", "input_revision")
_OBSERVATION = {"id", *_TARGET, *_REVISION}
_CHECKPOINT = _OBSERVATION | {"completed", "depends_on"}


def _index(document, *, checkpoint):
    if (not isinstance(document, dict) or document.keys() != _ENVELOPE
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or not is_task_id(document["project"]) or not isinstance(document["tasks"], list)
            or len(document["tasks"]) > MAX_TASKS):
        raise ValueError("Invalid resume envelope.")

    indexed = {}
    fields = _CHECKPOINT if checkpoint else _OBSERVATION
    for row in document["tasks"]:
        if not isinstance(row, dict) or row.keys() != fields:
            raise ValueError("Invalid resume task fields.")
        key, repo = row["id"], row["repository"]
        if (not is_task_id(key) or key in indexed
                or not is_report_repository(repo)
                or not all(positive_integer(row[field]) for field in ("pull_request", "run_id", "run_attempt"))
                or not is_tree_sha(row["head_sha"]) or not is_input_revision(row["input_revision"])):
            raise ValueError("Invalid resume task identity.")
        if checkpoint:
            deps = row["depends_on"]
            if (type(row["completed"]) is not bool or not isinstance(deps, list)
                    or len(deps) > MAX_ENTRIES or not all(map(is_task_id, deps))
                    or len(deps) != len(set(deps))):
                raise ValueError("Invalid checkpoint task state.")
        indexed[key] = row
    return indexed


def index_resume_snapshot(document, *, checkpoint: bool) -> dict:
    """Validate one supplied side of a resume comparison without inventing the other."""
    indexed = _index(document, checkpoint=checkpoint)
    if checkpoint:
        dependency_order(indexed)
    return indexed


def _conflicting_observations(observed):
    heads_by_target = defaultdict(set)
    evidence_by_run = defaultdict(set)
    groups = {}
    # All observations are evidence, including IDs absent from the checkpoint.
    # A GitHub run belongs to its repository, even when linked to several PRs.
    for key, row in observed.items():
        repo = row["repository"].lower()
        target = (repo, row["pull_request"])
        run = (repo, row["run_id"])
        heads_by_target[target].add(row["head_sha"])
        evidence_by_run[run].add((row["head_sha"], row["run_attempt"]))
        groups[key] = (target, run)
    return {key for key, (target, run) in groups.items()
            if len(heads_by_target[target]) > 1 or len(evidence_by_run[run]) > 1}


def _evidence(saved, observed, *, conflicting):
    if observed is None:
        return "unverified", "missing_observation"
    if any(saved[field] != observed[field] for field in _TARGET):
        return "unverified", "target_mismatch"
    if conflicting:
        return "unverified", "conflicting_observation"
    if any(saved[field] != observed[field] for field in _REVISION):
        return "stale", "evidence_changed"
    return "matched", None


def inspect_resume(checkpoint, observation):
    saved = _index(checkpoint, checkpoint=True)
    observed = _index(observation, checkpoint=False)
    if checkpoint["project"] != observation["project"]:
        raise ValueError("Resume projects differ.")

    conflicts = _conflicting_observations(observed)
    rows = []
    verified_chain = set()
    for key in dependency_order(saved):
        task = saved[key]
        evidence, reason = _evidence(task, observed.get(key), conflicting=key in conflicts)
        deps_verified = all(dep in verified_chain for dep in task["depends_on"])
        if task["completed"]:
            disposition = "completed"
            # Preserve the recorded completion, but do not unblock descendants
            # unless the whole completed chain has matching evidence.
            if deps_verified and evidence == "matched":
                verified_chain.add(key)
        elif evidence != "matched":
            disposition = "recheck"
        else:
            disposition = "ready" if deps_verified else "blocked"
        rows.append({"id": key, "evidence": evidence, "reason": reason, "disposition": disposition})

    return {"schema_version": 1, "project": checkpoint["project"],
            "tasks": sorted(rows, key=lambda row: row["id"])}


class _ResumeParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid resume arguments; see resume --help.")


def resume_command(argv):
    parser = _ResumeParser(prog="project_controller resume", allow_abbrev=False,
                           description="Compare two local snapshots without executing any task.")
    parser.add_argument("--checkpoint", required=True, action="append", metavar="FILE")
    parser.add_argument("--observation", required=True, action="append", metavar="FILE")
    try:
        args = parser.parse_args(argv)
        if len(args.checkpoint) != 1 or len(args.observation) != 1:
            parser.error("ambiguous path")
        report = inspect_resume(read_snapshot(args.checkpoint[0]), read_snapshot(args.observation[0]))
        print(json.dumps(report, indent=2))
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local resume input.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    return 0
