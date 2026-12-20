"""Opt-in command to reserve simulated budget units in a private local ledger."""

import argparse
import json
import re
import sqlite3
import sys

from .budget_ledger import MAX_BUDGET_UNITS, Budget, Reservation, reserve_locally
from .task_plan import is_task_id

_FLAGS = ("state-dir", "project", "task", "period", "attempt", "units", "task-limit", "project-limit", "period-limit")
_DECIMAL = re.compile(r"[0-9]{1,19}")


def _parse_units(value: str) -> int:
    if _DECIMAL.fullmatch(value) is None or int(value) > MAX_BUDGET_UNITS:
        raise ValueError("Use known non-negative integer units.")
    return int(value)


def _parse_request(argv: list[str]) -> tuple[str, Reservation]:
    parser = argparse.ArgumentParser(prog="project_controller budget-reserve", allow_abbrev=False,
                                     description="Reserve simulated local units; never spend or launch anything.")
    for name in _FLAGS:
        parser.add_argument("--" + name, required=True, action="append")
    values = vars(parser.parse_args(argv))
    if any(len(part) != 1 for part in values.values()):
        parser.error("Provide each option exactly once.")
    project, task, period, attempt = (values[key][0] for key in ("project", "task", "period", "attempt"))
    if not all(map(is_task_id, (project, task, period, attempt))):
        parser.error("Invalid project, task, period or attempt ID.")
    try:
        units, task_limit, project_limit, period_limit = (
            _parse_units(values[key][0]) for key in ("units", "task_limit", "project_limit", "period_limit"))
    except ValueError as error:
        parser.error(str(error))
    budgets = (Budget("task", project, task, task_limit), Budget("project", project, "", project_limit),
               Budget("period", "", period, period_limit))
    return values["state_dir"][0], Reservation(project, task, period, attempt, units, budgets)


def budget_reserve_command(argv: list[str]) -> int:
    directory, request = _parse_request(argv)
    try:
        result = reserve_locally(directory, request)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        print("project-controller: Local budget ledger is invalid, busy or unavailable.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["status"] in ("reserved", "already_reserved") else 4
