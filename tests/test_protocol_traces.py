"""Independent, bounded protocol traces over only disposable local CLI fixtures.

The oracle tracks intended claims, holds and receiver events, not implementation
return values. Every step uses a fresh process (or explicitly loses its reply)
and compares durable state. The same traces also run without Hypothesis.
"""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from test_claim_budget_restart import _STOP_AFTER_COMMANDS
from test_claim_cli import OTHER_REV, REV, args
from test_dispatch_local import event, snapshot
from test_plan_local import run_cli

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "rehearse_coordinator_restart.py"
CLI = (sys.executable, "-B", "-m", "project_controller")
COSTS = {"A": 45, "B": 20, "D": 20}


def rows(path, query):
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(query).fetchall()


def public(case, command, status, code=0):
    run = subprocess.run(tuple(map(str, command)), cwd=ROOT, capture_output=True, timeout=15, check=False)
    case.assertEqual((run.returncode, run.stderr), (code, b""), command[-4:])
    if code in (73, 75):
        case.assertEqual(run.stdout, b"")
        return {}
    result = json.loads(run.stdout)
    case.assertEqual((result["status"], result["authorization"]), (status, "not_evaluated"))
    return result


def assert_claims(case, root, active, retired):
    path = root / "claims-v1.json"
    if not active and not retired:
        case.assertFalse(path.exists())
        return
    actual = json.loads(path.read_bytes())
    claimed = {task: {"attempt_id": attempt, "input_revision": revision}
               for task, (attempt, revision) in active.items()}
    case.assertEqual(actual["claims"], claimed)
    case.assertEqual(actual.get("closed", {}), retired)


@dataclass
class Holds:
    # No production accounting helpers: independent conservation of units.
    project: str
    period: str
    entries: dict[tuple[str, str], tuple[int, str, bool]] = field(default_factory=dict)

    def assert_state(self, case, directory):
        path = directory / "budget-reservations-v1.sqlite3"
        if not self.entries:
            case.assertFalse(path.exists())
            return
        expected = [(self.project, task, attempt, self.period, units)
                    for (task, attempt), (units, _, _) in self.entries.items()]
        case.assertCountEqual(rows(path, "SELECT project,task,attempt,period,units FROM reservations"), expected)
        bindings = [(self.project, task, attempt, revision, int(returned))
                    for (task, attempt), (_, revision, returned) in self.entries.items()]
        case.assertCountEqual(rows(path, "SELECT project,task,attempt,revision,returned FROM claim_bindings"), bindings)
        held = Counter()
        for (task, _), (units, _, returned) in self.entries.items():
            held[task] += 0 if returned else units
        left = 70 - sum(held.values())
        expected = [("task", self.project, task, 70, 70 - amount) for task, amount in held.items()]
        expected += [("project", self.project, "", 70, left), ("period", "", self.period, 70, left)]
        case.assertCountEqual(rows(path, "SELECT kind,project,label,initial,remaining FROM budgets"), expected)
        case.assertGreaterEqual(left, 0)


@dataclass
class Attempt:
    task: str
    name: str
    revision: str
    state: str = "prepared"
    facts: set = field(default_factory=lambda: {"prepared"})
    receipt_phases: list = field(default_factory=list)
    claimed: bool = False
    retired: bool = False

    @property
    def ticket(self):
        return self.task, self.revision, self.name

    def claim(self, recorded=True):
        self.claimed = True
        if recorded:
            self.facts.add("reserved")

    def receive(self):
        self.receipt_phases = ["sent", "accepted"]

    def reconcile(self):
        self.state = "accepted" if self.receipt_phases else "unknown"
        self.facts.update(self.receipt_phases)


