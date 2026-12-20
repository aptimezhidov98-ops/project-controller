"""The local simulated reserve through fresh CLI processes."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from project_controller.budget_ledger import Budget, Reservation, reserve_locally

ROOT = Path(__file__).resolve().parents[1]


class BudgetReserveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def cli(self, **overrides):
        values = {"state-dir": self.directory, "project": "demo", "task": "A", "period": "dec",
                  "attempt": "one", "units": 45, "task-limit": 70, "project-limit": 70, "period-limit": 70}
        values.update({key.replace("_", "-"): value for key, value in overrides.items()})
        args = [part for key, value in values.items()
                for part in ((f"--{key}",) if value is None else (f"--{key}", str(value)))]
        return subprocess.run((sys.executable, "-B", "-m", "project_controller", "budget-reserve", *args),
                              cwd=ROOT, capture_output=True, timeout=15, check=False)

    def report(self, code, **kwargs):
        result = self.cli(**kwargs)
        self.assertEqual((result.returncode, result.stderr), (code, b""))
        report = json.loads(result.stdout)
        self.assertEqual((report["accounting"], report["authorization"]), ("simulation_only", "not_evaluated"))
        return report

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.directory.iterdir()}

    def race(self, first, second):
        barrier = Barrier(2, timeout=5)

        def run(options):
            barrier.wait()
            result = self.cli(**options)
            self.assertEqual(result.stderr, b"")
            return result.returncode, json.loads(result.stdout)

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, (first, second)))

    def test_two_processes_can_reserve_only_one_share_of_the_same_period(self):
        first, second = {"project": "first"}, {"project": "second", "units": 40}
        results = self.race(first, second)
        self.assertEqual(sorted(code for code, _ in results), [0, 4])
        (winner, amount), (loser, _) = ((first, 45), (second, 40)) if results[0][0] == 0 else (
            (second, 40), (first, 45))
        before = self.snapshot()
        self.assertEqual(self.report(0, **winner)["status"], "already_reserved")
        self.assertEqual(self.report(0, **winner)["remaining"]["period"], 70 - amount)
        self.assertEqual(self.report(4, **loser)["reason"], "insufficient_balance")
        self.assertEqual(self.snapshot(), before)

    def test_parallel_replay_reserves_once_and_rejects_changed_identity_inputs(self):
        results = self.race({}, {})
        self.assertEqual([code for code, _ in results], [0, 0])
        self.assertEqual({value["status"] for _, value in results}, {"reserved", "already_reserved"})
        before = self.snapshot()
        self.assertEqual(self.report(4, units=44)["reason"], "attempt_conflict")
        self.assertEqual(self.report(4, period="next")["reason"], "attempt_conflict")
        self.assertEqual(self.report(4, project_limit=90)["reason"], "limit_conflict")
        self.assertEqual(self.snapshot(), before)

    def test_project_limit_is_shared_by_concurrent_tasks_in_different_periods(self):
        results = self.race({}, {"task": "B", "period": "next", "units": 40})
        self.assertEqual(sorted(code for code, _ in results), [0, 4])
        refused = next(value for code, value in results if code == 4)
        self.assertEqual(refused["blocked_scopes"], ["project"])

    def test_transaction_rolls_back_if_recording_the_reservation_fails(self):
        self.report(0)
        before = self.snapshot()
        budgets = (Budget("task", "demo", "A", 70), Budget("project", "demo", "", 70),
                   Budget("period", "", "dec", 70))
        request = Reservation("demo", "A", "dec", "two", 10, budgets)

        def fail_after_update(db, reservation, balances):
            db.execute("UPDATE budgets SET remaining = ? WHERE kind = 'task'", (balances["task"],))
            raise sqlite3.OperationalError("simulated failure before the reservation row")

        with (patch("project_controller.budget_ledger._persist", fail_after_update),
              self.assertRaises(sqlite3.OperationalError)):
            reserve_locally(str(self.directory), request)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.report(0, attempt="two", units=10)["remaining"],
                         {"task": 15, "project": 15, "period": 15})

    def interrupt_reservation_process(self, boundary):
        script = """
import os
import sys
import project_controller.budget_ledger as ledger

def stop_before_commit(db, request, balances):
    original_persist(db, request, balances)
    changed = db.execute("SELECT remaining FROM budgets WHERE kind='period'").fetchone()
    if changed != (15,):
        raise AssertionError("Did not reach the uncommitted balance")
    os._exit(73)

original_persist = ledger._persist
request = ledger.Reservation("demo", "A", "dec", "two", 10, (
    ledger.Budget("task", "demo", "A", 70),
    ledger.Budget("project", "demo", "", 70),
    ledger.Budget("period", "", "dec", 70),
))
if sys.argv[2] == "before_commit":
    ledger._persist = stop_before_commit
