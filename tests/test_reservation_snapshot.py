"""An existing simulated ledger and reported spending are independent local observations."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_budget_reserve as reserve
from test_quality_python import run_cli


class ReservationSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.writer = reserve.BudgetReserveTests()
        self.writer.setUp()
        self.addCleanup(self.writer.doCleanups)
        self.directory = self.writer.directory
        self.db = self.directory / "budget-reservations-v1.sqlite3"
        self.policy = {"budget": 70, "project_budget": {"budget": 70, "spent": 0},
                       "period_budget": {"budget": 70, "spent": 0},
                       "models": [{"model": "chosen", "effort": "medium", "available": True, "cost": 40}]}
        self.file = self.directory / "policy.json"
        self.file.write_text(json.dumps(self.policy), encoding="utf-8")

    def cli(self, *args, spent="0", model="chosen", text=False):
        self.file.write_text(json.dumps(self.policy), encoding="utf-8")
        return subprocess.run((sys.executable, "-B", "-m", "project_controller", "recommend", "development",
                               "--policy", str(self.file), "--all-budgets", "--spent", spent, "--check-pair", model,
                               "medium", "--format", "text" if text else "json", *map(str, args)),
                              cwd=reserve.ROOT, capture_output=True, timeout=15)

    def report(self, *, project="beta", task="B", period="dec", directory=None, **options):
        old = self.cli(**options)
        run = self.cli("--reservation-snapshot", directory or self.directory, project, task, period, **options)
        self.assertEqual((old.returncode, old.stderr, run.returncode, run.stderr), (0, b"", 0, b""))
        doc = json.loads(run.stdout)
        snapshot = doc.pop("reservation_snapshot")
        self.assertEqual(doc, json.loads(old.stdout))
        self.assertEqual((snapshot["scope"], snapshot["authorization"]), ("new_simulated_reservation", "not_evaluated"))
        return doc, snapshot

    def state(self):
        with closing(sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            counts = [db.execute("SELECT COUNT(*) FROM " + name).fetchone()[0] for name in ("budgets", "reservations")]
        return self.db.read_bytes(), counts, sorted(p.name for p in self.directory.iterdir())

    def seed(self):
        self.writer.report(0, project="alpha", task="A", units=45)
        self.writer.report(0, project="beta", task="B", units=0, attempt="zero")

    def test_confirmed_period_shortfall_despite_missing_project_and_task(self):
        self.writer.report(0, project="alpha", task="A", units=45)
        plain = self.cli()
        self.assertEqual(json.loads(plain.stdout)["status"], "within_policy")
        self.assertEqual(self.writer.report(4, project="beta", task="B", units=40)["blocked_scopes"], ["period"])
        before = self.state()
        report, snapshot = self.report()
        self.assertEqual(report["spent"], 0)
        self.assertEqual(snapshot["status"], "insufficient_at_snapshot")
        self.assertEqual(snapshot["remaining"], {"task": None, "project": None, "period": 25})
        self.assertEqual(snapshot["shortfall_scopes"], ["period"])
        self.assertEqual(snapshot["missing_scopes"], ["task", "project"])
        self.assertEqual(self.report()[1], snapshot)
        self.assertEqual(self.state(), before)
        self.policy["models"][0]["cost"] = 25
        self.assertEqual(self.report()[1]["status"], "incomplete")  # missing is not 70 or zero

    def test_exact_capacity_then_another_project_reserves_and_authoritative_write_refuses(self):
        self.seed()
        self.policy["models"][0]["cost"] = 25
        before = self.state()
        report, snapshot = self.report()
        self.assertEqual(report["effective_remaining_budget"], 70)
        self.assertEqual((snapshot["status"], snapshot["remaining"]), ("enough_at_snapshot",
                         {"task": 70, "project": 70, "period": 25}))
        self.assertEqual(self.state(), before)
        self.writer.report(0, project="other", task="C", units=20)
        state_after_write = self.state()
        self.assertEqual(self.writer.report(4, project="beta", task="B", attempt="new", units=25)["reason"],
                         "insufficient_balance")
        report, snapshot = self.report()
        self.assertEqual((report["status"], snapshot["status"], snapshot["remaining"]["period"]),
                         ("within_policy", "insufficient_at_snapshot", 5))
        self.assertEqual(self.state(), state_after_write)

    def test_unknown_spending_same_attempt_and_zero_estimate_are_not_spending_or_execution(self):
        self.seed()
        self.policy["models"][0]["cost"] = 25
        before = self.state()
        doc, snapshot = self.report(spent="unknown")
        self.assertEqual((doc["status"], doc["effective_remaining_budget"], snapshot["status"]),
                         ("insufficient_data", None, "enough_at_snapshot"))
        self.assertEqual(self.report(model="not-listed")[1]["reason"], "unknown_estimate")
        self.assertEqual(self.state(), before)
        self.writer.report(0, project="beta", task="B", attempt="new", units=25)
        self.assertEqual(self.writer.report(0, project="beta", task="B", attempt="new", units=25)["status"],
                         "already_reserved")
        self.assertEqual(self.report()[1]["status"], "insufficient_at_snapshot")
        self.policy["models"][0]["cost"] = 0
        self.assertEqual(self.report()[1]["status"], "enough_at_snapshot")
        self.assertEqual(self.report(task="unseen")[1]["status"], "incomplete")

    def test_exact_shared_and_private_scope_keys_and_mismatched_declarations(self):
        self.writer.report(0, project="beta", task="B", period="other", units=60)
        self.writer.report(0, project="alpha", task="B", period="dec", units=5)
        for kwargs, expected, missing, short in (
            ({}, {"task": 10, "project": 10, "period": 65}, [], ["task", "project"]),
            ({"task": "X"}, {"task": None, "project": 10, "period": 65}, ["task"], ["project"]),
            ({"project": "alpha"}, {"task": 65, "project": 65, "period": 65}, [], []),
        ):
            with self.subTest(kwargs=kwargs):
                _, snapshot = self.report(**kwargs)
                self.assertEqual((snapshot["remaining"], snapshot["missing_scopes"], snapshot["shortfall_scopes"]),
                                 (expected, missing, short))
        before = self.state()
        self.policy["project_budget"]["budget"] = 71
        _, snapshot = self.report()
        self.assertEqual((snapshot["status"], snapshot["reason"]), ("incomplete", "limit_conflict"))
        self.assertEqual(self.state(), before)

    def test_missing_empty_invalid_and_incompatible_store_never_initialized_or_migrated(self):
        missing = self.directory / "absent"
        self.assertEqual(self.report(directory=missing)[1]["status"], "incomplete")
        self.assertFalse(missing.exists())
        self.assertEqual(self.report()[1]["status"], "incomplete")
        self.assertFalse(self.db.exists())
        for data in (b"", b"not a budget ledger"):
            self.db.write_bytes(data)
            self.assertEqual(self.report()[1]["status"], "incomplete")
            self.assertEqual(self.db.read_bytes(), data)
        self.db.unlink()
        self.seed()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA user_version=9")
        before = self.state()
        self.assertEqual(self.report()[1]["status"], "incomplete")
        self.assertEqual(self.state(), before)

    def test_invalid_args_and_inputs_do_not_turn_an_ordinary_recommendation_into_a_check(self):
        flags = ("--reservation-snapshot", self.directory, "beta", "B", "dec")
        request = ("recommend", "routine", "--policy", self.file, "--all-budgets", "--spent", "0")
        with patch.object(Path, "read_text", side_effect=AssertionError):
            for args in ((*request, *flags), (*request, "--check-pair", "chosen", "medium", *flags, *flags),
                         (*request, "--check-pair", "chosen", "medium", *flags[:-1], "../dec")):
                with self.subTest(args=args):
                    self.assertEqual(run_cli(*args)[:2], (2, ""))
        self.policy["models"][0]["cost"] = True
        run = self.cli(*flags)
        self.assertEqual((run.returncode, run.stdout, self.db.exists()), (1, b"", False))

    def snapshot_in_process(self):
        code, out, err = run_cli("recommend", "development", "--policy", self.file, "--all-budgets",
                                 "--spent", "0", "--check-pair", "chosen", "medium", "--reservation-snapshot",
                                 self.directory, "beta", "B", "dec")
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)["reservation_snapshot"]

    def test_one_snapshot_while_writer_updates_all_three_balances(self):
        from project_controller import budget_ledger

        self.seed()
        original = budget_ledger._read_balance
        with closing(sqlite3.connect(self.db, isolation_level=None, timeout=0)) as writer:
            def read_then_stage_write(reader, budget):
                row = original(reader, budget)
                if budget.kind == "task":
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute("UPDATE budgets SET remaining=remaining-1 WHERE remaining>0")
                    # An ordinary writer can stage an update, but cannot commit between these reads.
                    with self.assertRaises(sqlite3.OperationalError):
                        writer.commit()
                return row

            with patch.object(budget_ledger, "_read_balance", read_then_stage_write):
                self.assertEqual(self.snapshot_in_process()["remaining"], {"task": 70, "project": 70, "period": 25})
            writer.commit()
        self.assertEqual(self.snapshot_in_process()["remaining"], {"task": 69, "project": 69, "period": 24})

    def test_reports_locked_malformed_or_unsupported_state_without_reservation(self):
        self.seed()
        with closing(sqlite3.connect(self.db, isolation_level=None)) as owner:
            owner.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.snapshot_in_process()["reason"], "ledger_unavailable_or_invalid")
            owner.rollback()
            owner.execute("UPDATE budgets SET remaining=1.5 WHERE kind='period'")
        before = self.state()
        report = self.snapshot_in_process()
        self.assertEqual((report["status"], report["reason"]), ("incomplete", "ledger_unavailable_or_invalid"))
        self.assertEqual(self.state(), before)
        self.policy["models"][0]["cost"] = 2 ** 63
        self.assertEqual(self.report()[1]["reason"], "unsupported_ledger_amount")
        self.policy["models"][0]["cost"] = 1
        self.policy["period_budget"]["budget"] = 2 ** 63
        self.assertEqual(self.report()[1]["reason"], "unsupported_ledger_amount")

    def test_archived_wal_not_opened_and_missing_sqlite_does_not_change_verdict(self):
        self.seed()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        with patch("sqlite3.connect", side_effect=AssertionError("Unsupported journal must not be opened")):
            self.assertEqual(self.snapshot_in_process()["status"], "incomplete")
        with patch.dict(sys.modules, {"sqlite3": None}):
            self.assertEqual(self.snapshot_in_process()["status"], "incomplete")
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.directory.iterdir()})

    def test_text_identifies_separate_observations_and_reports_all_three_balances(self):
        self.writer.report(0, project="alpha", task="A", units=45)
        run = self.cli("--reservation-snapshot", self.directory, "beta", "B", "dec", text=True)
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        for expected in (b"within_policy", b"Effective remaining budget: 70.", b"insufficient_at_snapshot",
                         b"task: unknown, project: unknown, period: 25", b"Nothing reserved."):
            self.assertIn(expected, run.stdout)
        self.assertNotIn(str(self.directory).encode(), run.stdout)


def check_capacity(case, other, held, estimate, beta_initialized):
    """Compare a real CLI report against starting limits minus independently applied holds."""
    from project_controller.budget_ledger import (
        Reservation,
        reserve_locally,
        scoped_budgets,
    )

    limits = (17, 50, 70)
    with tempfile.TemporaryDirectory() as state:
        alpha = scoped_budgets("alpha", "A", "dec", (70, 70, 70))
        case.assertEqual(reserve_locally(state, Reservation("alpha", "A", "dec", "one", other, alpha))
                         ["status"], "reserved")
        if beta_initialized:
            beta = scoped_budgets("beta", "B", "dec", limits)
            case.assertEqual(reserve_locally(state, Reservation("beta", "B", "dec", "two", held, beta))
                             ["status"], "reserved")
        file = Path(state) / "policy.json"
        file.write_text(json.dumps({"budget": 17, "project_budget": {"budget": 50, "spent": 0},
                                    "period_budget": {"budget": 70, "spent": 0},
                                    "models": [{"model": "chosen", "effort": "medium", "available": True,
                                                "cost": estimate}]}), encoding="utf-8")
        code, out, err = run_cli("recommend", "development", "--policy", file, "--all-budgets", "--spent", "0",
                                 "--check-pair", "chosen", "medium", "--reservation-snapshot", state,
                                 "beta", "B", "dec")
        case.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        case.assertEqual(report["status"], "within_policy" if estimate <= 17 else "outside_policy")
        snapshot = report["reservation_snapshot"]
        if beta_initialized:
            left = {"task": 17 - held, "project": 50 - held, "period": 70 - other - held}
            expected = "enough_at_snapshot" if estimate <= min(left.values()) else "insufficient_at_snapshot"
        else:
            left = {"task": None, "project": None, "period": 70 - other}
            expected = "insufficient_at_snapshot" if estimate > 70 - other else "incomplete"
        case.assertEqual((snapshot["remaining"], snapshot["status"]), (left, expected))


class SnapshotCapacityExamples(unittest.TestCase):
    def test_exact_capacity_follows_distinct_scope_limits_and_holds(self):
        for other, held, estimate, initialized in (
            (40, 0, 17, True), (40, 0, 18, True),
            (40, 16, 1, True), (40, 16, 2, True), (40, 17, 0, True),
            (40, 0, 30, False), (40, 0, 31, False), (0, 0, 0, False),
        ):
            with self.subTest(other=other, held=held, estimate=estimate, initialized=initialized):
                check_capacity(self, other, held, estimate, initialized)
