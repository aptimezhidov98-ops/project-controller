"""One private local ledger of simulated reservations, never actual spending."""

import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

from .claim import ClaimObservation, locked_private_claim
from .claim_worktree import Worktree
from .local_file import validate_local_path

_FILENAME = "budget-reservations-v1.sqlite3"
_LEDGER_BUSY_TIMEOUT = 2.0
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
_GUARDED_BINDINGS = """CREATE TABLE guarded_bindings (
    project TEXT NOT NULL, task TEXT NOT NULL, attempt TEXT NOT NULL,
    root_path TEXT NOT NULL, root_id TEXT NOT NULL,
    metadata_path TEXT NOT NULL, metadata_id TEXT NOT NULL,
    PRIMARY KEY (project, task, attempt)
)"""
_SCHEMA = {_BUDGETS, _RESERVATIONS}
_BOUND_SCHEMA = _SCHEMA | {_BINDINGS}
_SCHEMAS = {1: _SCHEMA, 2: _BOUND_SCHEMA, 3: _BOUND_SCHEMA | {_GUARDED_BINDINGS}}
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


def scoped_budgets(project: str, task: str, period: str, limits: tuple[int, int, int]) -> tuple[Budget, Budget, Budget]:
    task_limit, project_limit, period_limit = limits
    return (Budget("task", project, task, task_limit), Budget("project", project, "", project_limit),
            Budget("period", "", period, period_limit))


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

    worktree: str | None = None


def _plain(info: os.stat_result) -> bool:
    return not bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _guard_file(ledger: Path, suffix: str) -> None:
    path = ledger.with_name(ledger.name + suffix)
    try:
        info = path.lstat()
        if suffix == "-journal" and info.st_nlink == 0 and stat.S_ISREG(info.st_mode) and _plain(info):
            # SQLite may have just unlinked its regular DELETE-mode journal. Confirm
            # disappearance once; any entry still present must satisfy the same checks.
            info = path.lstat()
    except FileNotFoundError:
        return
    if suffix in ("-wal", "-shm") or not _plain(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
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
        _guard_file(path, suffix)
    return path


def _schema_version(db: sqlite3.Connection) -> int:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    # Include views/triggers/explicit indexes so an unexpected schema fails closed.
    definitions = db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
    if version == 0 and not definitions:
        return 0
    if version not in _SCHEMAS or not _matches_schema(definitions, version):
        raise ValueError("Unknown budget ledger schema.")
    return version


def _ensure_schema(db: sqlite3.Connection, *, bind: bool, guarded: bool) -> int:
    version = _schema_version(db)
    if version == 0:
        db.execute(_BUDGETS)
        db.execute(_RESERVATIONS)
        db.execute("PRAGMA user_version=1")
        version = 1
    if version == 1 and bind:
        db.execute(_BINDINGS)
        db.execute("PRAGMA user_version=2")
        version = 2
    if version == 2 and guarded:
        db.execute(_GUARDED_BINDINGS)
        db.execute("PRAGMA user_version=3")
        version = 3
    return version


def _matches_schema(definitions: list[tuple[str]], version: int) -> bool:
    expected = _SCHEMAS[version]
    return len(definitions) == len(expected) and {sql for (sql,) in definitions} == expected


def _report(status: str, reason: str, *, blocked: list[Scope] | None = None,
            remaining: dict[Scope, int] | None = None) -> ReserveReport:
    return {"schema_version": 1, "accounting": "simulation_only", "authorization": "not_evaluated",
            "status": status, "reason": reason, "blocked_scopes": blocked or [], "remaining": remaining}


def _read_balance(db: sqlite3.Connection, budget: Budget) -> tuple[int, int] | None:
    record = db.execute("SELECT initial, remaining FROM budgets WHERE kind=? AND project=? AND label=?",
                        budget.key).fetchone()
    if record is None:
        return None
    initial, left = record
    if type(initial) is not int or type(left) is not int or not 0 <= left <= initial <= MAX_BUDGET_UNITS:
        raise ValueError("Invalid budget amounts in ledger.")
    return initial, left


@contextmanager
def _read_only_ledger(path: Path) -> Iterator[tuple[sqlite3.Connection, int, os.stat_result]]:
    with path.open("rb") as stream:
        header = stream.read(20)
        info = os.fstat(stream.fileno())
    # Reject WAL before attaching SQLite, so even an archived WAL database
    # without sidecars cannot cause the reader to create shared-memory files.
    if not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
        raise ValueError("Expected an existing rollback-mode SQLite ledger.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=_LEDGER_BUSY_TIMEOUT,
                                 isolation_level=None)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ValueError("Uninitialized or unsupported budget ledger.")
        version = _schema_version(db)
        if version == 0:
            raise ValueError("Uninitialized or unsupported budget ledger.")
        yield db, version, info


def read_budget_rows(directory: str, budgets: tuple[Budget, Budget, Budget]) -> dict[Scope, tuple[int, int] | None]:
    """Observe three existing balances at one instant; do not initialize, migrate or reserve."""
    path = _ledger_path(directory)
    with _read_only_ledger(path) as (db, _, _):
        return {budget.kind: _read_balance(db, budget) for budget in budgets}


def _balances(db: sqlite3.Connection, request: Reservation, replay: bool) -> dict[Scope, int] | None:
    remaining: dict[Scope, int] = {}
    for budget in request.budgets:
        record = _read_balance(db, budget)
        if record is None:
            if replay:
                raise ValueError("The recorded reservation has incomplete budget state.")
            remaining[budget.kind] = budget.initial
            continue
        initial, left = record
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


def _worktree_values(worktree: Worktree | None) -> tuple[str, str, str, str] | None:
    if worktree is None:
        return None
    return worktree["root_path"], worktree["root_id"], worktree["metadata_path"], worktree["metadata_id"]


def _saved_worktree(db: sqlite3.Connection, request: Reservation, version: int) -> tuple[str, str, str, str] | None:
    if version < 3:
        return None
    return db.execute("SELECT root_path, root_id, metadata_path, metadata_id FROM guarded_bindings "
                      "WHERE project=? AND task=? AND attempt=?", request.identity).fetchone()


def _registry_matches(db: sqlite3.Connection, request: Reservation, path: str, identity: str) -> bool:
    existing = db.execute("SELECT 1 FROM claim_bindings WHERE "
                          "(project=? AND (registry!=? OR registry_id!=?)) OR "
                          "(project!=? AND (registry=? OR registry_id=?)) LIMIT 1",
                          (request.project, path, identity, request.project, path, identity)).fetchone()
    return existing is None


def _verify_binding(db: sqlite3.Connection, request: Reservation, binding: ClaimBinding,
                    observed: ClaimObservation, saved: tuple[str, str, str, int] | None, *, returning: bool
                    ) -> tuple[ReserveReport | None, tuple[str, str, str]]:
    path, identity, state = os.path.normcase(str(observed.registry)), observed.registry_id, observed.state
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
                     exact: tuple[str, str, str] | None,
                     worktree: tuple[str, str, str, str] | None) -> ReserveReport:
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
    if worktree is not None:
        db.execute("INSERT INTO guarded_bindings VALUES (?,?,?,?,?,?,?)", (*request.identity, *worktree))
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