class CoordinatorTrace:
    def __init__(self, case, root, *, budgeted):
        self.case = case
        self.project = root / "project"
        self.shared = root / "shared"
        self.project.mkdir(mode=0o700)
        self.shared.mkdir(mode=0o700)
        self.holds = Holds("alpha", "rehearsal") if budgeted else None
        self.attempts = []
        extra = ("--budget-dir", self.shared, "--budget-project", "alpha") if budgeted else ()
        self.call("initialized", 0, "init", *extra)
        self.assert_state()

    def add(self, task):
        # Revisions are opaque identifiers computed from the explicit current
        # plan, never learned from a receipt being tested.
        code, output, error = run_cli("plan", "--file", self.project / "plan.json")
        self.case.assertEqual((code, error), (0, ""))
        row = next(item for item in json.loads(output)["tasks"] if item["id"] == task)
        number = 1 + sum(item.task == task for item in self.attempts)
        attempt = Attempt(task, f"{task}-{number}", row["input_revision"])
        self.case.assertIsNotNone(attempt.revision)
        self.attempts.append(attempt)
        return attempt

    def current(self, task):
        return next((item for item in reversed(self.attempts) if item.task == task and not item.retired), None)

    def call(self, status, code, *options, attempt=None):
        report = public(self.case, (sys.executable, "-B", EXAMPLE, "--directory", self.project, *options), status, code)
        if report and attempt is not None:
            self.case.assertEqual((report["task"], report["revision"], report["attempt"]), attempt.ticket)
            self.case.assertEqual(report["submissions"], sum(bool(item.receipt_phases) for item in self.attempts
                                                               if item.task == attempt.task))
            self.case.assertEqual(set(report["observed_facts"]), attempt.facts)
            self.case.assertEqual(report["ignored_other_attempt_receipts"], sum(
                len(item.receipt_phases) for item in self.attempts if item.task == attempt.task and item.name != attempt.name))
        return report

    def assert_state(self):
        active, retired = {}, {}
        for item in self.attempts:
            if item.retired:
                retired.setdefault(item.task, {})[item.name] = item.revision
            elif item.claimed:
                active[item.task] = item.name, item.revision
        assert_claims(self.case, self.project / "claims", active, retired)
        coordinator = self.project / "coordinator.sqlite3"
        self.case.assertCountEqual(rows(coordinator, "SELECT task,revision,attempt,state FROM attempts"),
                                   [(*item.ticket, item.state) for item in self.attempts])
        self.case.assertCountEqual(rows(coordinator, "SELECT task,revision,attempt,event FROM facts"),
                                   [(*item.ticket, fact) for item in self.attempts for fact in item.facts])
        receiver = self.project / "fake.sqlite3"
        self.case.assertCountEqual(rows(receiver, "SELECT task,revision,attempt FROM submissions"),
                                   [item.ticket for item in self.attempts if item.receipt_phases])
        self.case.assertCountEqual(rows(receiver, "SELECT task,revision,attempt,phase FROM receipts"),
                                   [(*item.ticket, phase) for item in self.attempts for phase in item.receipt_phases])
        if self.holds is not None:
            self.holds.assert_state(self.case, self.shared)

    def hold(self, item, *, recorded):
        if self.holds is not None:
            self.holds.entries[item.task, item.name] = (COSTS[item.task], item.revision, False)
            if recorded:
                item.facts.add("budget_reserved")

    def start_a(self, boundary):
        item = self.add("A")
        # Expected durable boundary, not a reconstruction from the receipt.
        # The independent claim and budget may commit before the coordinator.
        if boundary != "intent":
            item.claim(recorded=boundary != "claim" and boundary != "budget")
        if boundary not in ("intent", "claim"):
            self.hold(item, recorded=boundary != "budget")
        if boundary == "ready":
            item.state = "budget_reserved" if self.holds else "ready"
        elif boundary in ("before-fake", "accept", "lose-reply"):
            item.state = "dispatch_started"
            if boundary != "before-fake":
                item.receive()
        flag = {"before-fake": "--interrupt-before-fake", "lose-reply": "--lose-reply"}.get(
            boundary, "--interrupt-after-" + boundary)
        report = self.call("unknown" if boundary == "lose-reply" else "", 4 if boundary == "lose-reply" else 75,
                  "submit", "A", flag, attempt=item)
        if boundary == "lose-reply":
            self.case.assertEqual(report["reason"], "reply_lost")
        self.assert_state()
        return item

    def retry_a(self):
        item = self.current("A")
        if item.state in ("prepared", "budget_reserved", "ready"):
            item.claim()
            self.hold(item, recorded=True)
            item.receive()
        item.reconcile()
        status = "unknown" if not item.receipt_phases else (
            "result_received" if "result_received" in item.receipt_phases else "accepted")
        report = self.call(status, 4 if status == "unknown" else 0, "submit", "A", attempt=item)
        if status == "unknown":
            self.case.assertEqual(report["reason"], "receipt_missing")
        self.assert_state()

    def inspect_a(self):
        item = self.current("A")
        status = ("blocked" if not item.claimed else "unknown" if not item.receipt_phases else
                  "verified" if "verified" in item.facts else "result_received" if "result_received" in item.receipt_phases
                  else "accepted")
        before = {p: p.read_bytes() for p in self.project.rglob("*") if p.is_file()}
        self.call(status, {"blocked": 3, "unknown": 4}.get(status, 0), "inspect", "A", attempt=item)
        self.case.assertEqual({p: p.read_bytes() for p in self.project.rglob("*") if p.is_file()}, before)
        self.assert_state()

    def submit_other(self, task):
        current_a = self.current("A")
        if task == "B" and (current_a is None or "verified" not in current_a.facts):
            report = self.call("blocked", 3, "submit", "B")
            self.case.assertEqual(report["submissions"], 0)
            self.case.assertIn(report["reason"], ("plan_not_ready", "predecessor_not_verified"))
        else:
            item = self.current(task) or self.add(task)
            item.claim()
            self.hold(item, recorded=True)
            item.receive()
            item.reconcile()
            self.call("accepted", 0, "submit", task, attempt=item)
        self.assert_state()

    def finish_a(self):
        item = self.current("A")
        if "result_received" not in item.receipt_phases:
            item.receipt_phases.append("result_received")
        item.reconcile()
        self.call("result_received", 0, "complete", "A", attempt=item)
        self.assert_state()
        item.facts.add("verified")
        self.call("verified", 0, "review", "A", attempt=item)
        self.assert_state()

    def reassign_a(self):
        old = self.current("A")
        report = self.call("reassigned", 0, "reassign", "A")
        old.retired = True
        self.case.assertNotEqual(report["revision"], old.revision)
        self.case.assertEqual(report["attempt"], "A-2")
        self.assert_state()
        return old

    def late_old_receipt(self, old, current):
        # Only the trusted fake receiver gets a duplicate of an old, genuine
        # result. No simulated arrival is allowed to create a new registration.
        with closing(sqlite3.connect(self.project / "fake.sqlite3")) as db, db:
            digest, = db.execute("SELECT digest FROM receipts WHERE task=? AND revision=? AND attempt=? "
                                 "AND phase='result_received'", old.ticket).fetchone()
            db.execute("INSERT INTO receipts SELECT * FROM receipts WHERE task=? AND revision=? AND attempt=? "
                       "AND phase='result_received'", old.ticket)
        old.receipt_phases.append("result_received")
        self.assert_state()
        target = {"task_id": "A", "input_revision": current.revision, "attempt_id": current.name}
        obsolete = event("late-old", "result_received", task_id="A", input_revision=old.revision,
                         attempt_id=old.name, result_sha256=digest)
        path = self.project.parent / "dispatch.json"
        # Also vary just one pin at a time: rejecting a receipt only because
        # both changed would not establish either individual identity check.
        for observation in (obsolete, dict(obsolete, attempt_id=current.name),
                            dict(obsolete, input_revision=current.revision)):
            raw = json.dumps(snapshot(observation, observation, target=target)).encode()
            path.write_bytes(raw)
            report = public(self.case, (*CLI, "dispatch", "--file", path), "unknown")
            self.case.assertEqual((report["reason"], report["next_action"], path.read_bytes()),
                                  ("no_current_evidence", "reconcile_status", raw))
            self.assert_state()


