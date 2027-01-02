"""Restart rehearsal for a single private local fixture, not a provider adapter."""

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from subprocess import TimeoutExpired
from uuid import uuid4

from rehearse_offline_coordinator import _FILE, _TREE, Ticket, _local, _sha, _task

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from project_controller.budget_ledger import (  # noqa: E402
    ClaimBinding,
    Reservation,
    locked_existing_reservation,
    scoped_budgets,
)

_TASKS = ("A", "B", "C", "D")
_DEPS = {"B": ("A",), "C": ("A", "B")}
_PHASES = ("sent", "accepted", "result_received")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BUDGET_UNITS = {"A": 45, "B": 20, "C": 5, "D": 20}
SIMULATION_BUDGET_LIMIT = 70

_UNKNOWN, _BLOCKED, _INTERRUPTED = 4, 3, 75
_ATTEMPTS = """CREATE TABLE IF NOT EXISTS attempts (
    task TEXT NOT NULL, revision TEXT NOT NULL, attempt TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('prepared', 'budget_blocked', 'budget_reserved', 'ready',
                                       'dispatch_started', 'unknown', 'accepted')),
    generation TEXT NOT NULL,
    PRIMARY KEY (task, revision, attempt)
)"""
_TICKET = "task=? AND revision=? AND attempt=?"
_DISPATCH_FLAGS = ("--interrupt-after-intent", "--interrupt-after-claim", "--interrupt-after-budget",
                   "--interrupt-after-ready", "--interrupt-before-fake", "--interrupt-after-accept", "--lose-reply")


def simulation_units(task: str) -> int:
    """Cost assigned to this task in the fixed rehearsal, not a provider estimate."""
    return _BUDGET_UNITS[task]


class PlanPinMismatch(ValueError):
    """The expected plan digest and the observed bytes no longer agree."""


@contextmanager
def _db(path, *, create=False):
    mode = "rwc" if create else "rw"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=5)) as connection, connection:
        yield connection


def _budget_identity_proof(pin, info):
    return _sha(f"{pin}:{info.st_dev}:{info.st_ino}".encode("ascii"))


def _directory_identity(root):
    observed = root.stat()
    if not observed.st_ino or not root.is_dir():
        raise ValueError("Budget directory identity is unavailable.")
    return [observed.st_dev, observed.st_ino]