def _replay_conflict(request: Reservation, previous: tuple[str, int] | None,
                     saved: tuple[str, str, str, int] | None, bound: bool, returning: bool) -> str | None:
    if saved is not None and previous is None:
        raise ValueError("Claim binding has no reservation.")
    if previous is not None and previous != (request.period, request.units):
        return "attempt_conflict"
    if (previous is not None and (saved is not None) != bound) or (returning and saved is None):
        return "reservation_binding_conflict"
    if not returning and saved is not None and saved[3]:
        return "reservation_returned"
    return None


def _apply_request(db: sqlite3.Connection, request: Reservation, binding: ClaimBinding | None,
                   observed: ClaimObservation | None, *, returning: bool, version: int) -> ReserveReport:
    previous = _previous(db, request)
    saved = _saved_binding(db, request, version)
    worktree = _worktree_values(observed.worktree if observed is not None else None)
    saved_worktree = _saved_worktree(db, request, version)
    if saved_worktree is not None and saved is None:
        raise ValueError("Worktree binding has no claim reservation.")
    if previous is not None and saved_worktree != worktree:
        return _report("conflict", "reservation_binding_conflict")
    conflict = _replay_conflict(request, previous, saved, binding is not None, returning)
    if conflict is not None:
        return _report("conflict", conflict)
    exact = None
    if binding is not None and observed is not None:
        failure, exact = _verify_binding(db, request, binding, observed, saved, returning=returning)
        if failure is not None:
            return failure
    if returning and previous is not None and saved is not None:
        return _return_credit(db, request, previous[1], returned=bool(saved[3]))
    return _new_or_replayed(db, request, replay=previous is not None, exact=exact, worktree=worktree)


