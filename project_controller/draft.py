"""Generate a read-only manual task draft from a saved PR wait report."""

import argparse
import os
import re
import stat
import sys
from dataclasses import dataclass

from .github import positive_integer
from .handoff import looks_sensitive
from .json_input import unambiguous_loads
from .summary import FAILURE_CONCLUSIONS, summarize_runs

MAX_BYTES = 1 << 20
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
_RUN_LOCATOR = re.compile(
    rf"(?i:https://github[.]com)/({_REPOSITORY.pattern})/actions/runs/([1-9][0-9]*)",
    re.ASCII,
)
_PATH_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", re.IGNORECASE | re.ASCII)
_REPORT_FIELDS = {"repository", "pull_request", "state", "head_sha", "wait_reason", "summary",
                  "workflow_runs"}
_RUN_FIELDS = {"id", "run_attempt", "status", "conclusion", "name", "url"}


@dataclass(frozen=True)
class Target:
    repository: str
    pr: int
    sha: str
    run: int
    attempt: int


def _safe_file(path):
    return (len(path) <= 96 and not looks_sensitive(path)
            and all(_PATH_PART.fullmatch(part) and not part.endswith(".")
                    and not _DEVICE.fullmatch(part) for part in path.split("/")))


def _identity(value):
    if not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise ValueError("Invalid identifier.")
    return int(value)


def _numeric_id(value):
    return positive_integer(value) and value < 10**20


def _locator_contradicts(url, repository, run):
    # A canonical locator can contradict the structured identity; absent or
    # noncanonical evidence never helps to establish it. Do not fetch or copy it.
    match = _RUN_LOCATOR.fullmatch(url)
    if match is None:
        return False
    located_repo, located_run = match.groups()
    if located_repo.split("/")[1] in (".", ".."):
        return False
    return located_repo.lower() != repository.lower() or located_run != str(run)


def _observed_outcome(report, target):
    # This profile recognizes the original PR wait shape, not an arbitrary
    # report with a passing summary. Unknown fields may change its meaning.
    if (not isinstance(report, dict) or not report.keys() <= _REPORT_FIELDS
            or report.get("repository") != target.repository
            or not _numeric_id(report.get("pull_request")) or report["pull_request"] != target.pr
            or report.get("head_sha") != target.sha or report.get("state", "open") != "open"
            or report.get("wait_reason") != "completed"):
        return None
    runs = report.get("workflow_runs")
    if not isinstance(runs, list) or not 1 <= len(runs) <= 1000:
        return None
    seen = set()
    selected = None
    for row in runs:
        if not isinstance(row, dict) or row.keys() != _RUN_FIELDS:
            return None
        run, attempt, conclusion = row["id"], row["run_attempt"], row["conclusion"]
        if (not _numeric_id(run) or run in seen or not _numeric_id(attempt)
                or row["status"] != "completed" or not isinstance(conclusion, str)
                or not all(isinstance(row[k], str) and row[k] for k in ("name", "url"))
                or _locator_contradicts(row["url"], target.repository, run)):
            return None
        seen.add(run)
        if conclusion != "success" and conclusion not in FAILURE_CONCLUSIONS:
            return None
        if (run, attempt) == (target.run, target.attempt):
            selected = summarize_runs([row])
    total = summarize_runs(runs)
    if selected != total or total != report.get("summary"):
        return None
    return selected


def _render(report, target, files):
    outcome = _observed_outcome(report, target)
    action, acceptance = {
        "failed": ("Inspect the observed failed run.", "First supported failure finding for that run and attempt, or an explicit evidence gap."),
        "passed": ("Continue manual review; this is not merge approval.", "Review separates the observed passes from checks not verified for this revision."),
        None: ("Recheck the target.", "A new matching, completed observation is needed."),
    }[outcome]
    return "\n".join((
        "Offline manual draft v1",
        f"Requested: {target.repository} PR #{target.pr}; SHA: {target.sha}; run {target.run}; attempt {target.attempt}.",
        f"Imported observation: {outcome or 'unconfirmed'}.",
        "Proposed files (not write permission): " + (", ".join(sorted(files)) if outcome and files else "(none)"),
        f"Next action: {action}",
        f"Acceptance: {acceptance}",
        "Offline: source not authenticated; current SHA and attempt not verified. Recheck before handoff.",
        "Cost: unknown. No execution, sending, or authorization.",
    ))


def _check_json_depth(data):
    # The C JSON decoder's recursion threshold varies between Python builds.
    # Limit container nesting before decoding, ignoring delimiters inside strings.
    depth = 0
    in_string = escaped = False
    for byte in data:
        if in_string:
            if escaped:
                escaped = False
            elif byte == ord("\\"):
                escaped = True
            elif byte == ord('"'):
                in_string = False
        elif byte == ord('"'):
            in_string = True
        elif byte in b"[{":
            depth += 1
            if depth > 64:
                raise ValueError
        elif byte in b"]}":
            depth -= 1


def _read_report(path):
    # Never open URLs/UNC shares or wait on a FIFO. Read no more than the cap
    # plus a sentinel, even if a regular file changes after the size check.
    if path.replace("\\", "/").startswith("//") or "://" in path:
        raise ValueError
    with open(path, "rb", opener=lambda name, flags: os.open(
            name, flags | getattr(os, "O_NONBLOCK", 0))) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError
        data = source.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError
    _check_json_depth(data)
    return unambiguous_loads(data.decode("utf-8-sig"), reject_constants=True)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse usually echoes the invalid token (possibly a credential).
        super().error("Invalid draft arguments; see draft --help.")


def draft_command(argv):
    parser = _Parser(prog="project_controller draft", allow_abbrev=False,
                     description="Create an offline draft, without sending or executing anything.")
    for name in ("report", "repository", "pr", "sha", "run", "attempt", "schema-version"):
        parser.add_argument("--" + name, action="append", required=name != "schema-version")
    parser.add_argument("--allow-file", action="append", default=[], metavar="PATH")
    args = parser.parse_args(argv)
    # Reject repeated singleton flags instead of silently choosing a target.
    if (any(len(getattr(args, key)) != 1 for key in ("report", "repository", "pr", "sha", "run", "attempt"))
            or args.schema_version not in (None, ["1"])):
        parser.error("ambiguous target or profile")
    repo, sha = args.repository[0], args.sha[0]
    files = args.allow_file
    if (len(repo) > 128 or not _REPOSITORY.fullmatch(repo) or repo.split("/")[1] in (".", "..")
            or looks_sensitive(repo) or not re.fullmatch(r"[a-f0-9]{40}", sha)
            or len(files) > 8 or not all(map(_safe_file, files))
            or len({path.lower() for path in files}) != len(files)):
        parser.error("unsafe target or scope")
    try:
        target = Target(repo, _identity(args.pr[0]), sha, _identity(args.run[0]), _identity(args.attempt[0]))
    except ValueError:
        parser.error("invalid identifier")
    try:
        report = _read_report(args.report[0])
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable draft report.", file=sys.stderr)
        return 1
    print(_render(report, target, files))
    return 0