class Fixture:
    """One trusted, manually edited plan; only the submit/read processes compete."""

    def __init__(self, directory):
        self.directory = directory
        self.plan = directory / "plan.json"
        self.state = directory / "claims"
        self.policy = directory / "policy.json"
        self.original = directory / "original.py"
        self.budget_config = directory / "budget-fixture.json"
        self.ledger = directory / "coordinator.sqlite3"
        self.fake = directory / "fake.sqlite3"

    def candidate(self, task):
        return self.directory / f"candidate-{task}.py"

    def initialize(self, budget_dir, budget_project, budget_checkpoint_dir=None):
        if any(self.directory.iterdir()):
            raise ValueError("Initialize only an empty, private, local directory.")
        if (budget_dir is None) != (budget_project is None):
            raise ValueError("Budget directory and project must be supplied together.")
        if budget_checkpoint_dir is not None and budget_dir is None:
            raise ValueError("A protected budget requires both explicit directories.")
        budget_pin = self.configure_budget(budget_dir, budget_project, budget_checkpoint_dir) if budget_dir is not None else None
        self.state.mkdir()
        self.original.write_bytes(b"import math\n")
        self.policy.write_text(json.dumps({"schema_version": 1, "rule": {
            "id": "no-ui", "kind": "python_forbidden_import", "module": "pkg.ui",
        }}), encoding="utf-8")
        tasks = []
        for name in _TASKS:
            dependencies = {"B": ("A",), "C": ("B",)}.get(name, ())
            self.candidate(name).write_bytes(f"import decimal  # fixture {name}\n".encode("ascii"))
            inputs = {"quality_policy": _sha(self.policy.read_bytes()),
                      "quality_original": _sha(self.original.read_bytes())}
            if budget_pin is not None:
                inputs["fixture_budget"] = budget_pin
            tasks.append({**_task(name, *dependencies), "scope": [_FILE], "assignment_id": f"{name}-1",
                          "inputs": inputs})
        with _db(self.ledger, create=True) as db:
            db.executescript("""
                CREATE TABLE pin (id INTEGER PRIMARY KEY CHECK(id=1), sha TEXT NOT NULL);
                CREATE TABLE facts (
                    task TEXT, revision TEXT, attempt TEXT, event TEXT, source TEXT, digest TEXT,
                    PRIMARY KEY (task, revision, attempt, event)
                );
            """)
            db.execute(_ATTEMPTS)
        with _db(self.fake, create=True) as db:
            db.executescript("""
                CREATE TABLE submissions (task TEXT, revision TEXT, attempt TEXT);
                CREATE TABLE receipts (id TEXT, task TEXT, revision TEXT, attempt TEXT, phase TEXT, digest TEXT);
            """)
        self.publish({"schema_version": 1, "project": "restart-rehearsal", "tasks": tasks})

    def configure_budget(self, directory, project, checkpoint_dir=None):
        root = directory.resolve(strict=True)
        if (not root.is_dir() or root == self.directory or self.directory in root.parents
                or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", project)):
            raise ValueError("Use a separate budget directory and a fixture project label.")
        config = {"directory": str(root), "project": project, "identity": _directory_identity(root)}
        if checkpoint_dir is not None:
            anchor = checkpoint_dir.resolve(strict=True)
            if anchor == self.directory or self.directory in anchor.parents:
                raise ValueError("Use a separate checkpoint outside the fixture directory.")
            _local("budget-checkpoint", "status", "--state-dir", root, "--checkpoint-dir", anchor)
            config.update(checkpoint_directory=str(anchor), checkpoint_identity=_directory_identity(anchor))
        data = self.plan_bytes(config)
        self.budget_config.write_bytes(data)
        return _sha(data)

    def budget_root(self, pin: str) -> tuple[Path, str, Path | None]:
        with self.budget_config.open("rb") as stream:
            data = stream.read(32 * 1024 + 1)
        if _sha(data) != pin:
            raise ValueError("Invalid fixture budget pin.")
        budget = json.loads(data)
        root = Path(budget["directory"])
        if _directory_identity(root) != budget["identity"]:
            raise ValueError("Fixture budget directory changed.")
        anchor = None
        if "checkpoint_directory" in budget or "checkpoint_identity" in budget:
            anchor = Path(budget["checkpoint_directory"])
            if _directory_identity(anchor) != budget["checkpoint_identity"]:
                raise ValueError("Fixture checkpoint directory changed.")
        return root, budget["project"], anchor

    def budget_proof(self, pin: str) -> str:
        root, _, _ = self.budget_root(pin)
        # This rehearsal uses the public CLI and its single documented local ledger.
        file = root / "budget-reservations-v1.sqlite3"
        info = file.lstat()
        if not info.st_ino or not file.is_file() or file.is_symlink():
            raise ValueError("Budget ledger identity is unavailable.")
        return _budget_identity_proof(pin, info)

    def reserve_budget(self, ticket: Ticket, pin: str) -> tuple[str, str | None]:
        """Get evidence of a simulated reserve, not authorization to dispatch."""
        try:
            root, project, anchor = self.budget_root(pin)
            checkpoint_args = () if anchor is None else ("--checkpoint-dir", anchor)
            receipt = _local("budget-reserve", "--state-dir", root, "--project", project,
                             "--task", ticket.task, "--period", "rehearsal", "--attempt", ticket.attempt,
                             "--units", simulation_units(ticket.task), "--task-limit", SIMULATION_BUDGET_LIMIT,
                             "--project-limit", SIMULATION_BUDGET_LIMIT, "--period-limit", SIMULATION_BUDGET_LIMIT, "--input-revision", ticket.revision,
                             "--claim-state-dir", self.state, *checkpoint_args, expected=(0, 4))
            if self.budget_root(pin) != (root, project, anchor):
                return "unconfirmed", None
            if (not isinstance(receipt, dict) or receipt.get("accounting") != "simulation_only"
                    or receipt.get("authorization") != "not_evaluated"):
                return "unconfirmed", None
            outcome = receipt.get("status"), receipt.get("reason")
            if outcome == ("insufficient", "insufficient_balance"):
                return "insufficient", None
            if outcome in (("reserved", "recorded_simulated_reservation"), ("already_reserved", "exact_attempt_replay")):
                return "reserved", self.budget_proof(pin)
        except (OSError, RuntimeError, TimeoutExpired, ValueError):
            return "unconfirmed", None
        return "unconfirmed", None

    @staticmethod
    def plan_bytes(document):
        return json.dumps(document, sort_keys=True).encode("utf-8")

    def publish(self, document):
        data = self.plan_bytes(document)
        # A crash between publishing the fixture plan and recording its trusted
        # hash can only invalidate the pin. This is not a two-file transaction.
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                os.replace(temporary, self.plan)
            finally:
                temporary.unlink(missing_ok=True)
        with _db(self.ledger) as db:
            db.execute("INSERT OR REPLACE INTO pin VALUES (1, ?)", (_sha(data),))

    def trusted_plan(self):
        data = self.plan.read_bytes()
        with _db(self.ledger) as db:
            row = db.execute("SELECT sha FROM pin WHERE id=1").fetchone()
        if row is None or not isinstance(row[0], str) or not _SHA256.fullmatch(row[0]):
            raise ValueError("Missing or invalid fixture plan pin.")
        if row != (_sha(data),):
            raise PlanPinMismatch
        return json.loads(data), row[0]

    def rows(self):
        return {row["id"]: row for row in _local("plan", "--file", self.plan)["tasks"]}

    def claim(self, ticket, *flags):
        return _local("claim", "--state-dir", self.state, "--task-id", ticket.task,
                      "--input-revision", ticket.revision, "--attempt-id", ticket.attempt,
                      *flags, expected=(0, 3))["status"]

    def fact(self, ticket, event, source, digest=None):
        with _db(self.ledger) as db:
            _record_fact(db, ticket, event, source, digest)

    def receipt_history(self, ticket: Ticket) -> dict[str, tuple[str, str | None]]:
        """Look up durable observations for this exact attempt, without recording new ones."""
        with _db(self.ledger) as db:
            return _receipt_history(db, ticket)

    def attempt(self, ticket):
        with _db(self.ledger) as db:
            return _existing_attempt(db, ticket)

    def submit_fake(self, ticket, generation):
        # The independent fake serializes lookup and registration. Its history
        # can survive restoration of an older coordinator database.
        with _db(self.fake) as db:
            db.execute("BEGIN IMMEDIATE")
            evidence, reason, empty = _receiver_evidence(db, ticket, generation)
            if not empty:
                return evidence, reason, empty
            db.execute("INSERT INTO submissions VALUES (?, ?, ?)", ticket)
            db.executemany("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                           [(_receipt_id(phase, generation), *ticket, phase, None) for phase in _PHASES[:2]])
            return _receiver_evidence(db, ticket, generation)

    def observe_receiver(self, ticket, generation):
        with _db(self.fake) as db:
            db.execute("BEGIN")
            return _receiver_evidence(db, ticket, generation)

    def fake_evidence(self, ticket):
        attempt = self.attempt(ticket)
        return self.observe_receiver(ticket, attempt[1] if attempt else "")

    def preview_review(self, document, ticket, digest):
        data = self.plan_bytes(document)
        with tempfile.TemporaryDirectory(dir=self.directory) as directory:
            preview = Path(directory) / "proposed-plan.json"
            preview.write_bytes(data)
            return self.gate(ticket, digest, _sha(data), plan=preview)

    def gate(self, ticket, digest, pin, *, plan=None):
        return _local("gate", "--plan", plan if plan is not None else self.plan,
                      "--task", ticket.task, "--input-revision", ticket.revision,
                      "--policy", self.policy, "--label", _FILE, "--original", self.original,
                      "--candidate", self.candidate(ticket.task), "--candidate-sha256", digest,
                      "--reviewed-plan-sha256", pin, "--tree", _TREE, "--with-coordination",
                      expected=(0, 1, 3, 4))

    def report(self, ticket, status, reason, action):
        submissions = ignored = 0
        facts = {}
        if ticket is not None:
            with _db(self.fake) as db:
                submissions = db.execute("SELECT count(*) FROM submissions WHERE task=?",
                                         (ticket.task,)).fetchone()[0]
                ignored = db.execute("SELECT count(*) FROM receipts WHERE task=? AND attempt<>?",
                                     (ticket.task, ticket.attempt)).fetchone()[0]
            if ticket.revision is not None:
                with _db(self.ledger) as db:
                    facts = dict(db.execute("SELECT event, source FROM facts WHERE task=? AND revision=? AND attempt=? "
                                            "ORDER BY event", ticket))
        return {"status": status, "reason": reason, "next_action": action, "authorization": "not_evaluated",
                "task": ticket.task if ticket else None, "revision": ticket.revision if ticket else None,
                "attempt": ticket.attempt if ticket else None, "submissions": submissions,
                "ignored_other_attempt_receipts": ignored, "observed_facts": facts}


def _receipt_id(phase: str, generation: str) -> str:
    return f"{phase}:{generation}" if generation else phase


def _receiver_evidence(db, ticket, generation):
    """Distinguish a new attempt from any nonempty, unconfirmed receiver history."""
    key = ticket.task, ticket.attempt
    revisions = db.execute("SELECT revision FROM submissions WHERE task=? AND attempt=?", key).fetchall()
    rows = db.execute("SELECT id, revision, phase, digest FROM receipts WHERE task=? AND attempt=? "
                      "ORDER BY rowid", key).fetchall()
    if not revisions and not rows:
        return {}, "receipt_missing", True
    if revisions != [(ticket.revision,)]:
        return {}, "contradictory_receipts", False
    evidence: dict[str, str | None] = {}
    for event_id, revision, phase, digest in rows:
        if (revision != ticket.revision or phase not in _PHASES or event_id != _receipt_id(phase, generation)
                or (phase == "result_received" and (not isinstance(digest, str) or not _SHA256.fullmatch(digest)))
                or (phase != "result_received" and digest is not None)):
            return {}, "contradictory_receipts", False
        if phase in evidence:
            if evidence[phase] != digest:
                return {}, "contradictory_receipts", False
            continue  # Exact event replay cannot create a new state or submission.
        if _PHASES[len(evidence)] != phase:
            return {}, "contradictory_receipts", False
        evidence[phase] = digest
    if "accepted" not in evidence:
        return {}, "receipt_missing", False
    return evidence, "receipt_confirmed", False


def _attempt(db: sqlite3.Connection, ticket: Ticket) -> tuple[str, str] | None:
    return db.execute(f"SELECT state, generation FROM attempts WHERE {_TICKET}", ticket).fetchone()


def _existing_attempt(db, ticket):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'").fetchone():
        return None
    return _attempt(db, ticket)


def _receipt_history(db, ticket):
    rows = db.execute(f"SELECT event, source, digest FROM facts WHERE {_TICKET} "
                      "AND event IN ('sent','accepted','result_received','verified')", ticket)
    return {event: (source, digest) for event, source, digest in rows}


def _history_consistent(history, evidence):
    for event, (source, recorded_digest) in history.items():
        phase = "result_received" if event == "verified" else event
        expected_source = "scoped_gate_and_review" if event == "verified" else "fake_receipt"
        if phase not in evidence or evidence[phase] != recorded_digest or source != expected_source:
            return False
    return True


def _record_fact(db: sqlite3.Connection, ticket: Ticket, event: str,
                 source: str, digest: str | None = None) -> None:
    db.execute("INSERT OR IGNORE INTO facts VALUES (?, ?, ?, ?, ?, ?)", (*ticket, event, source, digest))
    observed = db.execute(f"SELECT source, digest FROM facts WHERE {_TICKET} AND event=?", (*ticket, event)).fetchone()
    if observed != (source, digest):
        raise ValueError("Contradictory coordinator fact.")


def _ticket(tasks, rows, task):
    return Ticket(task, rows[task]["input_revision"], tasks[task]["assignment_id"])


def _reconcile(fixture, ticket):
    # Confirm the existing observations first; never commit a prefix of a
    # contradictory history. Only the coordinator writes this transaction.
    with _db(fixture.ledger) as db:
        db.execute("BEGIN IMMEDIATE")
        attempt = _existing_attempt(db, ticket)
        evidence, reason, empty = fixture.observe_receiver(ticket, attempt[1] if attempt else "")
        history = _receipt_history(db, ticket)
        if (evidence or empty) and not _history_consistent(history, evidence):
            evidence, reason = {}, "contradictory_receipts"
        for phase, digest in evidence.items():
            _record_fact(db, ticket, phase, "fake_receipt", digest)
        if attempt and (not empty or history or attempt[0] in ("dispatch_started", "unknown", "accepted")):
            state = "accepted" if evidence else "unknown"
            if state != attempt[0]:
                db.execute(f"UPDATE attempts SET state=? WHERE {_TICKET} AND generation=? AND state=?",
                           (state, *ticket, attempt[1], attempt[0]))
    return evidence, reason


def _gate_confirms(fixture: Fixture, ticket: Ticket, digest: str, plan_pin: str) -> bool:
    report = fixture.gate(ticket, digest, plan_pin)
    return report is not None and report["verdict"] == "verified_for_scope"


def _review_needs_gate(ticket: Ticket, task: dict) -> bool:
    """Ignore only a matching result/review pair wholly belonging to a different attempt."""
    review = task.get("review")
    if review is None:
        return False
    if review["assignment_id"] == ticket.attempt or review["input_revision"] == ticket.revision:
        return True
    result = task.get("result")
    pins = ("assignment_id", "input_revision", "artifact_sha256", "tree")
    return result is None or any(result[key] != review[key] for key in pins)


def _inspect(fixture: Fixture, ticket: Ticket, task: dict, pin: str) -> tuple[int, str, str, str]:
    """Describe this attempt from current evidence. Only action commands reconcile the journal."""
    attempt = fixture.attempt(ticket)
    evidence, reason, empty = fixture.observe_receiver(ticket, attempt[1] if attempt else "")
    history = fixture.receipt_history(ticket)
    if empty and not history and attempt and attempt[0] == "budget_blocked":
        return _BLOCKED, "blocked", "budget_insufficient", "check_budget"
    if (evidence or empty) and not _history_consistent(history, evidence):
        return _UNKNOWN, "unknown", "contradictory_receipts", "reconcile"
    if not evidence:
        return _UNKNOWN, "unknown", reason, "reconcile"
    digest = evidence.get("result_received")
    if digest is None:
        return 0, "accepted", reason, "receive_result"
    if "verified" in history or _review_needs_gate(ticket, task):
        if _gate_confirms(fixture, ticket, digest, pin):
            return 0, "verified", "scoped_gate_and_review", "evaluate_dependents"
        return _BLOCKED, "blocked", "gate_not_verified", "recheck_result"
    return 0, "result_received", reason, "review"


def _verified(fixture, ticket, plan_pin):
    if ticket.revision is None or fixture.claim(ticket, "--inspect") != "active":
        return False
    evidence, _ = _reconcile(fixture, ticket)
    digest = evidence.get("result_received")
    if digest is None or not _gate_confirms(fixture, ticket, digest, plan_pin):
        return False
    fixture.fact(ticket, "verified", "scoped_gate_and_review", digest)
    return True


def _prepare_intent(fixture: Fixture, ticket: Ticket) -> bool:
    with _db(fixture.ledger) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(_ATTEMPTS)
        if _attempt(db, ticket):
            return True
        claim = fixture.claim(ticket, "--inspect")
        if claim in ("closed", "conflict"):
            return False
        previous = db.execute(f"SELECT 1 FROM facts WHERE {_TICKET} AND event<>'prepared'", ticket).fetchone()
        # A pre-existing claim without our durable intent may already have sent.
        # Legacy receipts can still reconcile it, but it never becomes sendable.
        legacy = claim == "active" or previous is not None
        db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, ?)",
                   (*ticket, "unknown" if legacy else "prepared", "" if legacy else uuid4().hex))
        if not legacy:
            _record_fact(db, ticket, "prepared", "plan")
    return True


