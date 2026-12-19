"""Public PC-SIM-02 CLI: independent receipts survive interrupted coordinators."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "rehearse_coordinator_restart.py"


class RestartCoordinatorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.invoke(0, "init")

    def command(self, *args):
        return [sys.executable, "-B", str(EXAMPLE), "--directory", str(self.directory), *args]

    def invoke(self, code, *args):
        result = subprocess.run(self.command(*args), capture_output=True, check=False, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        if code == 75:
            self.assertEqual((result.stdout, result.stderr), (b"", b""))
            return None
        report = json.loads(result.stdout)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(report["authorization"], "not_evaluated")
        self.assertTrue(report["reason"])
        self.assertTrue(report["next_action"])
        return report

    def fake_sql(self, statement, params=()):
        with closing(sqlite3.connect(self.directory / "fake.sqlite3")) as connection, connection:
            connection.execute(statement, params)

    def test_interruption_after_persisted_fake_accept_and_competing_restart(self):
        self.invoke(75, "submit", "A", "--interrupt-after-accept")
        with closing(sqlite3.connect(self.directory / "fake.sqlite3")) as fake:
            self.assertEqual(fake.execute("SELECT phase FROM receipts ORDER BY rowid").fetchall(),
                             [("sent",), ("accepted",)])
            self.assertEqual(fake.execute("SELECT count(*) FROM submissions").fetchone(), (1,))
        with closing(sqlite3.connect(self.directory / "coordinator.sqlite3")) as coordinator:
            self.assertEqual(coordinator.execute("SELECT event FROM facts ORDER BY event").fetchall(),
                             [("prepared",), ("reserved",)])
        with subprocess.Popen(self.command("submit", "A"), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as first, \
             subprocess.Popen(self.command("submit", "A"), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as second:
            for process in (first, second):
                out, err = process.communicate(timeout=15)
                self.assertEqual((process.returncode, err), (0, b""))
                report = json.loads(out)
                self.assertEqual((report["status"], report["submissions"]), ("accepted", 1))
        before = self.invoke(0, "inspect", "A")
        self.fake_sql("INSERT INTO receipts SELECT * FROM receipts WHERE task = ?", ("A",))
        self.assertEqual(self.invoke(0, "inspect", "A"), before)
        self.fake_sql("INSERT INTO receipts SELECT id, task, ?, attempt, phase, digest FROM receipts "
                      "WHERE task = ? AND phase = ?", ("b" * 64, "A", "accepted"))
        invalid = self.invoke(4, "submit", "A")
        self.assertEqual((invalid["reason"], invalid["submissions"]), ("contradictory_receipts", 1))

        with subprocess.Popen(self.command("submit", "D"), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as first, \
             subprocess.Popen(self.command("submit", "D"), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as second:
            for process in (first, second):
                out, err = process.communicate(timeout=15)
                self.assertIn(process.returncode, (0, 4), err)
                self.assertEqual(json.loads(out)["authorization"], "not_evaluated")
        self.assertEqual(self.invoke(0, "inspect", "D")["submissions"], 1)

    def test_missing_and_contradictory_receipts_never_retry(self):
        self.invoke(75, "submit", "A", "--interrupt-before-fake")
        unknown = self.invoke(4, "submit", "A")
        self.assertEqual((unknown["reason"], unknown["submissions"]), ("receipt_missing", 0))
        self.fake_sql("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                      ("wrong-id", "A", "b" * 64, unknown["attempt"], "accepted", None))
        invalid = self.invoke(4, "submit", "A")
        self.assertEqual((invalid["reason"], invalid["submissions"]), ("contradictory_receipts", 0))

    def test_dependencies_require_exact_current_artifacts_after_restart(self):
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)
        self.invoke(4, "submit", "A", "--lose-reply")
        self.invoke(0, "complete", "A")
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)
        candidate = self.directory / "candidate-A.py"
        original = candidate.read_bytes()
        candidate.write_bytes(b"import fractions\n")
        self.assertEqual(self.invoke(3, "review", "A")["reason"], "artifact_mismatch")
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)
        candidate.write_bytes(original)
        self.assertEqual(self.invoke(0, "review", "A")["status"], "verified")
        candidate.write_bytes(b"import fractions\n")
        stale = self.invoke(3, "submit", "B")
        self.assertEqual((stale["reason"], stale["submissions"]), ("predecessor_not_verified", 0))
        candidate.write_bytes(original)
        self.assertEqual(self.invoke(0, "submit", "B")["submissions"], 1)
        self.assertEqual(self.invoke(3, "submit", "C")["submissions"], 0)
        self.invoke(0, "complete", "B")
        self.invoke(0, "review", "B")
        self.assertEqual(self.invoke(0, "submit", "C")["submissions"], 1)

    def test_reassignment_keeps_retired_receipts_out_of_current_attempt(self):
        self.invoke(0, "submit", "A")
        self.invoke(0, "complete", "A")
        first = self.invoke(0, "review", "A")
        replacement = self.invoke(0, "reassign", "A")
        self.assertNotEqual(first["attempt"], replacement["attempt"])
        self.assertNotEqual(first["revision"], replacement["revision"])
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)
        self.invoke(75, "submit", "A", "--interrupt-before-fake")
        self.fake_sql("INSERT INTO receipts SELECT * FROM receipts WHERE task = ? AND attempt = ? AND phase = ?",
                      ("A", first["attempt"], "result_received"))
        unknown = self.invoke(4, "submit", "A")
        self.assertEqual((unknown["reason"], unknown["submissions"]), ("receipt_missing", 1))
        self.assertGreater(unknown["ignored_other_attempt_receipts"], 0)

    def test_exact_forbidden_result_never_allows_submission_of_dependents(self):
        self.invoke(0, "submit", "A")
        (self.directory / "candidate-A.py").write_bytes(b"from pkg.ui import forbidden\n")
        self.invoke(0, "complete", "A")
        plan_path = self.directory / "plan.json"
        before = plan_path.read_bytes(), plan_path.stat().st_mtime_ns
        review = self.invoke(3, "review", "A")
        self.assertEqual((plan_path.read_bytes(), plan_path.stat().st_mtime_ns), before)
        self.assertEqual(review["reason"], "gate_not_verified")
        self.assertNotIn("verified", review["observed_facts"])
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)
