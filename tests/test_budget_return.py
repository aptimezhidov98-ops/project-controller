"""Public CLI checks for manual return of a claim-bound simulated reserve."""

import shutil
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing, contextmanager
from threading import Event
from unittest.mock import patch

import test_budget_reserve as budget_fixture
from test_claim_cli import OTHER_REV, REV, args
from test_plan_local import run_cli

from project_controller import budget_ledger, claim


class BudgetReturnTests(unittest.TestCase):
    def setUp(self):
        fixture = budget_fixture.BudgetReserveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.budget = fixture
        root = fixture.directory
        self.claims = root / "claim-scope"
        self.other = root / "other-scope"
        for directory in (self.claims, self.other):
            directory.mkdir(mode=0o700)
            self.claim(directory)
        self.bound = {"input_revision": REV, "claim_state_dir": self.claims}

    def claim(self, directory, **options):
        code, _, error = run_cli(*args(directory, attempt="one", **options))
        self.assertEqual((code, error), (0, ""))

    def return_options(self, **overrides):
        return {**self.bound, **overrides, "return": None, "confirm_stopped_no_spend": None}

    def test_exact_manual_return_uses_only_original_credit_and_never_resurrects(self):
        self.assertEqual(self.budget.report(0, **self.bound)["status"], "reserved")
        self.assertEqual(self.budget.report(4, **self.return_options())["reason"], "claim_not_closed")
        self.claim(self.claims, close=True)
        for override in ({"units": 44}, {"period": "next"}, {"input_revision": OTHER_REV},
                         {"claim_state_dir": self.other}, {"project": "other"}):
            with self.subTest(override=override):
                self.budget.report(4, **self.return_options(**override))
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [
                pool.submit(self.budget.report, 0, **self.return_options()) for _ in range(2)
            ]
            reports = [future.result(timeout=15) for future in outcomes]
        self.assertEqual(sorted(report["status"] for report in reports), ["already_returned", "returned"])
        self.assertTrue(all(report["remaining"] == {"task": 70, "project": 70, "period": 70} for report in reports))
        self.assertEqual(self.budget.report(4, **self.bound)["reason"], "reservation_returned")

    def test_legacy_record_cannot_be_upgraded_or_returned(self):
        self.budget.report(0)
        self.assertEqual(self.budget.report(4, **self.bound)["reason"], "reservation_binding_conflict")
        self.claim(self.claims, close=True)
        self.assertEqual(self.budget.report(4, **self.return_options())["reason"], "reservation_binding_conflict")
        self.assertEqual(self.budget.report(0)["remaining"], {"task": 25, "project": 25, "period": 25})

    def test_closed_claim_keeps_credit_reserved_until_explicit_return(self):
        rival = {"project": "other", "claim_state_dir": self.other, "input_revision": REV, "units": 40}
        self.assertEqual(self.budget.report(0, **self.bound)["status"], "reserved")
        self.claim(self.claims, close=True)
        claim = self.claims / "claims-v1.json"
        ledger = self.budget.directory / "budget-reservations-v1.sqlite3"
        before = (claim.read_bytes(), ledger.read_bytes())

        # A fresh process sees the reserve but no active claim. Replaying a
        # reserve must not reopen the claim or release an unconfirmed expense.
        for _ in range(2):
            self.assertEqual(self.budget.report(4, **self.bound)["reason"], "claim_not_active")
            self.assertEqual(self.budget.report(4, **rival)["blocked_scopes"], ["period"])
            self.assertEqual((claim.read_bytes(), ledger.read_bytes()), before)

        self.assertEqual(self.budget.report(0, **self.return_options())["status"], "returned")
        self.assertEqual(self.budget.report(0, **rival)["remaining"]["period"], 30)
        self.assertEqual(claim.read_bytes(), before[0])

    def test_missing_confirmation_and_cross_project_registry_reuse_fail_closed(self):
        unconfirmed = self.budget.cli(**{**self.bound, "return": None})
        self.assertEqual((unconfirmed.returncode, unconfirmed.stdout), (2, b""))
        self.budget.report(0, **self.bound)
        refused = self.budget.report(4, **{**self.bound, "project": "other", "units": 5})
        self.assertEqual(refused["reason"], "registry_binding_conflict")
        self.assertEqual(self.budget.report(4)["reason"], "reservation_binding_conflict")

    def test_new_binding_keeps_legacy_data_and_existing_replays(self):
        old = self.budget.report(0, project="legacy", units=10)
        self.assertEqual(old["remaining"]["period"], 60)
        self.budget.report(0, **self.bound)
        self.claim(self.claims, close=True)
        self.assertEqual(self.budget.report(0, **self.return_options())["remaining"]["period"], 60)
        self.assertEqual(self.budget.report(0, project="legacy", units=10)["status"], "already_reserved")
        self.assertEqual(self.budget.report(4, **self.return_options(project="legacy", units=10))["reason"],
                         "reservation_binding_conflict")

    def test_recreated_directory_is_not_the_same_bound_registry(self):
        self.budget.report(0, **self.bound)
        original = self.claims.with_name("original-scope")
        self.claims.rename(original)
        shutil.copytree(original, self.claims)
        self.claim(self.claims, close=True)
        self.assertEqual(self.budget.report(4, **self.return_options())["reason"], "reservation_binding_conflict")

    def test_missing_budget_balance_does_not_apply_partial_return(self):
        self.budget.report(0, **self.bound)
        self.claim(self.claims, close=True)
        path = self.budget.directory / "budget-reservations-v1.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM budgets WHERE kind='period'")
        before = path.read_bytes()
        refused = self.budget.cli(**self.return_options())
        self.assertEqual((refused.returncode, refused.stdout, path.read_bytes()), (1, b"", before))

    def test_unknown_claim_and_return_without_ledger_write_nothing(self):
        unknown = self.budget.report(4, **{**self.bound, "attempt": "unknown"})
        self.assertEqual(unknown["reason"], "claim_not_active")
        self.claim(self.claims, close=True)
        missing = self.budget.report(4, **self.return_options())
        self.assertEqual(missing["reason"], "reservation_binding_conflict")
        self.assertFalse((self.budget.directory / "budget-reservations-v1.sqlite3").exists())

    def test_return_waits_for_registry_lock_during_a_slow_cooperating_transaction(self):
        self.budget.report(0, **self.bound)
        self.claim(self.claims, close=True)
        request = budget_ledger.Reservation("demo", "A", "dec", "one", 45, (
            budget_ledger.Budget("task", "demo", "A", 70),
            budget_ledger.Budget("project", "demo", "", 70),
            budget_ledger.Budget("period", "", "dec", 70),
        ))
        binding = budget_ledger.ClaimBinding(str(self.claims), REV)
        acquired_call = Event()
        lock = claim.history_lock

        @contextmanager
        def observed_lock(*args, **kwargs):
            acquired_call.set()
            with lock(*args, **kwargs):
                yield

        with ThreadPoolExecutor(max_workers=1) as pool:
            with lock(self.claims / "claims-v1.json"), patch.object(claim, "history_lock", observed_lock):
                result = pool.submit(budget_ledger.reserve_locally, str(self.budget.directory), request,
                                     binding=binding, returning=True)
                self.assertTrue(acquired_call.wait(timeout=5))
                with self.assertRaises(FutureTimeout):
                    result.result(timeout=0.5)
            self.assertEqual(result.result(timeout=5)["status"], "returned")
        self.assertEqual(self.budget.report(0, **self.return_options())["status"], "already_returned")

    def test_return_write_failure_rolls_back_credit_and_return_marker(self):
        self.budget.report(0, **self.bound)
        self.claim(self.claims, close=True)
        request = budget_ledger.Reservation("demo", "A", "dec", "one", 45, (
            budget_ledger.Budget("task", "demo", "A", 70),
            budget_ledger.Budget("project", "demo", "", 70),
            budget_ledger.Budget("period", "", "dec", 70),
        ))
        binding = budget_ledger.ClaimBinding(str(self.claims), REV)
        credit = budget_ledger._return_credit

        def fail_before_commit(db, selected, units, *, returned):
            self.assertEqual(credit(db, selected, units, returned=returned)["status"], "returned")
            raise sqlite3.OperationalError("simulated failure before return commit")

        with (patch("project_controller.budget_ledger._return_credit", fail_before_commit),
              self.assertRaises(sqlite3.OperationalError)):
            budget_ledger.reserve_locally(str(self.budget.directory), request, binding=binding, returning=True)
        recovered = self.budget.report(0, **self.return_options())
        self.assertEqual((recovered["status"], recovered["remaining"]),
                         ("returned", {"task": 70, "project": 70, "period": 70}))