def _make_ready(fixture: Fixture, ticket: Ticket, task: dict, args: argparse.Namespace):
    with _db(fixture.ledger) as db:
        db.execute("BEGIN IMMEDIATE")
        attempt = _attempt(db, ticket)
        if not attempt or attempt[0] not in ("prepared", "budget_blocked"):
            return None
        durable_claim = db.execute(f"SELECT 1 FROM facts WHERE {_TICKET} AND event='reserved'", ticket).fetchone()
        claim = fixture.claim(ticket, "--inspect") if durable_claim else fixture.claim(ticket)
        if claim not in ("active", "reserved", "already_reserved"):
            return _BLOCKED, "blocked", "claim_conflict", "inspect_claim"
        if args.interrupt_after_claim:
            os._exit(_INTERRUPTED)  # Claim committed independently of SQLite.
        _record_fact(db, ticket, "reserved", "claim")
        pin = task.get("inputs", {}).get("fixture_budget")
        if pin is not None:
            status, proof = fixture.reserve_budget(ticket, pin)
            if status == "insufficient":
                db.execute(f"UPDATE attempts SET state='budget_blocked' WHERE {_TICKET}", ticket)
                return _BLOCKED, "blocked", "budget_insufficient", "check_budget"
            if status != "reserved" or proof is None:
                return _UNKNOWN, "unknown", "budget_unconfirmed", "reconcile_budget"
            if args.interrupt_after_budget:
                os._exit(_INTERRUPTED)  # Only the independent budget ledger committed.
            _record_fact(db, ticket, "budget_reserved", "simulated_budget", proof)
        db.execute(f"UPDATE attempts SET state=? WHERE {_TICKET}",
                   ("budget_reserved" if pin is not None else "ready", *ticket))
    return None


