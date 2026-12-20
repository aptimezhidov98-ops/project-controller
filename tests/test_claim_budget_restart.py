"""Offline composition rehearsal: a claim and a budget are separate local facts."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_claim_cli import OTHER_REV, REV, args

_ROOT = Path(__file__).resolve().parents[1]
_CLI = (sys.executable, "-B", "-m", "project_controller")
_PROJECT = "first-project"
_ATTEMPT = "first"
_LEFT = {"task": 25, "project": 25, "period": 25}

# A disposable coordinator calls the real public CLI and exits without forwarding a receipt.
_STOP_AFTER_COMMANDS = """
import json
import os
import subprocess
import sys

for options in json.loads(sys.argv[1]):
    child = subprocess.run([sys.executable, "-B", "-m", "project_controller", *options],
                           capture_output=True, check=True, timeout=15)
    receipt = json.loads(child.stdout)
    if child.stderr or receipt["status"] != "reserved" or receipt["authorization"] != "not_evaluated":
        raise RuntimeError("The fixture did not reach the reserved state.")
os._exit(73)
"""


class ClaimBudgetRestartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.claims = root / _PROJECT
        self.budgets = root / "shared-budget"
        self.claims.mkdir(mode=0o700)
        self.budgets.mkdir(mode=0o700)

    def cli(self, options, code=0):
        response = subprocess.run((*_CLI, *options), cwd=_ROOT, capture_output=True, timeout=15, check=False)
        self.assertEqual((response.returncode, response.stderr), (code, b""))
        receipt = json.loads(response.stdout)
        self.assertEqual(receipt["authorization"], "not_evaluated")
        return receipt

    def budget_options(self, attempt=_ATTEMPT, project=_PROJECT):
        return ["budget-reserve", "--state-dir", str(self.budgets), "--project", project,
                "--task", "A", "--period", "dec", "--attempt", attempt, "--units", "45",
                "--task-limit", "70", "--project-limit", "70", "--period-limit", "70"]

    def stop_after(self, *commands):
        response = subprocess.run((sys.executable, "-B", "-c", _STOP_AFTER_COMMANDS, json.dumps(commands)),
                                  cwd=_ROOT, capture_output=True, timeout=35, check=False)
        self.assertEqual((response.returncode, response.stdout, response.stderr), (73, b"", b""))

    def resume_exact(self, *, revision=REV, attempt=_ATTEMPT, inspect_code=0):
        # The rehearsal caller supplies the pinned identity. Budget v1 does not validate revisions.
        observed = self.cli(args(self.claims, revision=revision, attempt=attempt, inspect=True), inspect_code)
        if observed["status"] != "active":
            return observed["status"], None
        self.assertEqual((observed["task_id"], observed["input_revision"], observed["attempt_id"]),
                         ("A", revision, attempt))
        budget = self.cli(self.budget_options(attempt))
        self.assertEqual(budget["accounting"], "simulation_only")
        return observed["status"], budget

    def test_restart_after_claim_only_records_one_reservation(self):
        self.stop_after(args(self.claims))
        self.assertEqual(list(self.budgets.iterdir()), [])
        state, budget = self.resume_exact()
        self.assertEqual((state, budget["status"], budget["remaining"]), ("active", "reserved", _LEFT))
        state, budget = self.resume_exact()
        self.assertEqual((state, budget["status"], budget["remaining"]), ("active", "already_reserved", _LEFT))

    def test_restart_after_both_writes_without_receipt_reuses_reservation(self):
        self.stop_after(args(self.claims), self.budget_options())
        ledger, = self.budgets.iterdir()
        claim_file = self.claims / "claims-v1.json"
        before = (ledger.read_bytes(), claim_file.read_bytes())
        state, budget = self.resume_exact()
        self.assertEqual((state, budget["status"], budget["remaining"]), ("active", "already_reserved", _LEFT))
        self.assertEqual((ledger.read_bytes(), claim_file.read_bytes()), before)

    def test_wrong_revision_wrong_attempt_and_closed_claim_do_not_create_budget(self):
        self.stop_after(args(self.claims))
        for selection in ({"revision": OTHER_REV}, {"attempt": "other"}):
            with self.subTest(selection=selection):
                self.assertEqual(self.resume_exact(inspect_code=3, **selection), ("conflict", None))
                self.assertEqual(list(self.budgets.iterdir()), [])
        self.assertEqual(self.cli(args(self.claims, close=True))["status"], "closed")
        self.assertEqual(self.resume_exact(), ("closed", None))
        self.assertEqual(list(self.budgets.iterdir()), [])

    def test_confirmed_close_and_its_replay_do_not_change_either_projects_budget(self):
        second_project = "second-project"
        other_claims = self.claims.parent / second_project
        other_claims.mkdir(mode=0o700)
        self.stop_after(args(self.claims), self.budget_options())
        self.cli(args(other_claims))
        self.assertEqual(self.cli(self.budget_options(project=second_project), 4)["blocked_scopes"], ["period"])
        ledger, = self.budgets.iterdir()
        before = ledger.read_bytes()

        closed = self.cli(args(self.claims, close=True))
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(self.cli(args(self.claims, close=True))["status"], "already_closed")
        self.assertEqual(self.cli(args(other_claims, inspect=True))["status"], "active")
        replay = self.cli(self.budget_options())
        self.assertEqual((replay["status"], replay["remaining"]), ("already_reserved", _LEFT))
        self.assertEqual(self.cli(self.budget_options(project=second_project), 4)["blocked_scopes"], ["period"])
        self.assertEqual(ledger.read_bytes(), before)

        # The serialized close result alone cannot identify its project's budget.
        other_closed = self.cli(args(other_claims, close=True))
        self.assertEqual(other_closed, closed)
        self.assertEqual(ledger.read_bytes(), before)
