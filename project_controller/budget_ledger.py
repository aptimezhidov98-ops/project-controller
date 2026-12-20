"""One private local ledger of simulated reservations, never actual spending."""

import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

from .local_file import validate_local_path

_FILENAME = "budget-reservations-v1.sqlite3"
MAX_BUDGET_UNITS = 2 ** 63 - 1
_BUDGETS = """CREATE TABLE budgets (
    kind TEXT NOT NULL, project TEXT NOT NULL, label TEXT NOT NULL,
    initial INTEGER NOT NULL CHECK (initial >= 0),
    remaining INTEGER NOT NULL CHECK (remaining >= 0 AND remaining <= initial),
    PRIMARY KEY (kind, project, label)
)"""
_RESERVATIONS = """CREATE TABLE reservations (
    project TEXT NOT NULL, task TEXT NOT NULL, attempt TEXT NOT NULL,
    period TEXT NOT NULL, units INTEGER NOT NULL CHECK (units >= 0),
    PRIMARY KEY (project, task, attempt)
)"""
_SCHEMA = {_BUDGETS, _RESERVATIONS}
Scope = Literal["task", "project", "period"]


class ReserveReport(TypedDict):
    schema_version: int
    accounting: str
    authorization: str
    status: str
    reason: str
    blocked_scopes: list[Scope]
    remaining: dict[Scope, int] | None


@dataclass(frozen=True)
class Budget:
    kind: Scope
    project: str
    label: str
    initial: int

    @property
    def key(self) -> tuple[Scope, str, str]:
        return self.kind, self.project, self.label


@dataclass(frozen=True)
class Reservation:
    project: str
    task: str
    period: str
    attempt: str
    units: int
    budgets: tuple[Budget, ...]

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.project, self.task, self.attempt


def _plain(info: os.stat_result) -> bool:
    return not bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _guard_file(path: Path, *, forbidden: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if forbidden or not _plain(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Unsafe ledger or sidecar.")


def _ledger_path(directory: str) -> Path:
    validate_local_path(directory)
    source = Path(directory)
    info = source.lstat()
    if (not directory or not stat.S_ISDIR(info.st_mode) or not _plain(info)
            or (os.name == "posix" and info.st_mode & 0o022)):
        raise ValueError("Expected an existing private local directory.")
    path = source.resolve(strict=True) / _FILENAME
    validate_local_path(str(path))
    for suffix in ("", "-journal", "-wal", "-shm"):
        _guard_file(path.with_name(path.name + suffix), forbidden=suffix in ("-wal", "-shm"))
    return path


def _ensure_schema(db: sqlite3.Connection) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    # Include views/triggers/explicit indexes so an unexpected schema fails closed.
    definitions = db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
    if version == 0 and not definitions:
        db.execute(_BUDGETS)
        db.execute(_RESERVATIONS)
        db.execute("PRAGMA user_version=1")
    elif (version != 1 or len(definitions) != len(_SCHEMA)
          or {sql for (sql,) in definitions} != _SCHEMA):
        raise ValueError("Unknown budget ledger schema.")


def _report(status: str, reason: str, *, blocked: list[Scope] | None = None,
            remaining: dict[Scope, int] | None = None) -> ReserveReport:
    return {"schema_version": 1, "accounting": "simulation_only", "authorization": "not_evaluated",
            "status": status, "reason": reason, "blocked_scopes": blocked or [], "remaining": remaining}


def _balances(db: sqlite3.Connection, request: Reservation, replay: bool) -> dict[Scope, int] | None:
    remaining: dict[Scope, int] = {}
    for budget in request.budgets:
        record = db.execute("SELECT initial, remaining FROM budgets WHERE kind=? AND project=? AND label=?",
                            budget.key).fetchone()
        if record is None:
            if replay:
                raise ValueError("The recorded reservation has incomplete budget state.")
            remaining[budget.kind] = budget.initial
            continue
        initial, left = record
        if type(initial) is not int or type(left) is not int or not 0 <= left <= initial <= MAX_BUDGET_UNITS:
            raise ValueError("Invalid budget amounts in ledger.")
        if initial != budget.initial:
            return None
        remaining[budget.kind] = left
    return remaining


def _persist(db: sqlite3.Connection, request: Reservation, balances: dict[Scope, int]) -> None:
    db.executemany("""INSERT INTO budgets VALUES (?,?,?,?,?)
                      ON CONFLICT(kind,project,label) DO UPDATE SET remaining=excluded.remaining""",
                   [(*budget.key, budget.initial, balances[budget.kind]) for budget in request.budgets])
    db.execute("INSERT INTO reservations VALUES (?,?,?,?,?)", (*request.identity, request.period, request.units))


def _reserve(db: sqlite3.Connection, request: Reservation) -> ReserveReport:
    previous = db.execute("SELECT period, units FROM reservations WHERE project=? AND task=? AND attempt=?",
                          request.identity).fetchone()
    if previous is not None and previous != (request.period, request.units):
        return _report("conflict", "attempt_conflict")
    balances = _balances(db, request, previous is not None)
    if balances is None:
        return _report("conflict", "limit_conflict")
    if previous is not None:
        return _report("already_reserved", "exact_attempt_replay", remaining=balances)
    blocked = [kind for kind, left in balances.items() if request.units > left]
    if blocked:
        return _report("insufficient", "insufficient_balance", blocked=blocked, remaining=balances)
    after = {kind: left - request.units for kind, left in balances.items()}
    _persist(db, request, after)
    return _report("reserved", "recorded_simulated_reservation", remaining=after)


def reserve_locally(directory: str, request: Reservation) -> ReserveReport:
    """Compare and update the three balances in one bounded write transaction."""
    path = _ledger_path(directory)
    initial = {budget.kind: budget.initial for budget in request.budgets}
    blocked = [budget.kind for budget in request.budgets if request.units > budget.initial]
    if blocked and not path.exists():
        return _report("insufficient", "insufficient_balance", blocked=blocked, remaining=initial)
    with closing(sqlite3.connect(path, timeout=2, isolation_level=None)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ValueError("Unsupported budget ledger journal mode.")
        db.execute("BEGIN IMMEDIATE")
        _ensure_schema(db)
        result = _reserve(db, request)
        if result["status"] == "reserved":
            db.commit()
        else:
            db.rollback()
        return result