def _claim_send(fixture: Fixture, ticket: Ticket, pin: str | None) -> str | None:
    with _db(fixture.ledger) as db, ExitStack() as proof:
        db.execute("BEGIN IMMEDIATE")
        attempt = _attempt(db, ticket)
        expected = "budget_reserved" if pin is not None else "ready"
        if not attempt or attempt[0] != expected or not attempt[1]:
            return None
        if fixture.claim(ticket, "--inspect") != "active":
            return None
        if pin is not None:
            row = db.execute(f"SELECT source, digest FROM facts WHERE {_TICKET} AND event='budget_reserved'",
                             ticket).fetchone()
            try:
                root, project, anchor = fixture.budget_root(pin)
                limits = (SIMULATION_BUDGET_LIMIT,) * 3
                request = Reservation(project, ticket.task, "rehearsal", ticket.attempt, simulation_units(ticket.task),
                                      scoped_budgets(project, ticket.task, "rehearsal", limits))
                binding = ClaimBinding(str(fixture.state), ticket.revision)
                confirm = proof.enter_context(locked_existing_reservation(
                    str(root), request, binding, checkpoint_dir=None if anchor is None else str(anchor)))
            except (OSError, sqlite3.Error, ValueError):
                return None
        changed = db.execute(f"UPDATE attempts SET state='dispatch_started' WHERE {_TICKET} "
                             "AND generation=? AND state=?", (*ticket, attempt[1], expected))
        if pin is not None:
            try:
                current = _budget_identity_proof(pin, confirm())
                confirmed = fixture.budget_root(pin) == (root, project, anchor) and row == ("simulated_budget", current)
            except (OSError, ValueError):
                confirmed = False
            if not confirmed:
                db.rollback()
                return None
            # Both independent read/claim locks remain held until this durable
            # transition. They are released before calling the local receiver.
            db.commit()
        return attempt[1] if changed.rowcount == 1 else None


