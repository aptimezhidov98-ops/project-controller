"""Quiescent cross-store recovery rehearsal on freshly generated synthetic data.

No production paths, migration, external executors, automatic repinning or
claim that copying these files restores active authority.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event
from time import monotonic
from uuid import uuid4

_EXAMPLES = Path(__file__).resolve().parent
if __package__ in (None, ""):
    sys.path.insert(0, str(_EXAMPLES.parent))
# The existing standalone coordinator example imports its sibling by name.
sys.path.insert(0, str(_EXAMPLES))

from rehearse_coordinator_restart import Fixture as Coordinator  # noqa: E402
from rehearse_offline_coordinator import Ticket  # noqa: E402

import project_controller  # noqa: E402
from examples.rehearse_workspace_backup import read_snapshot  # noqa: E402
from project_controller import workspace_map  # noqa: E402
from project_controller.claim import inspect_private_claim  # noqa: E402
from project_controller.dependency_receipt import ReceiptUnconfirmed  # noqa: E402
from project_controller.dispatch import inspect_dispatch  # noqa: E402
from project_controller.git_change_inventory import _environment, _find_git  # noqa: E402
from project_controller.workspace_store import Project, WorkspaceStore  # noqa: E402

_CODE = Path(project_controller.__file__).resolve().parent.parent
_RECEIVER = "coordinator/fake.sqlite3"
_LEDGER = "budget/budget-reservations-v1.sqlite3"
# These deliberately small bounds apply only to generated example data.
_MAX_ENTRIES = 256
_MAX_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class Entry:
    path: str
    size: int
    sha256: str | None  # None denotes a directory, including empty directories.


@dataclass(frozen=True)
class RecoveryFixture:
    source: Path
    project: Project
    ticket: Ticket
    initial: dict


def _command(command: list[str], *, expected: int) -> dict:
    result = subprocess.run(command, cwd=_CODE, capture_output=True, check=False,
                            encoding="utf-8", timeout=30)
    if result.returncode != expected:
        raise ValueError(f"Synthetic command returned {result.returncode}: {result.stderr}")
    if expected == 1:
        return {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
    if result.stderr:
        raise ValueError(result.stderr)
    return json.loads(result.stdout)


def _cli(*args, expected=0) -> dict:
    return _command([sys.executable, "-B", "-m", "project_controller", *map(str, args)], expected=expected)


def _coordinator(source: Path, *args, expected=0) -> dict:
    # Only ever operate on the original synthetic fixture. Its existing budget
    # configuration contains absolute original paths, which must not be repinned.
    return _command([sys.executable, "-B", str(_CODE / "examples/rehearse_coordinator_restart.py"),
                     "--directory", str(source / "coordinator"), *map(str, args)], expected=expected)


def _git(project: Path, *args: str) -> str:
    # Reuse the project's trusted local Git selection/environment. Inherited
    # GIT_DIR, external config/template and hooks must never redirect writes
    # outside the freshly created synthetic fixture or run an external action.
    executable = _find_git(project.parent)
    if Path(executable).is_relative_to(_CODE):
        raise ValueError("An installed Git executable outside the application source is required.")
    command = [executable, "--no-pager", "-c", "protocol.allow=never", "-c", "core.fsmonitor=false",
               "-c", f"core.hooksPath={os.devnull}", *args]
    return subprocess.check_output(command, cwd=project, env=_environment(), stdin=subprocess.DEVNULL,
                                   timeout=15, encoding="utf-8").strip()


def seed(root: Path) -> RecoveryFixture:
    root = root.resolve(strict=True)
    if any(root.iterdir()):
        raise ValueError("Use a new private synthetic rehearsal directory.")
    source, repo = root / "original", root / "project"
    source.mkdir(mode=0o700)
    repo.mkdir(mode=0o700)
    _git(repo, "init", "-q", "--template=")
    _git(repo, "config", "user.name", "Recovery fixture")
    _git(repo, "config", "user.email", "fixture@example.test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "core.py").write_bytes(b"def calculate():\n    return 1\n\ndef caller():\n    return calculate()\n")
    _git(repo, "add", "core.py")
    _git(repo, "commit", "--no-gpg-sign", "-qm", "Synthetic recovery input")
    store = WorkspaceStore(source / "workspace")
    project = store.add_project(str(repo))
    cid = str(uuid4())
    for index in range(3):
        store.save_draft(project.id, cid, str(uuid4()), f"Поручение {index} 🐈\nЧерновик", new_conversation=index == 0)
    scope = workspace_map.MapScope(project, source / "workspace", "compact")
    for _ in workspace_map.run_map(scope, policy=workspace_map.POLICY, byte_budget=1 << 20,
                                   cancel=Event(), resume=False):
        pass
    if not workspace_map.inspect_map(scope, Event()).graph:
        raise ValueError("No accepted synthetic map was produced.")
    for name in ("coordinator", "budget", "checkpoint"):
        (source / name).mkdir(mode=0o700)
    _cli("budget-checkpoint", "init", "--state-dir", source / "budget", "--checkpoint-dir", source / "checkpoint")
    _coordinator(source, "init", "--budget-dir", source / "budget", "--budget-project", "rehearsal",
                 "--budget-checkpoint-dir", source / "checkpoint")
    lost = _coordinator(source, "submit", "A", "--lose-reply", expected=4)
    if (lost["status"], lost["reason"], lost["submissions"], lost["authorization"]) != (
            "unknown", "reply_lost", 1, "not_evaluated"):
        raise ValueError("The fixture did not reach a lost acknowledgement.")
    blocked = _coordinator(source, "submit", "B", expected=3)
    if blocked["status"] != "blocked" or blocked["submissions"] != 0:
        raise ValueError("The dependent chain was not blocked.")
    ticket = Ticket(lost["task"], lost["revision"], lost["attempt"])
    return RecoveryFixture(source, project, ticket, lost)


def capture(root: Path, *, omit_receiver: bool = False) -> tuple[Entry, ...]:
    """Independent exact inventory, for closed synthetic stores only."""
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Missing synthetic bundle directory.")
    entries: list[Entry] = []
    total = 0
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        if omit_receiver and rel == _RECEIVER:
            continue
        info = path.lstat()
        if len(entries) >= _MAX_ENTRIES or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Invalid bounded synthetic inventory.")
        if stat.S_ISDIR(info.st_mode):
            entries.append(Entry(rel, 0, None))
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES - total
                or rel.endswith(("-journal", "-wal", "-shm"))):
            raise ValueError("Expected closed, ordinary synthetic files.")
        with path.open("rb") as stream:
            data = stream.read(info.st_size + 1)
        # Reading may update atime; compare stable identity and content stamp.
        after = path.lstat()
        if len(data) != info.st_size or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
            raise ValueError("Synthetic file changed during capture.")
        total += len(data)
        entries.append(Entry(rel, len(data), hashlib.sha256(data).hexdigest()))
    return tuple(sorted(entries, key=lambda entry: entry.path))


def copy_bundle(source: Path, destination: Path, expected: tuple[Entry, ...], *, omit_receiver: bool = False) -> None:
    """Publish a new isolated directory, never overwrite a previous copy."""
    if destination.exists() or destination.is_symlink() or capture(source, omit_receiver=omit_receiver) != expected:
        raise ValueError("Prior snapshot or destination is unconfirmed.")
    def ignore(directory: str, names: list[str]) -> list[str]:
        return ["fake.sqlite3"] if omit_receiver and Path(directory) == source / "coordinator" else []
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staged = Path(temp) / "snapshot"
        shutil.copytree(source, staged, ignore=ignore)
        if (capture(staged) != expected or capture(source, omit_receiver=omit_receiver) != expected
                or destination.exists() or destination.is_symlink()):
            raise ValueError("The staged bundle is not the previously verified snapshot.")
        # Private quiescent fixture, not a concurrent or power-loss-safe multi-store transaction.
        os.rename(staged, destination)
    if capture(destination) != expected:
        raise ValueError("Publication of the synthetic copy is unconfirmed.")


def _rows(path: Path, *queries: str) -> list:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Invalid synthetic SQLite evidence.")
        return [[list(row) for row in db.execute(query)] for query in queries]


def _budget_args(root: Path, claims: Path, ticket: Ticket) -> tuple:
    return ("budget-reserve", "--state-dir", root / "budget", "--checkpoint-dir", root / "checkpoint",
            "--project", "rehearsal", "--task", ticket.task, "--period", "rehearsal", "--attempt", ticket.attempt,
            "--units", 45, "--task-limit", 70, "--project-limit", 70, "--period-limit", 70,
            "--claim-state-dir", claims, "--input-revision", ticket.revision)


def _observe_map(root: Path, project: Project) -> dict:
    scope = workspace_map.MapScope(project, root / "workspace", "compact")
    try:
        graph = workspace_map.inspect_map(scope, Event()).graph
    except ReceiptUnconfirmed:
        return {"status": "unconfirmed_receipt"}
    if graph is None:
        raise ValueError("Expected the synthetic map receipt.")
    return {"current": graph.current, "pin": asdict(graph.pin)}


def observe(root: Path, project: Project, ticket: Ticket) -> dict:
    """Read exact historical content; exercise the existing guards at relocation."""
    workspace = read_snapshot(root / "workspace")
    coordinator = root / "coordinator"
    plan = _cli("plan", "--file", coordinator / "plan.json")
    plan_pin, attempts, facts = _rows(coordinator / "coordinator.sqlite3", "SELECT sha FROM pin WHERE id=1",
                                    "SELECT task,revision,attempt,state,generation FROM attempts ORDER BY task",
                                    "SELECT task,revision,attempt,event,source,digest FROM facts ORDER BY task,event")
    if plan_pin != [[hashlib.sha256((coordinator / "plan.json").read_bytes()).hexdigest()]]:
        raise ValueError("The plan bytes do not match the recorded pin.")
    if len(attempts) != 1 or tuple(attempts[0][:3]) != ticket:
        raise ValueError("The outstanding synthetic attempt does not match.")
    balances, reservations, binding = _rows(root / _LEDGER, "SELECT initial,remaining FROM budgets WHERE kind='period'",
                                           "SELECT project,task,attempt,period,units FROM reservations ORDER BY task",
                                           "SELECT revision,registry,registry_id,returned FROM claim_bindings ORDER BY task")
    registry, identity, state = inspect_private_claim(str(coordinator / "claims"), *ticket)
    checkpoint = _cli("budget-checkpoint", "status", "--state-dir", root / "budget", "--checkpoint-dir", root / "checkpoint",
                      expected=0 if binding[0][1:3] == [registry, identity] else 4)
    reserve = None
    if checkpoint["status"] == "unconfirmed":
        reserve = _cli(*_budget_args(root, coordinator / "claims", ticket), expected=1)
    return {"workspace": asdict(workspace), "plan": plan, "balance": balances, "reservations": reservations,
            "stored_binding": binding, "claim_registry": [registry, identity], "claim_state": state,
            "attempt": attempts[0][3:], "facts": facts, "checkpoint": checkpoint, "reserve": reserve,
            "map": _observe_map(root, project)}


def reject_relocated_claim(fixture: RecoveryFixture, copied: Path) -> dict:
    # Even the original protected ledger cannot reuse an exact reservation
    # using the different physical claim registry in the isolated copy.
    return _cli(*_budget_args(fixture.source, copied / "coordinator" / "claims", fixture.ticket), expected=4)


def accept_independent(fixture: RecoveryFixture) -> dict:
    # The independent task remains affordable in the original fixture despite
    # A's lost acknowledgement; accepting D here is only a local fake registration.
    return _coordinator(fixture.source, "submit", "D")


def complete(fixture: RecoveryFixture) -> dict:
    return _coordinator(fixture.source, "complete", "A")


def receiver_rows(fixture: RecoveryFixture) -> list:
    return _rows(fixture.source / _RECEIVER, "SELECT * FROM submissions ORDER BY rowid",
                 "SELECT * FROM receipts ORDER BY rowid")


def reconcile(fixture: RecoveryFixture, observed: dict) -> dict:
    # Consult the independent *live* synthetic receiver, using the generation
    # recorded in the verified old journal; no copied receiver or resend.
    ticket = fixture.ticket
    evidence, reason, empty = Coordinator(fixture.source / "coordinator").observe_receiver(ticket, observed["attempt"][1])
    target = {"task_id": ticket.task, "input_revision": ticket.revision, "attempt_id": ticket.attempt}
    rows = []
    if not empty and reason == "receipt_confirmed":
        for phase, digest in evidence.items():
            row = {**target, "event_id": f"receiver-{phase}", "kind": phase}
            if digest is not None:
                row["result_sha256"] = digest
            rows.append(row)
    return inspect_dispatch({"schema_version": 1, "target": target, "observations": rows})


def main() -> None:
    if len(sys.argv) != 1:
        raise SystemExit("The synthetic rehearsal takes no workspace arguments.")
    started = monotonic()
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        fixture = seed(root)
        pin = capture(fixture.source, omit_receiver=True)
        before = observe(fixture.source, fixture.project, fixture.ticket)
        backup, restored = root / "backup", root / "restored"
        # Independently expected scenario, before publishing any snapshot.
        expected_stages = {"A": "assigned", "B": "blocked", "C": "blocked", "D": "assigned"}
        if ({row["id"]: row["stage"] for row in before["plan"]["tasks"]} != expected_stages
                or before["balance"] != [[70, 25]] or before["reservations"] != [["rehearsal", "A", "A-1", "rehearsal", 45]]
                or before["attempt"][0] != "dispatch_started" or before["claim_state"] != "active"
                or before["checkpoint"]["status"] != "committed" or before["map"].get("current") is not True
                or reconcile(fixture, before)["status"] != "accepted"):
            raise ValueError("The known synthetic snapshot was not reached.")
        copy_started = monotonic()
        copy_bundle(fixture.source, backup, pin, omit_receiver=True)
        independent = accept_independent(fixture)
        if independent["status"] != "accepted" or independent["submissions"] != 1:
            raise ValueError("An unrelated affordable synthetic task was blocked.")
        complete(fixture)
        live = capture(fixture.source)
        live_receiver = receiver_rows(fixture)
        live_balance, = _rows(fixture.source / _LEDGER, "SELECT initial,remaining FROM budgets WHERE kind='period'")
        copy_bundle(backup, restored, pin)
        copied = observe(restored, fixture.project, fixture.ticket)
        result = reconcile(fixture, copied)
        historical_fields = ("workspace", "plan", "balance", "reservations", "stored_binding", "attempt", "facts", "claim_state")
        if (any(copied[field] != before[field] for field in historical_fields)
                or copied["claim_registry"] == before["claim_registry"] or copied["reserve"]["stdout"] != ""
                or copied["checkpoint"]["status"] != "unconfirmed" or copied["map"] != {"status": "unconfirmed_receipt"}
                or reject_relocated_claim(fixture, restored)["reason"] != "reservation_binding_conflict"
                or result["status"] != "result_received" or capture(fixture.source) != live
                or live_balance != [[70, 5]] or [len(rows) for rows in live_receiver] != [2, 5]
                or receiver_rows(fixture) != live_receiver
                or capture(restored) != pin or capture(backup) != pin):
            raise ValueError("Synthetic cross-storage recovery was not confirmed.")
        print(json.dumps({"status": "verified_synthetic_snapshot", "files": sum(e.sha256 is not None for e in pin),
                          "bytes": sum(e.size for e in pin), "period_remaining": copied["balance"],
                          "live_remaining": live_balance, "live_receiver_registrations": len(live_receiver[0]), "reconciled": result,
                          "active_admission": "refused_after_relocation", "copy_restore_observe_seconds": round(monotonic()-copy_started, 6),
                          "total_seconds": round(monotonic()-started, 6)}, ensure_ascii=True))


if __name__ == "__main__":
    main()
