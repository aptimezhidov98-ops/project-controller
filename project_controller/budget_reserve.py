"""Opt-in command to reserve simulated budget units in a private local ledger."""

import argparse
import json
import re
import sqlite3
import sys

from .budget_ledger import (
    MAX_BUDGET_UNITS,
    ClaimBinding,
    Reservation,
    reserve_locally,
    scoped_budgets,
)
from .task_plan import is_input_revision, is_task_id

_FLAGS = ("state-dir", "project", "task", "period", "attempt", "units", "task-limit", "project-limit", "period-limit")
_DECIMAL = re.compile(r"[0-9]{1,19}")


def _parse_units(value: str) -> int:
    if _DECIMAL.fullmatch(value) is None or int(value) > MAX_BUDGET_UNITS:
        raise ValueError("Use known non-negative integer units.")
    return int(value)


def _parse_request(argv: list[str]) -> tuple[str, Reservation, ClaimBinding | None, bool, str | None]:
    parser = argparse.ArgumentParser(prog="project_controller budget-reserve", allow_abbrev=False,
                                     description="Reserve simulated local units; never spend or launch anything.")
    for name in _FLAGS:
        parser.add_argument("--" + name, required=True, action="append")
    if any(arg in ("-h", "--help", "--checkpoint-dir") or arg.startswith("--checkpoint-dir=") for arg in argv):
        parser.add_argument("--checkpoint-dir", action="append", help="explicit independent checkpoint for a protected budget")
    parser.add_argument("--claim-state-dir", action="append")
    parser.add_argument("--input-revision", action="append")
    parser.add_argument("--worktree", action="append", help="exact Git working copy of a guarded claim")
    parser.add_argument("--return", action="count", default=0, dest="return_count")
    parser.add_argument("--confirm-stopped-no-spend", action="count", default=0)
    args = parser.parse_args(argv)
    values = vars(args)
    if any(len(values[name.replace("-", "_")]) != 1 for name in _FLAGS):
        parser.error("Provide each option exactly once.")
    checkpoint = getattr(args, "checkpoint_dir", None)
    if checkpoint is not None and (len(checkpoint) != 1 or not checkpoint[0]):
        parser.error("Provide one explicit checkpoint directory.")
    binding, returning = _parse_binding(args, parser)
    project, task, period, attempt = (values[key][0] for key in ("project", "task", "period", "attempt"))
    if not all(map(is_task_id, (project, task, period, attempt))):
        parser.error("Invalid project, task, period or attempt ID.")
    try:
        units, task_limit, project_limit, period_limit = (
            _parse_units(values[key][0]) for key in ("units", "task_limit", "project_limit", "period_limit"))
    except ValueError as error:
        parser.error(str(error))
    budgets = scoped_budgets(project, task, period, (task_limit, project_limit, period_limit))
    return (values["state_dir"][0], Reservation(project, task, period, attempt, units, budgets),
            binding, returning, checkpoint[0] if checkpoint is not None else None)


def _parse_binding(args: argparse.Namespace, parser: argparse.ArgumentParser) -> tuple[ClaimBinding | None, bool]:
    returning = args.return_count
    if returning != args.confirm_stopped_no_spend or returning > 1:
        parser.error("Return requires one explicit stopped-without-spend confirmation.")
    if args.worktree is not None and (len(args.worktree) != 1 or not args.worktree[0]):
        parser.error("Provide one explicit Git working copy.")
    if args.claim_state_dir is None and args.input_revision is None and args.worktree is None and not returning:
        return None, False
    if (not args.claim_state_dir or len(args.claim_state_dir) != 1 or not args.input_revision
            or len(args.input_revision) != 1 or not is_input_revision(args.input_revision[0])):
        parser.error("Provide one claim state directory and exact input revision.")
    worktree = args.worktree[0] if args.worktree else None
    return ClaimBinding(args.claim_state_dir[0], args.input_revision[0], worktree), bool(returning)


def budget_reserve_command(argv: list[str]) -> int:
    directory, request, binding, returning, checkpoint_dir = _parse_request(argv)
    try:
        result = reserve_locally(directory, request, binding=binding, returning=returning, checkpoint_dir=checkpoint_dir)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        print("project-controller: Local budget ledger is invalid, busy or unavailable.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["status"] in ("reserved", "already_reserved", "returned", "already_returned") else 4
