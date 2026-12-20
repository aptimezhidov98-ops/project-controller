"""One private local ledger of simulated reservations, never actual spending."""

import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

from .claim import inspect_private_claim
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
_BINDINGS = """CREATE TABLE claim_bindings (
    project TEXT NOT NULL, task TEXT NOT NULL, attempt TEXT NOT NULL,
    revision TEXT NOT NULL, registry TEXT NOT NULL, registry_id TEXT NOT NULL,
    returned INTEGER NOT NULL CHECK (returned IN (0, 1)),
    PRIMARY KEY (project, task, attempt)
)"""
_SCHEMA = {_BUDGETS, _RESERVATIONS}
_BOUND_SCHEMA = _SCHEMA | {_BINDINGS}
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


@dataclass(frozen=True)
class ClaimBinding:
    directory: str
    revision: str

    def inspect(self, request: Reservation) -> tuple[str, str, str]:
        return inspect_private_claim(self.directory, request.task, self.revision, request.attempt)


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


def _ensure_schema(db: sqlite3.Connection, *, bind: bool) -> int:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    # Include views/triggers/explicit indexes so an unexpected schema fails closed.
    definitions = db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
    if version == 0 and not definitions:
        db.execute(_BUDGETS)
        db.execute(_RESERVATIONS)
        db.execute("PRAGMA user_version=1")
        version = 1
    elif version not in (1, 2) or not _matches_schema(definitions, version):
        raise ValueError("Unknown budget ledger schema.")
    if version == 1 and bind:
        db.execute(_BINDINGS)
        db.execute("PRAGMA user_version=2")
        return 2
    return version


def _matches_schema(definitions: list[tuple[str]], version: int) -> bool:
    expected = _SCHEMA if version == 1 else _BOUND_SCHEMA
    return len(definitions) == len(expected) and {sql for (sql,) in definitions} == expected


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


def _previous(db: sqlite3.Connection, request: Reservation) -> tuple[str, int] | None:
    row = db.execute("SELECT period, units FROM reservations WHERE project=? AND task=? AND attempt=?",
                     request.identity).fetchone()
    if row is None:
        return None
    period, units = row
    if not isinstance(period, str) or type(units) is not int or not 0 <= units <= MAX_BUDGET_UNITS:
        raise ValueError("Invalid recorded reservation.")
    return period, units


def _saved_binding(db: sqlite3.Connection, request: Reservation, version: int) -> tuple[str, str, str, int] | None:
    if version == 1:
        return None
    row = db.execute("SELECT revision, registry, registry_id, returned FROM claim_bindings "
                     "WHERE project=? AND task=? AND attempt=?", request.identity).fetchone()
    if row is None:
        return None
    revision, registry, registry_id, returned = row
    if not all(isinstance(value, str) and value for value in (revision, registry, registry_id)):
        raise ValueError("Invalid stored claim binding.")
    if type(returned) is not int or returned not in (0, 1):
        raise ValueError("Invalid return state.")
    return revision, registry, registry_id, returned


def _registry_matches(db: sqlite3.Connection, request: Reservation, path: str, identity: str) -> bool:
    existing = db.execute("SELECT 1 FROM claim_bindings WHERE "
                          "(project=? AND (registry!=? OR registry_id!=?)) OR "
                          "(project!=? AND (registry=? OR registry_id=?)) LIMIT 1",
                          (request.project, path, identity, request.project, path, identity)).fetchone()
    return existing is None


def _verify_binding(db: sqlite3.Connection, request: Reservation, binding: ClaimBinding,
                    saved: tuple[str, str, str, int] | None, *, returning: bool
                    ) -> tuple[ReserveReport | None, tuple[str, str, str]]:
    path, identity, state = binding.inspect(request)
    exact = (binding.revision, path, identity)
    if saved is not None and saved[:3] != exact:
        return _report("conflict", "reservation_binding_conflict"), exact
    expected = "closed" if returning else "active"
    if state != expected:
        return _report("conflict", f"claim_not_{expected}"), exact
    if not _registry_matches(db, request, path, identity):
        return _report("conflict", "registry_binding_conflict"), exact
    return None, exact