def _submit(fixture: Fixture, ticket: Ticket, task: dict, args: argparse.Namespace):
    if not _prepare_intent(fixture, ticket):
        return _BLOCKED, "blocked", "claim_conflict", "inspect_claim"
    if args.interrupt_after_intent:
        os._exit(_INTERRUPTED)
    _, _, empty = fixture.fake_evidence(ticket)
    if not empty or fixture.receipt_history(ticket):
        # A restored pre-send journal is not permission to register again or
        # make a new budget reservation. Reconcile under the existing claim.
        if fixture.claim(ticket, "--inspect") != "active":
            return _BLOCKED, "blocked", "claim_conflict", "inspect_claim"
        return None
    failure = _make_ready(fixture, ticket, task, args)
    if failure is not None:
        return failure
    if args.interrupt_after_ready:
        os._exit(_INTERRUPTED)
    generation = _claim_send(fixture, ticket, task.get("inputs", {}).get("fixture_budget"))
    if generation is not None:
        if args.interrupt_before_fake:
            os._exit(_INTERRUPTED)
        evidence, _, _ = fixture.submit_fake(ticket, generation)
        if not evidence:
            return None  # Reconcile the unconfirmed receiver observation.
        if args.interrupt_after_accept:
            os._exit(_INTERRUPTED)
        if args.lose_reply:
            return _UNKNOWN, "unknown", "reply_lost", "reconcile"
    elif fixture.claim(ticket, "--inspect") != "active":
        return _BLOCKED, "blocked", "claim_conflict", "inspect_claim"
    else:
        attempt = fixture.attempt(ticket)
        if attempt and attempt[0] == "budget_reserved":
            return _UNKNOWN, "unknown", "budget_unconfirmed", "reconcile_budget"
    return None