def interleave(trace, actions):
    for action in actions:
        if action == "inspect":
            trace.inspect_a()
        elif action == "retry":
            trace.retry_a()
        else:
            trace.submit_other(action)


def check_budgeted_trace(case, boundary, actions):
    with tempfile.TemporaryDirectory() as root:
        trace = CoordinatorTrace(case, Path(root), budgeted=True)
        item = trace.start_a(boundary)
        interleave(trace, actions)
        trace.retry_a()
        trace.inspect_a()
        trace.submit_other("B")
        trace.submit_other("D")
        trace.submit_other("D")
        if item.receipt_phases:
            trace.finish_a()
            trace.inspect_a()
        else:
            trace.retry_a()
            trace.submit_other("B")
        trace.assert_state()


def check_reassigned_trace(case, first, second, before, after):
    with tempfile.TemporaryDirectory() as root:
        trace = CoordinatorTrace(case, Path(root), budgeted=False)
        trace.start_a(first)
        interleave(trace, before)
        trace.retry_a()
        trace.finish_a()
        old = trace.reassign_a()
        trace.submit_other("B")
        current = trace.start_a(second)
        case.assertNotEqual(current.revision, old.revision)
        trace.late_old_receipt(old, current)
        interleave(trace, after)
        trace.retry_a()
        trace.submit_other("B")
        if current.receipt_phases:
            trace.finish_a()
            trace.submit_other("B")
        trace.inspect_a()