receipt = ledger.reserve_locally(sys.argv[1], request)
if receipt["status"] != "reserved" or receipt["remaining"]["period"] != 15:
    raise AssertionError("Did not reach the committed reservation")
os._exit(73)
"""
        result = subprocess.run((sys.executable, "-B", "-c", script, str(self.directory), boundary),
                                cwd=ROOT, capture_output=True, timeout=15, check=False)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (73, b"", b""))

    def test_hard_exit_before_commit_rolls_back_both_reservation_and_balances(self):
        before = self.report(0)["remaining"]
        self.interrupt_reservation_process("before_commit")
        original = self.report(0)
        self.assertEqual((original["status"], original["remaining"]), ("already_reserved", before))
        recovered = self.report(0, attempt="two", units=10)
        self.assertEqual((recovered["status"], recovered["remaining"]),
                         ("reserved", {"task": 15, "project": 15, "period": 15}))
        self.assertEqual(self.report(0, attempt="two", units=10)["status"], "already_reserved")

    def test_hard_exit_after_commit_does_not_charge_again_when_response_is_missing(self):
        self.report(0)
        self.interrupt_reservation_process("after_commit")
        recovered = self.report(0, attempt="two", units=10)
        self.assertEqual((recovered["status"], recovered["remaining"]),
                         ("already_reserved", {"task": 15, "project": 15, "period": 15}))
        self.assertEqual(self.report(0)["remaining"], recovered["remaining"])
        self.assertEqual(self.report(4, attempt="two", units=11)["reason"], "attempt_conflict")

    def test_exact_capacity_and_all_three_limits_are_independent(self):
        self.assertEqual(self.report(0, units=2, task_limit=3, project_limit=5, period_limit=7)["remaining"],
                         {"task": 1, "project": 3, "period": 5})
        task = self.report(4, attempt="two", period="new", units=2,
                           task_limit=3, project_limit=5, period_limit=7)
        self.assertEqual(task["blocked_scopes"], ["task"])
        project = self.report(4, task="B", units=4, task_limit=6, project_limit=5, period_limit=7)
        self.assertEqual(project["blocked_scopes"], ["project"])
        period = self.report(4, project="other", units=6, task_limit=6, project_limit=9, period_limit=7)
        self.assertEqual(period["blocked_scopes"], ["period"])
        exact = self.report(0, project="other", units=5, task_limit=6, project_limit=9, period_limit=7)
        self.assertEqual(exact["remaining"], {"task": 1, "project": 4, "period": 0})

    def test_unknown_invalid_and_initial_insufficiency_do_not_create_ledger(self):
        for kwargs in ({"units": -1}, {"task_limit": "unknown"}, {"project_limit": "true"},
                       {"period_limit": 1 << 63}, {"task": "../bad"}):
            result = self.cli(**kwargs)
            self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertEqual(self.report(4, units=71)["blocked_scopes"], ["task", "project", "period"])
        self.assertEqual(self.snapshot(), {})

    def test_manual_estimate_for_work_and_review_is_not_reported_spending(self):
        policy = {"budget": 70, "models": [
            {"model": "fixture", "effort": "low", "cost": 45, "available": True},
        ], "project_budget": {"budget": 70, "spent": 0}, "period_budget": {"budget": 70, "spent": 0}}
        policy_path = self.directory / "policy.json"
        policy_path.write_text(json.dumps(policy), encoding="utf-8")
        command = (sys.executable, "-B", "-m", "project_controller", "recommend", "routine",
                   "--policy", str(policy_path), "--all-budgets")

        def recommend(spent):
            run = subprocess.run((*command, "--spent", str(spent)), cwd=ROOT, capture_output=True,
                                 timeout=15, check=False)
            self.assertEqual((run.returncode, run.stderr), (0, b""))
            return json.loads(run.stdout)

        known = recommend(0)
        self.assertEqual((known["status"], known["cost"], known["spent"]), ("suggested", 45, 0))
        before = self.snapshot()
        too_expensive = self.report(4, units=known["cost"] + 30)
        self.assertEqual(too_expensive["blocked_scopes"], ["task", "project", "period"])
        self.assertEqual(self.snapshot(), before)
        enough = self.report(0, units=known["cost"] + 25)
        self.assertEqual(enough["remaining"], {"task": 0, "project": 0, "period": 0})

        # The two commands have no implicit synchronization; a reservation is not measured spend.
        self.assertEqual(recommend(0), known)
        unknown = recommend("unknown")
        self.assertEqual((unknown["status"], unknown["spent"], unknown["cost"]), ("manual", None, None))

    def test_reserved_filename_is_not_overwritten_if_existing_state_is_invalid(self):
        path = self.directory / "budget-reservations-v1.sqlite3"
        path.write_bytes(b"not a database")
        run = self.cli()
        self.assertEqual((run.returncode, run.stdout, path.read_bytes()), (1, b"", b"not a database"))