def _confirm_existing(db: sqlite3.Connection, request: Reservation, binding: ClaimBinding,
                      observed: ClaimObservation, version: int) -> None:
    if version < 2:
        raise ValueError("Existing claim-bound reservation required.")
    previous = _previous(db, request)
    saved = _saved_binding(db, request, version)
    if previous is None or saved is None or _replay_conflict(request, previous, saved, True, False) is not None:
        raise ValueError("Existing exact unreturned reservation required.")
    if _saved_worktree(db, request, version) != _worktree_values(observed.worktree):
        raise ValueError("Existing reservation worktree does not match.")
    failure, _ = _verify_binding(db, request, binding, observed, saved, returning=False)
    if failure is not None:
        raise ValueError("Existing reservation claim does not match.")
    balances = _balances(db, request, True)
    if balances is None or any(balances[budget.kind] > budget.initial - request.units for budget in request.budgets):
        raise ValueError("Existing reservation is not covered by observed balances.")


@contextmanager
def locked_existing_reservation(directory: str, request: Reservation, binding: ClaimBinding
                                ) -> Iterator[Callable[[], os.stat_result]]:
    """Hold claim and read-only ledger snapshot through a local consumer's commit.

    The consumer calls the yielded physical-identity check immediately before
    committing. This is not a new reservation or a proof of global budget history.
    """
    path = _ledger_path(directory)
    directory_info = path.parent.stat()
    file_info = path.lstat()
    if not directory_info.st_ino or not file_info.st_ino:
        raise ValueError("Budget ledger identity is unavailable.")
    with (locked_private_claim(binding.directory, request.task, binding.revision, request.attempt,
                               timeout=_LEDGER_BUSY_TIMEOUT, worktree=binding.worktree) as observed,
          _read_only_ledger(path) as (db, version, opened)):
        if not os.path.samestat(file_info, opened):
            raise ValueError("Budget ledger changed while opening.")
        _confirm_existing(db, request, binding, observed, version)

        def confirm() -> os.stat_result:
            observed.ensure_current(binding.directory, binding.worktree)
            if (_ledger_path(directory) != path or not os.path.samestat(directory_info, path.parent.stat())
                    or not os.path.samestat(file_info, path.lstat())):
                raise ValueError("Budget ledger identity changed.")
            return file_info

        confirm()
        yield confirm


def reserve_locally(directory: str, request: Reservation, *, binding: ClaimBinding | None = None,
                    returning: bool = False) -> ReserveReport:
    """Compare and update the three balances in one bounded write transaction."""
    if returning and binding is None:
        raise ValueError("Manual return requires an exact claim binding.")
    path = _ledger_path(directory)
    if returning and not path.exists():
        return _report("conflict", "reservation_binding_conflict")
    lock = (nullcontext(None) if binding is None else
            locked_private_claim(binding.directory, request.task, binding.revision, request.attempt,
                                 timeout=_LEDGER_BUSY_TIMEOUT, worktree=binding.worktree))
    # Global order: claim registry, then budget SQLite. No path takes the reverse order.
    # This lock can cover a budget transaction; use its bounded wait, not the
    # shorter default of a standalone registry update.
    with lock as observed:
        return _reserve(path, request, binding, observed, returning=returning)


def _reserve(path: Path, request: Reservation, binding: ClaimBinding | None,
             observed: ClaimObservation | None, *, returning: bool) -> ReserveReport:
    if not path.exists():
        if returning:
            return _report("conflict", "reservation_binding_conflict")
        if observed is not None and observed.state != "active":
            return _report("conflict", "claim_not_active")
        initial = {budget.kind: budget.initial for budget in request.budgets}
        blocked = [budget.kind for budget in request.budgets if request.units > budget.initial]
        if blocked:
            return _report("insufficient", "insufficient_balance", blocked=blocked, remaining=initial)
    location = path.as_uri() + "?mode=rw" if returning else path
    with closing(sqlite3.connect(location, uri=returning, timeout=_LEDGER_BUSY_TIMEOUT,
                                 isolation_level=None)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ValueError("Unsupported budget ledger journal mode.")
        db.execute("BEGIN IMMEDIATE")
        bind = binding is not None and not returning
        guarded = bool(bind and observed is not None and observed.worktree is not None)
        version = _ensure_schema(db, bind=bind, guarded=guarded)
        result = _apply_request(db, request, binding, observed, returning=returning, version=version)
        if binding is not None and observed is not None:
            observed.ensure_current(binding.directory, binding.worktree)
        if result["status"] in ("reserved", "returned"):
            db.commit()
        else:
            db.rollback()
        return result