def _run(fixture, args):
    if args.command == "init":
        fixture.initialize(args.budget_dir, args.budget_project, args.budget_checkpoint_dir)
        return 0, fixture.report(None, "initialized", "empty_fixture_created", "submit")
    document, pin = fixture.trusted_plan()
    tasks = {item["id"]: item for item in document["tasks"]}
    rows = fixture.rows()
    ticket = _ticket(tasks, rows, args.task)

    def done(code, status, reason, action):
        return code, fixture.report(ticket, status, reason, action)

    if ticket.revision is None:
        return done(_BLOCKED, "blocked", "plan_not_ready", "verify_predecessor")
    if args.command == "submit":
        if not all(_verified(fixture, _ticket(tasks, rows, task), pin) for task in _DEPS.get(ticket.task, ())):
            return done(_BLOCKED, "blocked", "predecessor_not_verified", "verify_predecessor")
        failure = _submit(fixture, ticket, tasks[ticket.task], args)
        if failure is not None:
            return done(*failure)
    else:
        claimed = fixture.claim(ticket, "--inspect")
        # Only reassignment may continue a recorded exact retirement. The
        # current plan has not advanced yet, and fake completion must still reconcile.
        recovering_retirement = args.command == "reassign" and claimed == "closed"
        if claimed != "active" and not recovering_retirement:
            return done(_BLOCKED, "blocked", "claim_not_active", "inspect_claim")

    if args.command == "inspect":
        return done(*_inspect(fixture, ticket, tasks[ticket.task], pin))
    evidence, reason = _reconcile(fixture, ticket)
    if not evidence:
        return done(_UNKNOWN, "unknown", reason, "reconcile")
    digest = evidence.get("result_received")
    if args.command == "complete":
        if digest is None:
            digest = _sha(fixture.candidate(ticket.task).read_bytes())
            attempt = fixture.attempt(ticket)
            event_id = _receipt_id("result_received", attempt[1] if attempt else "")
            with _db(fixture.fake) as db:
                db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                           (event_id, *ticket, "result_received", digest))
            evidence, reason = _reconcile(fixture, ticket)
            if not evidence:
                return done(_UNKNOWN, "unknown", reason, "reconcile")
    elif args.command == "review":
        if digest is None:
            return done(_BLOCKED, "blocked", "result_missing", "receive_result")
        if digest != _sha(fixture.candidate(ticket.task).read_bytes()):
            return done(_BLOCKED, "blocked", "artifact_mismatch", "recheck_result")
        row = rows[ticket.task]
        fields = {"input_revision": ticket.revision, "assignment_id": ticket.attempt,
                  "artifact_sha256": digest, "tree": _TREE}
        tasks[ticket.task].update(
            result={**fields, "definition_revision": row["definition_revision"], "author": "fixture-author"},
            review={**fields, "reviewer": "fixture-independent-reviewer", "decision": "accepted"},
        )
        proposed = fixture.preview_review(document, ticket, digest)
        if proposed is None or proposed["verdict"] != "verified_for_scope":
            return done(_BLOCKED, "blocked", "gate_not_verified", "recheck_result")
        fixture.publish(document)
        fixture.fact(ticket, "verified", "scoped_gate_and_review", digest)
        return done(0, "verified", "scoped_gate_and_review", "evaluate_dependents")
    elif args.command == "reassign":
        if digest is None:
            return done(_BLOCKED, "blocked", "result_missing", "confirm_stopped")
        if claimed == "active":
            retirement = fixture.claim(ticket, "--close", "--confirm-stopped")
            if retirement not in ("closed", "already_closed"):
                return done(_BLOCKED, "blocked", "close_conflict", "inspect_claim")
        attempt = f"{ticket.task}-{int(ticket.attempt.split('-')[-1]) + 1}"
        tasks[ticket.task]["assignment_id"] = attempt  # Old result/review are now stale.
        fixture.publish(document)
        ticket = _ticket(tasks, fixture.rows(), ticket.task)
        return done(0, "reassigned", "retired_attempt", "submit_new_attempt")
    if digest is not None:
        return done(0, "result_received", "receipt_confirmed", "review")
    return done(0, "accepted", "receipt_confirmed", "receive_result")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--directory", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", allow_abbrev=False)
    init.add_argument("--budget-dir", type=Path, help="existing shared local simulation ledger directory")
    init.add_argument("--budget-project", help="distinct project label in the simulation ledger")
    init.add_argument("--budget-checkpoint-dir", type=Path, action="append",
                      help="explicit independent checkpoint of a protected budget")
    for command in ("submit", "inspect", "complete", "review", "reassign"):
        entry = commands.add_parser(command, allow_abbrev=False)
        entry.add_argument("task", choices=_TASKS)
        if command == "submit":
            interruptions = entry.add_mutually_exclusive_group()
            for flag in _DISPATCH_FLAGS:
                interruptions.add_argument(flag, action="store_true")
    args = parser.parse_args()
    if args.command == "init" and args.budget_checkpoint_dir is not None:
        if len(args.budget_checkpoint_dir) != 1 or args.budget_dir is None:
            parser.error("--budget-checkpoint-dir requires one value and --budget-dir")
        args.budget_checkpoint_dir = args.budget_checkpoint_dir[0]
    directory = args.directory.resolve(strict=False)
    fixture = Fixture(directory)
    try:
        if not directory.is_dir():
            raise ValueError("Use an existing, private directory.")
        code, report = _run(fixture, args)
    except PlanPinMismatch:
        code = _UNKNOWN
        report = fixture.report(None, "unknown", "plan_pin_mismatch", "reconcile_plan_manually")
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, KeyError):
        code = 1
        report = {"status": "invalid", "reason": "unavailable_or_invalid_fixture",
                  "next_action": "inspect_fixture", "authorization": "not_evaluated"}
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