def _new_or_replayed(db: sqlite3.Connection, request: Reservation, *, replay: bool,
                     exact: tuple[str, str, str] | None) -> ReserveReport:
    balances = _balances(db, request, replay)
    if balances is None:
        return _report("conflict", "limit_conflict")
    if replay:
        return _report("already_reserved", "exact_attempt_replay", remaining=balances)
    blocked = [kind for kind, left in balances.items() if request.units > left]
    if blocked:
        return _report("insufficient", "insufficient_balance", blocked=blocked, remaining=balances)
    after = {kind: left - request.units for kind, left in balances.items()}
    _persist(db, request, after)
    if exact is not None:
        db.execute("INSERT INTO claim_bindings VALUES (?,?,?,?,?,?,0)", (*request.identity, *exact))
    return _report("reserved", "recorded_simulated_reservation", remaining=after)


def _return_credit(db: sqlite3.Connection, request: Reservation, units: int, *, returned: bool) -> ReserveReport:
    balances = _balances(db, request, True)
    if balances is None:
        return _report("conflict", "limit_conflict")
    if returned:
        return _report("already_returned", "exact_return_replay", remaining=balances)
    after = {kind: left + units for kind, left in balances.items()}
    if any(after[budget.kind] > budget.initial for budget in request.budgets):
        raise ValueError("Budget return would exceed its original limit.")
    db.executemany("UPDATE budgets SET remaining=? WHERE kind=? AND project=? AND label=?",
                   [(after[budget.kind], *budget.key) for budget in request.budgets])
    db.execute("UPDATE claim_bindings SET returned=1 WHERE project=? AND task=? AND attempt=?", request.identity)
    return _report("returned", "recorded_simulated_return", remaining=after)


def _apply_request(db: sqlite3.Connection, request: Reservation, binding: ClaimBinding | None, *,
                   returning: bool, version: int) -> ReserveReport:
    previous = _previous(db, request)
    saved = _saved_binding(db, request, version)
    if saved is not None and previous is None:
        raise ValueError("Claim binding has no reservation.")
    if previous is not None and previous != (request.period, request.units):
        return _report("conflict", "attempt_conflict")
    if (previous is not None and (saved is None) != (binding is None)) or (returning and saved is None):
        return _report("conflict", "reservation_binding_conflict")
    if not returning and saved is not None and saved[3]:
        return _report("conflict", "reservation_returned")
    exact = None
    if binding is not None:
        failure, exact = _verify_binding(db, request, binding, saved, returning=returning)
        if failure is not None:
            return failure
    if returning and previous is not None and saved is not None:
        return _return_credit(db, request, previous[1], returned=bool(saved[3]))
    return _new_or_replayed(db, request, replay=previous is not None, exact=exact)


def reserve_locally(directory: str, request: Reservation, *, binding: ClaimBinding | None = None,
                    returning: bool = False) -> ReserveReport:
    """Compare and update the three balances in one bounded write transaction."""
    if returning and binding is None:
        raise ValueError("Manual return requires an exact claim binding.")
    path = _ledger_path(directory)
    if not path.exists():
        if returning:
            return _report("conflict", "reservation_binding_conflict")
        if binding is not None and binding.inspect(request)[2] != "active":
            return _report("conflict", "claim_not_active")
        initial = {budget.kind: budget.initial for budget in request.budgets}
        blocked = [budget.kind for budget in request.budgets if request.units > budget.initial]
        if blocked:
            return _report("insufficient", "insufficient_balance", blocked=blocked, remaining=initial)
    location = path.as_uri() + "?mode=rw" if returning else path
    with closing(sqlite3.connect(location, uri=returning, timeout=2, isolation_level=None)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ValueError("Unsupported budget ledger journal mode.")
        db.execute("BEGIN IMMEDIATE")
        version = _ensure_schema(db, bind=binding is not None and not returning)
        result = _apply_request(db, request, binding, returning=returning, version=version)
        if result["status"] in ("reserved", "returned"):
            db.commit()
        else:
            db.rollback()
        return result
