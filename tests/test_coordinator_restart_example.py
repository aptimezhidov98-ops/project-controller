"""Public PC-SIM-02 CLI: independent receipts survive interrupted coordinators."""

import hashlib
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

    def command(self, *args, directory=None):
        root = self.directory if directory is None else directory
        return [sys.executable, "-B", str(EXAMPLE), "--directory", str(root), *args]

    def invoke(self, code, *args, directory=None):
        result = subprocess.run(self.command(*args, directory=directory),
                                capture_output=True, check=False, timeout=15)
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

    def assert_passive_inspect(self, code, directory=None):
        root = self.directory if directory is None else directory

        def snapshot():
            return {p.relative_to(root): (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in root.rglob("*") if p.is_file()}

        before = snapshot()
        report = self.invoke(code, "inspect", "A", directory=root)
        self.assertEqual(snapshot(), before)
        return report

    def _receiver_rows(self, directory=None):
        root = self.directory if directory is None else directory
        with closing(sqlite3.connect(f"{(root / 'fake.sqlite3').as_uri()}?mode=ro", uri=True)) as db:
            return tuple(db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                         for table in ("submissions", "receipts"))

    def _receiver_command(self, revision, generation):
        # Exercise the receiver itself, independent of the coordinator's send claim.
        script = ("import sys; from pathlib import Path; "
                  "sys.path.insert(0, sys.argv[1]); "
                  "from rehearse_coordinator_restart import Fixture, Ticket; "
                  "Fixture(Path(sys.argv[2])).submit_fake(Ticket('A', sys.argv[3], 'A-1'), sys.argv[4])")
        return [sys.executable, "-B", "-c", script, str(EXAMPLE.parent), str(self.directory),
                revision, generation]

    def _ready_snapshot(self, directory=None, flag="--interrupt-after-ready"):
        root = self.directory if directory is None else directory
        self.invoke(75, "submit", "A", flag, directory=root)
        ledger = root / "coordinator.sqlite3"
        with closing(sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True)) as db:
            revision, generation = db.execute(
                "SELECT revision, generation FROM attempts WHERE task='A' AND attempt='A-1'").fetchone()
        return ledger, ledger.read_bytes(), revision, generation

    def _competing_submits(self, directory=None):
        command = self.command("submit", "A", directory=directory)
        with (subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first,
              subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as second):
            reports = []
            for process in (first, second):
                out, err = process.communicate(timeout=15)
                self.assertEqual(err, b"")
                reports.append((process.returncode, json.loads(out)))
            return reports

    def test_restored_ready_does_not_duplicate_receiver_submission(self):
        self.invoke(0, "init")
        ledger, saved, revision, _ = self._ready_snapshot()
        self.invoke(4, "submit", "A", "--lose-reply")
        before = self._receiver_rows()
        ledger.write_bytes(saved)
        observed = self.assert_passive_inspect(0)
        self.assertEqual((observed["status"], observed["revision"], observed["attempt"]),
                         ("accepted", revision, "A-1"))
        reports = self._competing_submits()
        self.assertEqual(len(reports), 2)
        for code, report in reports:
            self.assertEqual((code, report["status"], report["submissions"]), (0, "accepted", 1))
        self.assertEqual(self._receiver_rows(), before)
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)
        self.assertEqual(self.invoke(0, "submit", "D")["submissions"], 1)
        self.invoke(0, "complete", "A")
        self.assertEqual(self.invoke(0, "review", "A")["status"], "verified")
        self.assertEqual(self.invoke(0, "submit", "B")["submissions"], 1)

    def test_receiver_serializes_exact_registration_and_replay(self):
        self.invoke(0, "init")
        _, _, revision, generation = self._ready_snapshot()
        command = self._receiver_command(revision, generation)
        with (subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first,
              subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as second):
            for process in (first, second):
                self.assertEqual(process.communicate(timeout=15), (b"", b""))
                self.assertEqual(process.returncode, 0)
        before = self._receiver_rows()
        self.assertEqual(len(before[0]), 1)
        self.assertEqual(len(before[1]), 2)
        completed = self.invoke(0, "complete", "A")
        self.assertEqual(completed["status"], "result_received")
        after_result = self._receiver_rows()
        self.assertEqual(len(after_result[1]), 3)
        repeated = subprocess.run(command, capture_output=True, timeout=15, check=False)
        self.assertEqual((repeated.returncode, repeated.stderr), (0, b""))
        self.assertEqual(self._receiver_rows(), after_result)

    def test_receiver_nonempty_incompatible_registration_never_writes(self):
        for case in ("revision", "generation", "incomplete", "missing", "duplicate"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                self.directory = Path(directory)
                self.invoke(0, "init")
                _, _, revision, generation = self._ready_snapshot()
                self.invoke(0, "submit", "A")
                if case == "revision":
                    revision = "b" * 64
                elif case == "generation":
                    generation = "old-generation"
                elif case == "incomplete":
                    self.fake_sql("DELETE FROM receipts WHERE phase='accepted'")
                elif case == "missing":
                    self.fake_sql("DELETE FROM receipts")
                else:
                    self.fake_sql("INSERT INTO submissions SELECT * FROM submissions")
                before = self._receiver_rows()
                result = subprocess.run(self._receiver_command(revision, generation),
                                        capture_output=True, timeout=15, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self._receiver_rows(), before)

    def test_restored_ready_with_uncertain_receiver_never_dispatches(self):
        for case, reason in (("revision", "contradictory_receipts"), ("generation", "contradictory_receipts"),
                             ("incomplete", "receipt_missing"), ("missing", "receipt_missing"),
                             ("duplicate", "contradictory_receipts"), ("receipts_only", "contradictory_receipts")):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                self.directory = Path(directory)
                self.invoke(0, "init")
                ledger, saved, _, _ = self._ready_snapshot()
                self.invoke(0, "submit", "A")
                if case == "revision":
                    self.fake_sql("UPDATE submissions SET revision=?", ("b" * 64,))
                    self.fake_sql("UPDATE receipts SET revision=?", ("b" * 64,))
                elif case == "generation":
                    self.fake_sql("UPDATE receipts SET id=phase || ':old-generation'")
                elif case == "incomplete":
                    self.fake_sql("DELETE FROM receipts WHERE phase='accepted'")
                elif case == "missing":
                    self.fake_sql("DELETE FROM receipts")
                elif case == "duplicate":
                    self.fake_sql("INSERT INTO submissions SELECT * FROM submissions")
                else:
                    self.fake_sql("DELETE FROM submissions")
                ledger.write_bytes(saved)
                before = self._receiver_rows()
                observed = self.assert_passive_inspect(4)
                self.assertEqual(observed["reason"], reason)
                for _ in range(2):
                    unknown = self.invoke(4, "submit", "A")
                    self.assertEqual((unknown["status"], unknown["reason"]), ("unknown", reason))
                    self.assertNotIn("accepted", unknown["observed_facts"])
                    self.assertEqual(self._receiver_rows(), before)
                self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)

    def test_receiver_conflict_at_send_boundary_is_not_confirmed_acceptance(self):
        # Establish incompatible receiver history only after the actual
        # coordinator precheck and send claim, immediately before registration.
        script = """
import sys
sys.path.insert(0, sys.argv[1])
from rehearse_coordinator_restart import Fixture, main
original = Fixture.submit_fake
def submit_with_prior_receiver(self, ticket, generation):
    original(self, ticket, "other-generation")
    return original(self, ticket, generation)
Fixture.submit_fake = submit_with_prior_receiver
sys.argv = ["rehearsal", "--directory", sys.argv[2], "submit", "A", sys.argv[3]]
raise SystemExit(main())
"""
        for flag in ("--interrupt-after-accept", "--lose-reply"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as directory:
                self.directory = Path(directory)
                self.invoke(0, "init")
                result = subprocess.run([sys.executable, "-B", "-c", script, str(EXAMPLE.parent),
                                         str(self.directory), flag],
                                        capture_output=True, timeout=15, check=False)
                self.assertEqual((result.returncode, result.stderr), (4, b""))
                report = json.loads(result.stdout)
                self.assertEqual((report["status"], report["reason"], report["submissions"]),
                                 ("unknown", "contradictory_receipts", 1))
                self.assertNotIn("accepted", report["observed_facts"])
                self.assertNotIn("sent", report["observed_facts"])
                before = self._receiver_rows()
                self.assertEqual((len(before[0]), len(before[1])), (1, 2))
                self.assertEqual(self.invoke(4, "submit", "A")["reason"], "contradictory_receipts")
                self.assertEqual(self._receiver_rows(), before)

    def test_reconcile_contradictory_history_is_all_or_none(self):
        self.invoke(0, "init")
        ledger, saved, revision, _ = self._ready_snapshot()
        self.invoke(0, "submit", "A")
        ledger.write_bytes(saved)
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute("INSERT INTO facts VALUES (?, ?, ?, ?, ?, ?)",
                       ("A", revision, "A-1", "accepted", "not_a_receipt", None))
        before = self._receiver_rows()
        self.assertEqual(self.assert_passive_inspect(4)["reason"], "contradictory_receipts")
        unknown = self.invoke(4, "submit", "A")
        self.assertEqual(unknown["reason"], "contradictory_receipts")
        self.assertNotIn("sent", unknown["observed_facts"])
        self.assertEqual(self._receiver_rows(), before)
        with closing(sqlite3.connect(ledger)) as db:
            self.assertEqual(db.execute("SELECT state FROM attempts WHERE task='A'").fetchall(), [("unknown",)])

    def test_restored_prepared_and_budget_reserved_reconcile_without_new_budget(self):
        for flag in ("--interrupt-after-intent", "--interrupt-after-ready"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as directory:
                self.directory = Path(directory)
                project, shared = self.budgeted_fixture()
                ledger, saved, revision, _ = self._ready_snapshot(project, flag)
                self.invoke(0, "submit", "A", directory=project)
                records = self._receiver_rows(project)
                budget, = shared.glob("*.sqlite3")
                budget_snapshot = budget.read_bytes(), budget.stat().st_mtime_ns
                ledger.write_bytes(saved)
                self.assertEqual(self.assert_passive_inspect(0, project)["status"], "accepted")
                reports = self._competing_submits(project)
                self.assertEqual(len(reports), 2)
                for code, report in reports:
                    self.assertEqual((code, report["revision"], report["submissions"]), (0, revision, 1))
                self.assertEqual(self._receiver_rows(project), records)
                self.assertEqual((budget.read_bytes(), budget.stat().st_mtime_ns), budget_snapshot)
                self.assert_budget_debited_once(shared)

    def test_restart_inspects_verified_result_without_repeating_work(self):
        project, shared = self.budgeted_fixture()
        self.invoke(0, "submit", "A", directory=project)
        result = self.invoke(0, "complete", "A", directory=project)
        self.assertEqual(self.assert_passive_inspect(0, project), result)
        reviewed = self.invoke(0, "review", "A", directory=project)
        self.assertEqual((reviewed["status"], reviewed["next_action"], reviewed["submissions"]),
                         ("verified", "evaluate_dependents", 1))
        ledger, = shared.iterdir()
        balance = ledger.read_bytes(), ledger.stat().st_mtime_ns
        for _ in range(2):
            self.assertEqual(self.assert_passive_inspect(0, project), reviewed)
        self.assertEqual((ledger.read_bytes(), ledger.stat().st_mtime_ns), balance)
        self.assertEqual(self.invoke(0, "submit", "B", directory=project)["submissions"], 1)

    def test_inspect_rechecks_current_candidate_and_review_not_just_journal(self):
        self.invoke(0, "init")
        self.invoke(0, "submit", "A")
        self.invoke(0, "complete", "A")
        reviewed = self.invoke(0, "review", "A")
        candidate = self.directory / "candidate-A.py"
        original = candidate.read_bytes()
        candidate.write_bytes(b"import fractions\n")
        invalid = self.assert_passive_inspect(3)
        self.assertEqual((invalid["status"], invalid["next_action"]), ("blocked", "recheck_result"))
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)
        self.assertEqual(self.invoke(0, "submit", "D")["submissions"], 1)
        candidate.write_bytes(original)
        self.assertEqual(self.assert_passive_inspect(0), reviewed)

        plan = self.directory / "plan.json"
        initial = plan.read_bytes()
        for change in ("missing", "stale"):
            with self.subTest(change=change):
                document = json.loads(initial)
                task = document["tasks"][0]
                if change == "missing":
                    del task["review"]
                else:
                    task["review"]["artifact_sha256"] = "b" * 64
                self._publish_fixture_plan(document)
                report = self.assert_passive_inspect(3)
                self.assertEqual((report["status"], report["next_action"], report["submissions"]),
                                 ("blocked", "recheck_result", 1))
                self.assertEqual(report["observed_facts"], reviewed["observed_facts"])

    def test_inspect_new_attempt_does_not_inherit_retired_review(self):
        self.invoke(0, "init")
        for command in ("submit", "complete", "review", "reassign", "submit"):
            self.invoke(0, command, "A")
        pending = self.invoke(0, "complete", "A")
        self.assertEqual((pending["attempt"], pending["status"], pending["next_action"]),
                         ("A-2", "result_received", "review"))
        self.assertEqual(self.assert_passive_inspect(0), pending)
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)

        # A mixed pair (new result, old review) is not evidence of a reviewed new attempt.
        document = json.loads((self.directory / "plan.json").read_bytes())
        result = document["tasks"][0]["result"]
        result.update(assignment_id=pending["attempt"], input_revision=pending["revision"])
        self._publish_fixture_plan(document)
        ambiguous = self.assert_passive_inspect(3)
        self.assertEqual((ambiguous["status"], ambiguous["next_action"]), ("blocked", "recheck_result"))
        reviewed = self.invoke(0, "review", "A")
        self.assertEqual(self.assert_passive_inspect(0), reviewed)

    def test_inspect_missing_terminal_receipt_does_not_restore_verification(self):
        self.invoke(0, "init")
        self.invoke(0, "submit", "A")
        self.invoke(0, "complete", "A")
        self.invoke(0, "review", "A")
        self.fake_sql("DELETE FROM receipts WHERE phase=?", ("result_received",))
        unknown = self.assert_passive_inspect(4)
        self.assertEqual((unknown["status"], unknown["next_action"], unknown["submissions"]),
                         ("unknown", "reconcile", 1))

    def test_inspect_after_interruption_observes_without_recording_or_resending(self):
        self.invoke(0, "init")
        self.invoke(75, "submit", "A", "--interrupt-after-accept")
        observed = self.assert_passive_inspect(0)
        self.assertEqual((observed["status"], observed["submissions"]), ("accepted", 1))
        self.assertNotIn("accepted", observed["observed_facts"])
        self.assertEqual(self.invoke(0, "submit", "A")["submissions"], 1)

    def _publish_fixture_plan(self, document):
        current = json.dumps(document, sort_keys=True).encode("utf-8")
        (self.directory / "plan.json").write_bytes(current)
        with closing(sqlite3.connect(self.directory / "coordinator.sqlite3")) as db, db:
            db.execute("UPDATE pin SET sha=?", (hashlib.sha256(current).hexdigest(),))

    def test_interrupted_plan_publication_requires_manual_reconciliation(self):
        self.invoke(0, "init")
        self.invoke(0, "submit", "A")
        self.invoke(0, "complete", "A")
        plan = self.directory / "plan.json"
        document = json.loads(plan.read_bytes())
        document["tasks"][0]["assignment_id"] = "A-2"
        # Publish only the new bytes, as if the process stopped before updating the pin.
        proposed = self.directory / "proposed.json"
        proposed.write_text(json.dumps(document), encoding="utf-8")
        proposed.replace(plan)
        paths = (plan, self.directory / "coordinator.sqlite3", self.directory / "fake.sqlite3",
                 self.directory / "claims" / "claims-v1.json")
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        for operation, task in (("submit", "B"), ("reassign", "A"), ("inspect", "A")):
            with self.subTest(operation=operation):
                result = self.invoke(4, operation, task)
                self.assertEqual((result["status"], result["reason"], result["next_action"]),
                                 ("unknown", "plan_pin_mismatch", "reconcile_plan_manually"))
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], before)

    def test_malformed_expected_plan_pin_is_invalid_evidence(self):
        self.invoke(0, "init")
        ledger = self.directory / "coordinator.sqlite3"
        with closing(sqlite3.connect(ledger)) as connection, connection:
            connection.execute("UPDATE pin SET sha = ?", ("not-a-pin",))
        result = self.invoke(1, "inspect", "A")
        self.assertEqual((result["status"], result["reason"]),
                         ("invalid", "unavailable_or_invalid_fixture"))

    def test_interruption_after_persisted_fake_accept_and_competing_restart(self):
        self.invoke(0, "init")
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

    def test_private_directories_do_not_share_same_identity_after_restart(self):
        self.invoke(0, "init")
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory)
            self.invoke(0, "init", directory=other)
            self.invoke(75, "submit", "A", "--interrupt-after-accept")

            unaffected = self.invoke(3, "inspect", "A", directory=other)
            self.assertEqual((unaffected["reason"], unaffected["submissions"]), ("claim_not_active", 0))
            restarted = self.invoke(0, "submit", "A")
            other_attempt = self.invoke(0, "submit", "A", directory=other)
            for report in (restarted, other_attempt):
                self.assertEqual((report["status"], report["submissions"]), ("accepted", 1))
            self.assertEqual((restarted["revision"], restarted["attempt"]),
                             (other_attempt["revision"], other_attempt["attempt"]))

            self.invoke(0, "complete", "A")
            self.assertEqual(self.invoke(0, "review", "A")["status"], "verified")
            self.assertEqual(self.invoke(0, "submit", "B")["submissions"], 1)
            blocked = self.invoke(3, "submit", "B", directory=other)
            self.assertEqual((blocked["reason"], blocked["submissions"]), ("plan_not_ready", 0))
            self.assertEqual(self.invoke(0, "inspect", "A", directory=other), other_attempt)

    def _budget_reserve(self, ledger, project, units):
        # The rehearsal caller explicitly reserves; the fake itself never spends.
        command = [sys.executable, "-B", "-m", "project_controller", "budget-reserve",
                   "--state-dir", str(ledger), "--project", project, "--task", "A",
                   "--period", "dec", "--attempt", "A-1", "--units", str(units),
                   "--task-limit", "70", "--project-limit", "70", "--period-limit", "70"]
        result = subprocess.run(command, cwd=EXAMPLE.parent.parent, capture_output=True, timeout=15, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        receipt = json.loads(result.stdout)
        self.assertEqual((receipt["accounting"], receipt["authorization"]), ("simulation_only", "not_evaluated"))
        return receipt

    def test_budgeted_projects_make_at_most_one_submission_when_only_one_fits(self):
        root = self.directory / "budgeted"
        root.mkdir()
        shared = root / "shared"
        shared.mkdir()
        projects = [root / "alpha", root / "beta"]
        for project in projects:
            project.mkdir()
            self.invoke(0, "init", "--budget-dir", str(shared), "--budget-project", project.name,
                        directory=project)
        with subprocess.Popen(self.command("submit", "A", directory=projects[0]), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as first, \
             subprocess.Popen(self.command("submit", "A", directory=projects[1]), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as second:
            reports = []
            for process in (first, second):
                out, err = process.communicate(timeout=15)
                self.assertEqual(err, b"")
                reports.append((process.returncode, json.loads(out)))
        self.assertEqual(sorted(code for code, _ in reports), [0, 3])
        winner, loser = (0, 1) if reports[0][0] == 0 else (1, 0)
        self.assertEqual(reports[winner][1]["observed_facts"]["budget_reserved"], "simulated_budget")
        self.assertEqual((reports[loser][1]["reason"], reports[loser][1]["submissions"]),
                         ("budget_insufficient", 0))
        ledger, = shared.iterdir()
        before = ledger.read_bytes()
        self.assertEqual(self.invoke(0, "submit", "A", directory=projects[winner])["submissions"], 1)
        refused = self.invoke(3, "submit", "A", directory=projects[loser])
        self.assertEqual((refused["reason"], refused["submissions"]), ("budget_insufficient", 0))
        self.assertEqual(ledger.read_bytes(), before)

    def budgeted_fixture(self):
        project, shared = self.directory / "project", self.directory / "shared"
        project.mkdir()
        shared.mkdir()
        self.invoke(0, "init", "--budget-dir", str(shared), "--budget-project", "alpha", directory=project)
        return project, shared

    def controller(self, *args):
        process = subprocess.run([sys.executable, "-B", "-m", "project_controller", *args],
                                 cwd=EXAMPLE.parents[1], capture_output=True, timeout=15, check=False)
        self.assertEqual((process.returncode, process.stderr), (0, b""))
        return json.loads(process.stdout)

    def blocking_reserve(self, ledger):
        claims = ledger.parent / "blocker"
        claims.mkdir()
        revision = "a" * 64
        claim = ["claim", "--state-dir", str(claims), "--task-id", "D",
                 "--input-revision", revision, "--attempt-id", "D-1"]
        budget = ["budget-reserve", "--state-dir", str(ledger), "--project", "blocker",
                  "--task", "D", "--period", "rehearsal", "--attempt", "D-1", "--units", "45",
                  "--task-limit", "70", "--project-limit", "70", "--period-limit", "70",
                  "--input-revision", revision, "--claim-state-dir", str(claims)]

        def call(*args):
            return self.controller(*args)["status"]

        self.assertEqual(call(*claim), "reserved")
        self.assertEqual(call(*budget), "reserved")

        def release():
            self.assertEqual(call(*claim, "--close", "--confirm-stopped"), "closed")
            self.assertEqual(call(*budget, "--return", "--confirm-stopped-no-spend"), "returned")

        return release

    def test_budget_recovery_resumes_same_attempt_once_under_concurrent_retry(self):
        project, shared = self.budgeted_fixture()
        release = self.blocking_reserve(shared)
        blocked = self.invoke(3, "submit", "A", directory=project)
        self.assertEqual((blocked["reason"], blocked["submissions"]), ("budget_insufficient", 0))
        # Inspect is passive: it reports the durable reason, not a missing reply.
        observed = self.invoke(3, "inspect", "A", directory=project)
        self.assertEqual((observed["reason"], observed["submissions"]), ("budget_insufficient", 0))
        release()
        with (subprocess.Popen(self.command("submit", "A", directory=project), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE) as first,
              subprocess.Popen(self.command("submit", "A", directory=project), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE) as second):
            for process in (first, second):
                out, err = process.communicate(timeout=15)
                self.assertIn(process.returncode, (0, 4), err)
                self.assertEqual(json.loads(out)["attempt"], blocked["attempt"])
        recovered = self.invoke(0, "submit", "A", directory=project)
        self.assertEqual((recovered["revision"], recovered["attempt"], recovered["submissions"]),
                         (blocked["revision"], blocked["attempt"], 1))
        self.assert_budget_debited_once(shared)

    def test_shared_period_release_resumes_one_project_without_replaying_the_other(self):
        alpha, shared = self.budgeted_fixture()
        beta = self.directory / "beta"
        beta.mkdir()
        self.invoke(0, "init", "--budget-dir", str(shared), "--budget-project", "beta", directory=beta)

        self.invoke(75, "submit", "A", "--interrupt-after-ready", directory=alpha)
        stopped = self.invoke(4, "inspect", "A", directory=alpha)
        self.assertEqual((stopped["reason"], stopped["attempt"], stopped["submissions"]),
                         ("receipt_missing", "A-1", 0))
        self.assertEqual(stopped["observed_facts"]["budget_reserved"], "simulated_budget")
        # No receipt alone would not prove it is safe to confirm "stopped without spend".
        coordinator = alpha / "coordinator.sqlite3"
        with closing(sqlite3.connect(f"{coordinator.as_uri()}?mode=ro", uri=True)) as db:
            stage = db.execute("SELECT state FROM attempts WHERE task=? AND revision=? AND attempt=?",
                               ("A", stopped["revision"], stopped["attempt"])).fetchall()
        self.assertEqual(stage, [("budget_reserved",)])  # Still before dispatch_started.
        ledger, = shared.glob("*.sqlite3")

        def assert_period(remaining):
            with closing(sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True)) as db:
                rows = db.execute("SELECT label, initial, remaining FROM budgets WHERE kind='period'").fetchall()
            self.assertEqual(rows, [("rehearsal", 70, remaining)])

        assert_period(25)
        waiting = self.invoke(3, "submit", "A", directory=beta)
        self.assertEqual((waiting["reason"], waiting["attempt"], waiting["submissions"]),
                         ("budget_insufficient", "A-1", 0))
        other = self.invoke(0, "submit", "D", directory=beta)
        self.assertEqual((other["status"], other["submissions"]), ("accepted", 1))
        self.assertEqual(self.invoke(0, "submit", "D", directory=beta), other)
        assert_period(5)

        closed = self.controller("claim", "--state-dir", alpha / "claims", "--task-id", "A",
                                 "--input-revision", stopped["revision"], "--attempt-id", stopped["attempt"],
                                 "--close", "--confirm-stopped")
        self.assertEqual(closed["status"], "closed")
        assert_period(5)  # Closing a claim is not a return.
        self.assertEqual(self.invoke(3, "submit", "A", directory=beta), waiting)
        for expected in ("returned", "already_returned"):
            receipt = self.controller("budget-reserve", "--state-dir", shared, "--project", "alpha",
                                      "--task", "A", "--attempt", stopped["attempt"], "--period", "rehearsal",
                                      "--units", "45", "--task-limit", "70", "--project-limit", "70",
                                      "--period-limit", "70", "--claim-state-dir", alpha / "claims",
                                      "--input-revision", stopped["revision"], "--return", "--confirm-stopped-no-spend")
            self.assertEqual((receipt["status"], receipt["accounting"], receipt["authorization"]),
                             (expected, "simulation_only", "not_evaluated"))
            self.assertEqual(receipt["remaining"], {"task": 70, "project": 70, "period": 50})
            assert_period(50)

        resumed = self.invoke(0, "submit", "A", directory=beta)
        self.assertEqual((resumed["status"], resumed["submissions"], resumed["attempt"], resumed["revision"]),
                         ("accepted", 1, waiting["attempt"], waiting["revision"]))
        assert_period(5)
        self.assertEqual(self.invoke(0, "submit", "A", directory=beta), resumed)
        self.invoke(0, "complete", "A", directory=beta)
        before_review = self.invoke(3, "submit", "B", directory=beta)
        self.assertEqual((before_review["reason"], before_review["submissions"]), ("plan_not_ready", 0))
        self.assertEqual(self.invoke(0, "review", "A", directory=beta)["status"], "verified")
        after_review = self.invoke(3, "submit", "B", directory=beta)
        self.assertEqual((after_review["reason"], after_review["submissions"]), ("budget_insufficient", 0))
        self.assertEqual(self.invoke(3, "inspect", "A", directory=alpha)["submissions"], 0)
        self.assertEqual(self.invoke(3, "inspect", "B", directory=alpha)["submissions"], 0)
        assert_period(5)
        with closing(sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT project, task, attempt, period, units FROM reservations "
                              "ORDER BY project, task, attempt").fetchall()
        self.assertEqual(rows, [("alpha", "A", "A-1", "rehearsal", 45),
                                ("beta", "A", "A-1", "rehearsal", 45),
                                ("beta", "D", "D-1", "rehearsal", 20)])

    def assert_budget_debited_once(self, shared):
        ledger, = shared.glob("*.sqlite3")
        with closing(sqlite3.connect(ledger)) as db:
            self.assertEqual(db.execute("SELECT units FROM reservations WHERE project='alpha'").fetchall(),
                             [(45,)])
            self.assertEqual(db.execute("SELECT initial-remaining FROM budgets WHERE kind='period'").fetchall(), [(45,)])

    def test_hard_exit_before_send_boundary_recovers_original_claim_and_budget(self):
        for flag in ("--interrupt-after-intent", "--interrupt-after-claim", "--interrupt-after-budget",
                     "--interrupt-after-ready"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as root:
                project, shared = Path(root) / "project", Path(root) / "shared"
                project.mkdir()
                shared.mkdir()
                self.invoke(0, "init", "--budget-dir", str(shared), "--budget-project", "alpha", directory=project)
                self.invoke(75, "submit", "A", flag, directory=project)
                recovered = self.invoke(0, "submit", "A", directory=project)
                self.assertEqual((recovered["attempt"], recovered["submissions"]), ("A-1", 1))
                self.assertEqual(self.invoke(0, "submit", "A", directory=project), recovered)
                self.assert_budget_debited_once(shared)

    def test_active_claim_without_coordinator_intent_cannot_send(self):
        self.invoke(0, "init")
        plan = self.directory / "plan.json"
        cli = [sys.executable, "-B", "-m", "project_controller"]
        rows = subprocess.run([*cli, "plan", "--file", str(plan)], cwd=EXAMPLE.parents[1],
                              capture_output=True, check=True, timeout=15)
        revision = json.loads(rows.stdout)["tasks"][0]["input_revision"]
        subprocess.run([*cli, "claim", "--state-dir", str(self.directory / "claims"), "--task-id", "A",
                        "--input-revision", revision, "--attempt-id", "A-1"], cwd=EXAMPLE.parents[1],
                       capture_output=True, check=True, timeout=15)
        with closing(sqlite3.connect(self.directory / "coordinator.sqlite3")) as coordinator, coordinator:
            coordinator.execute("DROP TABLE attempts")
        registry = self.directory / "claims" / "claims-v1.json"
        before = registry.read_bytes()
        for _ in range(2):
            report = self.invoke(4, "submit", "A")
            self.assertEqual((report["reason"], report["submissions"]), ("receipt_missing", 0))
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual(self.invoke(0, "submit", "D")["submissions"], 1)

    def test_replaced_ledger_after_ready_does_not_unlock_send(self):
        project, shared = self.budgeted_fixture()
        self.invoke(75, "submit", "A", "--interrupt-after-ready", directory=project)
        ledger, = shared.glob("*.sqlite3")
        old_ledger = ledger.with_suffix(".before")
        ledger.rename(old_ledger)
        report = self.invoke(4, "submit", "A", directory=project)
        self.assertEqual((report["reason"], report["submissions"]), ("budget_unconfirmed", 0))
        self.assertFalse(ledger.exists())

    def test_restored_budget_same_inode_missing_reservation_blocks_send(self):
        alpha, shared = self.budgeted_fixture()
        beta = self.directory / "beta"
        beta.mkdir()
        self.invoke(0, "init", "--budget-dir", str(shared), "--budget-project", "beta", directory=beta)
        self.assertEqual(self.invoke(0, "submit", "D", directory=alpha)["submissions"], 1)
        ledger, = shared.glob("*.sqlite3")
        original = ledger.stat()

        def budget_state():
            with closing(sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True)) as db:
                balance = db.execute("SELECT initial, remaining FROM budgets WHERE kind='period'").fetchall()
                reservations = db.execute("SELECT project, task, attempt, period, units FROM reservations "
                                          "ORDER BY project, task, attempt").fetchall()
                bindings = db.execute("SELECT project, task, attempt, returned FROM claim_bindings "
                                      "ORDER BY project, task, attempt").fetchall()
            return balance, reservations, bindings

        initial_state = ([(70, 50)], [("alpha", "D", "D-1", "rehearsal", 20)], [("alpha", "D", "D-1", 0)])
        self.assertEqual(budget_state(), initial_state)
        snapshot = ledger.read_bytes()
        self.invoke(75, "submit", "A", "--interrupt-after-ready", directory=alpha)
        stopped = self.assert_passive_inspect(4, alpha)
        self.assertEqual((stopped["reason"], stopped["attempt"], stopped["submissions"]),
                         ("receipt_missing", "A-1", 0))
        self.assertEqual(stopped["observed_facts"]["budget_reserved"], "simulated_budget")
        coordinator = alpha / "coordinator.sqlite3"
        with closing(sqlite3.connect(f"{coordinator.as_uri()}?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT state FROM attempts WHERE task='A' AND attempt='A-1'").fetchall(),
                             [("budget_reserved",)])
        self.assertEqual(budget_state(), ([(70, 5)],
                                         [("alpha", "A", "A-1", "rehearsal", 45),
                                          ("alpha", "D", "D-1", "rehearsal", 20)],
                                         [("alpha", "A", "A-1", 0), ("alpha", "D", "D-1", 0)]))

        # All fixture commands have stopped. Restore older, valid bytes in
        # place: neither the directory nor the ledger file identity changes.
        ledger.write_bytes(snapshot)
        restored = ledger.stat()
        self.assertEqual((restored.st_dev, restored.st_ino), (original.st_dev, original.st_ino))
        self.assertEqual(budget_state(), initial_state)
        before = ledger.read_bytes(), ledger.stat().st_mtime_ns

        # Observe both attempts before making the final assertion, so a
        # regression also demonstrates whether the independent beta can send.
        result = subprocess.run(self.command("submit", "A", directory=alpha),
                                capture_output=True, check=False, timeout=15)
        self.assertEqual(result.stderr, b"")
        retried = json.loads(result.stdout)
        self.assertEqual(retried["authorization"], "not_evaluated")
        self.assertEqual((ledger.read_bytes(), ledger.stat().st_mtime_ns), before)
        second = self.invoke(0, "submit", "A", directory=beta)
        self.assertEqual((second["status"], second["submissions"]), ("accepted", 1))
        self.assertEqual(budget_state(), ([(70, 5)],
                                         [("alpha", "D", "D-1", "rehearsal", 20),
                                          ("beta", "A", "A-1", "rehearsal", 45)],
                                         [("alpha", "D", "D-1", 0), ("beta", "A", "A-1", 0)]))
        alpha_submissions, _ = self._receiver_rows(alpha)
        beta_submissions, _ = self._receiver_rows(beta)
        observed_units = sum(20 if row[0] == "D" else 45 for row in alpha_submissions + beta_submissions)
        self.assertEqual((result.returncode, retried["status"], retried["reason"], retried["next_action"],
                          retried["revision"], retried["attempt"], retried["submissions"],
                          [row[0] for row in alpha_submissions], [row[0] for row in beta_submissions],
                          observed_units),
                         (4, "unknown", "budget_unconfirmed", "reconcile_budget",
                          stopped["revision"], "A-1", 0, ["D"], ["A"], 65))
        self.assertNotIn("sent", retried["observed_facts"])
        self.assertNotIn("accepted", retried["observed_facts"])

    def test_unconfirmed_existing_budget_reservation_cannot_authorize_send(self):
        changes = (
            ("missing reservation", "DELETE FROM reservations WHERE task='A'"),
            ("missing binding", "DELETE FROM claim_bindings WHERE task='A'"),
            ("wrong period", "UPDATE reservations SET period='other' WHERE task='A'"),
            ("wrong units", "UPDATE reservations SET units=44 WHERE task='A'"),
            ("wrong revision", "UPDATE claim_bindings SET revision='other' WHERE task='A'"),
            ("wrong registry", "UPDATE claim_bindings SET registry='other' WHERE task='A'"),
            ("wrong registry identity", "UPDATE claim_bindings SET registry_id='other' WHERE task='A'"),
            ("returned", "UPDATE claim_bindings SET returned=1 WHERE task='A'"),
            ("missing balance", "DELETE FROM budgets WHERE kind='period'"),
            ("changed limit", "UPDATE budgets SET initial=71 WHERE kind='period'"),
            ("missing held units", "UPDATE budgets SET remaining=initial-44 WHERE kind='period'"),
            ("invalid balance type", "UPDATE budgets SET remaining=25.5 WHERE kind='period'"),
            ("legacy unbound", "DROP TABLE claim_bindings; PRAGMA user_version=1;"),
        )
        for name, statement in changes:
            with self.subTest(case=name):
                self._assert_existing_budget_refusal(statement)

    def _assert_existing_budget_refusal(self, statement):
        with tempfile.TemporaryDirectory() as directory:
            self.directory = Path(directory)
            project, shared = self.budgeted_fixture()
            self.invoke(75, "submit", "A", "--interrupt-after-ready", directory=project)
            stopped = self.assert_passive_inspect(4, project)
            ledger, = shared.glob("*.sqlite3")
            with closing(sqlite3.connect(ledger)) as db, db:
                db.executescript(statement)
            before = ledger.read_bytes(), ledger.stat().st_mtime_ns
            for _ in range(2):
                refused = self.invoke(4, "submit", "A", directory=project)
                self.assertEqual((refused["status"], refused["reason"], refused["next_action"],
                                  refused["revision"], refused["attempt"], refused["submissions"]),
                                 ("unknown", "budget_unconfirmed", "reconcile_budget",
                                  stopped["revision"], "A-1", 0))
                self.assertNotIn("sent", refused["observed_facts"])
                self.assertNotIn("accepted", refused["observed_facts"])
                self.assertEqual((ledger.read_bytes(), ledger.stat().st_mtime_ns), before)
                self.assertEqual(self._receiver_rows(project), ([], []))

    def test_existing_budget_registry_and_worktree_mismatch_blocks_send(self):
        from project_controller.budget_ledger import _GUARDED_BINDINGS

        changes = (
            ("registry reused by another project",
             "INSERT INTO claim_bindings SELECT 'rival', task, attempt, revision, registry, registry_id, returned "
             "FROM claim_bindings WHERE task='A'; "
             "INSERT INTO reservations SELECT 'rival', task, attempt, period, 0 FROM reservations WHERE task='A';"),
            ("unexpected guarded binding",
             _GUARDED_BINDINGS + "; PRAGMA user_version=3; "
             "INSERT INTO guarded_bindings VALUES ('alpha', 'A', 'A-1', 'root', 'id', 'metadata', 'id');"),
        )
        for name, statement in changes:
            with self.subTest(case=name):
                self._assert_existing_budget_refusal(statement)

    def test_budget_and_claim_locks_cover_coordinator_send_commit(self):
        project, shared = self.budgeted_fixture()
        self.invoke(75, "submit", "A", "--interrupt-after-ready", directory=project)
        ledger, = shared.glob("*.sqlite3")
        before = ledger.read_bytes()
        # Probe both independent locks at the actual coordinator commit. A
        # separate local SQLite connection tries a valid competing write;
        # another local process checks the cooperating claim registry lock.
        script = r"""
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from rehearse_coordinator_restart import Fixture, main
project = Path(sys.argv[2])
ledger = Path(sys.argv[3])
root = Path(sys.argv[1]).parent
connect = sqlite3.connect
observations = {}
def claim_lock():
    probe = (
        "import sys; from pathlib import Path; from project_controller.history_lock import history_lock\n"
        "try:\n with history_lock(Path(sys.argv[1]), timeout=0.10): print('available')\n"
        "except TimeoutError: print('held')"
    )
    result = subprocess.run([sys.executable, "-B", "-c", probe, str(project / "claims" / "claims-v1.json")],
                            cwd=root, capture_output=True, check=True, timeout=10)
    if result.stderr:
        raise RuntimeError("Claim lock probe failed")
    return result.stdout.decode("ascii").strip()
class Coordinator(sqlite3.Connection):
    boundary = False
    def execute(self, sql, parameters=()):
        result = super().execute(sql, parameters)
        if sql.startswith("UPDATE attempts SET state='dispatch_started'"):
            self.boundary = True
        return result
    def observe_commit(self):
        if not self.boundary:
            return
        self.boundary = False
        observations["claim_at_commit"] = claim_lock()
        with closing(connect(ledger, timeout=0, isolation_level=None)) as competing:
            competing.execute("BEGIN IMMEDIATE")
            competing.execute("UPDATE budgets SET remaining=remaining+1 WHERE kind='period'")
            try:
                competing.commit()
                observations["budget_at_commit"] = "committed"
            except sqlite3.OperationalError as error:
                if "locked" not in str(error):
                    raise
                competing.rollback()
                observations["budget_at_commit"] = "blocked"
    def commit(self):
        self.observe_commit()
        return super().commit()
    def __exit__(self, kind, value, traceback):
        if kind is None and self.in_transaction:
            self.observe_commit()
        return super().__exit__(kind, value, traceback)
def observe_connect(location, *args, **kwargs):
    if "coordinator.sqlite3" in str(location):
        kwargs["factory"] = Coordinator
    return connect(location, *args, **kwargs)
original_submit = Fixture.submit_fake
def submit_after_locks(self, ticket, generation):
    observations["claim_at_receiver"] = claim_lock()
    with closing(connect(ledger, timeout=0, isolation_level=None)) as competing:
        competing.execute("BEGIN EXCLUSIVE")
        competing.rollback()
        observations["budget_at_receiver"] = "available"
    return original_submit(self, ticket, generation)
sqlite3.connect = observe_connect
Fixture.submit_fake = submit_after_locks
sys.argv = ["rehearsal", "--directory", str(project), "submit", "A"]
code = main()
print(json.dumps(observations))
raise SystemExit(code)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(EXAMPLE.parent),
                                 str(project), str(ledger)], capture_output=True, check=False, timeout=15)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        raw_report, raw_observations = result.stdout.splitlines()
        report, observations = json.loads(raw_report), json.loads(raw_observations)
        self.assertEqual((report["status"], report["submissions"]), ("accepted", 1))
        self.assertEqual(observations, {"claim_at_commit": "held", "budget_at_commit": "blocked",
                                        "claim_at_receiver": "available", "budget_at_receiver": "available"})
        self.assertEqual(ledger.read_bytes(), before)
        self.assert_budget_debited_once(shared)

    def test_receipt_from_another_operation_does_not_restore_current_attempt(self):
        self.invoke(0, "init")
        accepted = self.invoke(0, "submit", "A")
        self.fake_sql("UPDATE receipts SET id = phase || ':old-operation' WHERE task = ?", ("A",))
        result = self.invoke(4, "submit", "A")
        self.assertEqual((result["reason"], result["attempt"], result["submissions"]),
                         ("contradictory_receipts", accepted["attempt"], 1))
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)

    def test_committed_budget_without_send_proof_is_not_replayed_as_send(self):
        project, shared = self.directory / "project", self.directory / "shared"
        project.mkdir()
        shared.mkdir()
        self.invoke(0, "init", "--budget-dir", str(shared), "--budget-project", "alpha", directory=project)
        self.invoke(75, "submit", "A", "--interrupt-before-fake", directory=project)
        ledger, = shared.iterdir()
        before = ledger.read_bytes()
        for _ in range(2):
            report = self.invoke(4, "submit", "A", directory=project)
            self.assertEqual((report["reason"], report["submissions"]), ("receipt_missing", 0))
            self.assertEqual(report["observed_facts"]["budget_reserved"], "simulated_budget")
            self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(self.invoke(3, "submit", "B", directory=project)["submissions"], 0)

    def test_unavailable_budget_does_not_send(self):
        project, shared = self.directory / "project", self.directory / "shared"
        project.mkdir()
        shared.mkdir()
        self.invoke(0, "init", "--budget-dir", str(shared), "--budget-project", "alpha", directory=project)
        shared.rmdir()
        report = self.invoke(4, "submit", "A", directory=project)
        self.assertEqual((report["reason"], report["next_action"], report["submissions"]),
                         ("budget_unconfirmed", "reconcile_budget", 0))
        self.assertNotIn("budget_reserved", report["observed_facts"])

    def test_replaced_budget_directory_does_not_reset_shared_limit(self):
        project, shared = self.directory / "project", self.directory / "shared"
        project.mkdir()
        shared.mkdir()
        self.invoke(0, "init", "--budget-dir", str(shared), "--budget-project", "alpha", directory=project)
        shared.rename(shared.with_name("old-ledger"))
        shared.mkdir()
        report = self.invoke(4, "submit", "A", directory=project)
        self.assertEqual((report["reason"], report["submissions"]), ("budget_unconfirmed", 0))
        self.assertEqual(list(shared.iterdir()), [])

    def test_shared_budget_replay_does_not_mix_interrupted_projects(self):
        self.invoke(0, "init")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            other, ledger = root / "second", root / "budget"
            other.mkdir()
            ledger.mkdir()
            self.invoke(0, "init", directory=other)
            self.assertEqual(self._budget_reserve(ledger, "first", 45)["status"], "reserved")
            self.invoke(75, "submit", "A", "--interrupt-after-accept")
            self.assertEqual(self.invoke(3, "inspect", "A", directory=other)["submissions"], 0)

            receipt = self._budget_reserve(ledger, "second", 20)
            self.assertEqual((receipt["status"], receipt["remaining"]),
                             ("reserved", {"task": 50, "project": 50, "period": 5}))
            other_attempt = self.invoke(0, "submit", "A", directory=other)
            restored = self.invoke(0, "submit", "A")
            for result in (restored, other_attempt):
                self.assertEqual((result["status"], result["submissions"]), ("accepted", 1))
            self.assertEqual((restored["revision"], restored["attempt"]),
                             (other_attempt["revision"], other_attempt["attempt"]))
            self.assertEqual(restored["attempt"], "A-1")
            before = {path.name: path.read_bytes() for path in ledger.iterdir() if path.is_file()}
            self.assertTrue(before)
            for project, units in (("first", 45), ("second", 20)):
                receipt = self._budget_reserve(ledger, project, units)
                self.assertEqual((receipt["status"], receipt["remaining"]["period"]), ("already_reserved", 5))
            self.invoke(0, "complete", "A")
            self.assertEqual(self.invoke(0, "review", "A")["status"], "verified")
            self.assertEqual(self.invoke(0, "submit", "B")["submissions"], 1)
            blocked = self.invoke(3, "submit", "B", directory=other)
            self.assertEqual((blocked["reason"], blocked["submissions"]), ("plan_not_ready", 0))
            self.assertEqual(self.invoke(0, "inspect", "A", directory=other), other_attempt)
            self.assertEqual({path.name: path.read_bytes() for path in ledger.iterdir() if path.is_file()}, before)

    def test_missing_and_contradictory_receipts_never_retry(self):
        self.invoke(0, "init")
        self.invoke(75, "submit", "A", "--interrupt-before-fake")
        unknown = self.invoke(4, "submit", "A")
        self.assertEqual((unknown["reason"], unknown["submissions"]), ("receipt_missing", 0))
        self.fake_sql("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                      ("wrong-id", "A", "b" * 64, unknown["attempt"], "accepted", None))
        invalid = self.invoke(4, "submit", "A")
        self.assertEqual((invalid["reason"], invalid["submissions"]), ("contradictory_receipts", 0))

    def test_dependencies_require_exact_current_artifacts_after_restart(self):
        self.invoke(0, "init")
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
        self.invoke(0, "init")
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
        self.invoke(0, "init")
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

    def test_reassignment_recovers_exact_retirement_without_another_close_or_submit(self):
        self.invoke(0, "init")
        self.invoke(0, "submit", "A")
        self.invoke(0, "complete", "A")
        first = self.invoke(0, "review", "A")
        claim = [sys.executable, "-B", "-m", "project_controller", "claim", "--state-dir",
                 str(self.directory / "claims"), "--task-id", "A", "--input-revision",
                 first["revision"], "--attempt-id", first["attempt"]]
        retirement = subprocess.run([*claim, "--close", "--confirm-stopped"], cwd=EXAMPLE.parents[1],
                                    capture_output=True, check=False, timeout=15)
        self.assertEqual((retirement.returncode, retirement.stderr), (0, b""))
        self.assertEqual(json.loads(retirement.stdout)["status"], "closed")

        state = self.directory / "claims" / "claims-v1.json"
        plan = self.directory / "plan.json"
        closed = state.read_bytes(), state.stat().st_mtime_ns
        old_plan = plan.read_bytes(), plan.stat().st_mtime_ns
        self.assertEqual(self.invoke(3, "submit", "A")["submissions"], 1)
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)

        self.fake_sql("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                      ("contradiction", "A", "b" * 64, first["attempt"], "accepted", None))
        blocked = self.invoke(4, "reassign", "A")
        self.assertEqual((blocked["reason"], blocked["submissions"]), ("contradictory_receipts", 1))
        self.assertEqual((plan.read_bytes(), plan.stat().st_mtime_ns), old_plan)
        self.fake_sql("DELETE FROM receipts WHERE id = ?", ("contradiction",))

        recovered = self.invoke(0, "reassign", "A")
        self.assertEqual((recovered["status"], recovered["attempt"], recovered["submissions"]),
                         ("reassigned", "A-2", 1))
        self.assertNotEqual(recovered["revision"], first["revision"])
        self.assertEqual((state.read_bytes(), state.stat().st_mtime_ns), closed)
        fresh_plan = plan.read_bytes(), plan.stat().st_mtime_ns
        retry = self.invoke(3, "reassign", "A")
        self.assertEqual((retry["attempt"], retry["reason"], retry["submissions"]),
                         ("A-2", "claim_not_active", 1))
        self.assertEqual((plan.read_bytes(), plan.stat().st_mtime_ns), fresh_plan)
        self.assertEqual((state.read_bytes(), state.stat().st_mtime_ns), closed)
        self.assertEqual(self.invoke(3, "submit", "B")["submissions"], 0)