class CreditTrace:
    def __init__(self, case, root, units):
        self.case, self.root, self.units = case, root, units
        self.claims, self.budget = root / "claims", root / "budget"
        self.claims.mkdir(mode=0o700)
        self.budget.mkdir(mode=0o700)
        self.active, self.retired = {}, {}
        self.holds = Holds("demo", "dec")

    def assert_state(self):
        assert_claims(self.case, self.claims, self.active, self.retired)
        self.holds.assert_state(self.case, self.budget)

    def claim(self, name, revision, status, *, close=False, inspect=False):
        if status == "reserved":
            self.active["A"] = name, revision
        if status == "closed":
            del self.active["A"]
            self.retired.setdefault("A", {})[name] = revision
        public(self.case, (*CLI, *args(self.claims, revision=revision, attempt=name, close=close, inspect=inspect)),
               status, 3 if status == "conflict" else 0)
        self.assert_state()

    def reserve(self, name, revision, status, *, credit=False, lost=False):
        options = ["budget-reserve", "--state-dir", self.budget, "--project", "demo", "--task", "A",
                   "--period", "dec", "--attempt", name, "--units", self.units, "--task-limit", 70,
                   "--project-limit", 70, "--period-limit", 70, "--input-revision", revision,
                   "--claim-state-dir", self.claims]
        if credit:
            options += ["--return", "--confirm-stopped-no-spend"]
        if status == "reserved":
            self.holds.entries["A", name] = (self.units, revision, False)
        elif status == "returned":
            units, original, _ = self.holds.entries["A", name]
            self.holds.entries["A", name] = (units, original, True)
        if lost:
            data = json.dumps([list(map(str, options))])
            public(self.case, (sys.executable, "-B", "-c", _STOP_AFTER_COMMANDS, data), "", 73)
        else:
            report = public(self.case, (*CLI, *options), status, 4 if status == "conflict" else 0)
            self.case.assertEqual(report["accounting"], "simulation_only")
            if status != "conflict":
                left = 70 - sum(n for n, _, returned in self.holds.entries.values() if not returned)
                self.case.assertEqual(report["remaining"], dict.fromkeys(("task", "project", "period"), left))
        self.assert_state()


def check_credit_trace(case, units, lost, active_actions, late_actions):
    with tempfile.TemporaryDirectory() as root:
        trace = CreditTrace(case, Path(root), units)
        trace.claim("A-1", REV, "reserved")
        trace.reserve("A-1", REV, "reserved", lost=lost)
        for action in active_actions:
            if action == "replay":
                trace.reserve("A-1", REV, "already_reserved")
            elif action == "return":
                trace.reserve("A-1", REV, "conflict", credit=True)
            else:
                trace.claim("A-1", OTHER_REV, "conflict", inspect=True)
        trace.reserve("A-1", REV, "already_reserved")
        trace.claim("A-1", REV, "closed", close=True)
        trace.reserve("A-1", REV, "conflict")
        trace.reserve("A-1", REV, "returned", credit=True)
        trace.claim("A-2", OTHER_REV, "reserved")
        trace.reserve("A-2", OTHER_REV, "reserved")
        trace.reserve("A-1", REV, "conflict")
        for action in (*late_actions, "return", "replay"):
            if action == "return":
                trace.reserve("A-1", REV, "already_returned", credit=True)
            elif action == "close":
                trace.claim("A-1", REV, "already_closed", close=True)
            else:
                trace.reserve("A-2", OTHER_REV, "already_reserved")
        trace.claim("A-2", OTHER_REV, "active", inspect=True)


class ProtocolTraceTests(unittest.TestCase):
    def test_budgeted_lost_reply_and_uncertain_boundary(self):
        for boundary in ("budget", "lose-reply", "before-fake"):
            check_budgeted_trace(self, boundary, ("inspect", "B", "D", "retry", "inspect"))

    def test_reassignment_with_late_old_result(self):
        for boundary in ("before-fake", "lose-reply"):
            check_reassigned_trace(self, "accept", boundary, ("B", "inspect"), ("retry", "B", "D"))

    def test_return_and_late_duplicate_cannot_credit_new_attempt(self):
        check_credit_trace(self, 45, True, ("return", "wrong", "replay"), ("return", "close", "replay"))
