"""Offline scenario exercises actual fake submissions and local admission checks."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from examples.rehearse_offline_coordinator import (
    Coordinator,
    FakeExecutor,
    Receipt,
    RehearsalPlan,
    Ticket,
)

REPOSITORY = Path(__file__).resolve().parents[1]


class RecordingExecutor(FakeExecutor):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.lookups = []

    def submit(self, ticket):
        self.calls.append(ticket)
        return super().submit(ticket)

    def lookup(self, ticket):
        self.lookups.append(ticket)
        return super().lookup(ticket)


class OfflineCoordinatorTests(unittest.TestCase):
    def test_loss_and_late_receipts_do_not_trigger_duplicate_or_dependent_submit(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = RehearsalPlan(Path(directory))
            executor = RecordingExecutor()
            coordinator = Coordinator(plan, executor)

            self.assertEqual(coordinator.start("B"), "blocked")
            self.assertEqual(coordinator.start("A"), "unknown")
            a, = executor.calls
            self.assertEqual(a.task, "A")
            self.assertEqual(coordinator.start("A"), "unknown")
            self.assertEqual(executor.lookups, [a])
            self.assertEqual(executor.calls, [a])

            old_bytes = plan.candidate.read_bytes()
            artifact_sha = hashlib.sha256(old_bytes).hexdigest()
            # A completion arrives before acceptance has been reconciled.
            self.assertFalse(coordinator.observe(Receipt(a, "completed", artifact_sha)))
            self.assertEqual(coordinator.start("B"), "blocked")
            executor.reveal(a)
            self.assertEqual(coordinator.start("A"), "accepted")
            self.assertEqual(executor.lookups, [a, a])
            late = Receipt(Ticket(a.task, a.revision, "old"), "completed", artifact_sha)
            self.assertFalse(coordinator.observe(late))
            self.assertEqual(coordinator.start("B"), "blocked")
            self.assertEqual(coordinator.start("D"), "accepted")
            self.assertEqual([ticket.task for ticket in executor.calls], ["A", "D"])

            executor.complete(a, artifact_sha)
            self.assertEqual(coordinator.reconcile(a), "completed")
            self.assertTrue(coordinator.observe(Receipt(a, "completed", artifact_sha)))  # Exact replay is not a new submit.
            self.assertFalse(coordinator.observe(Receipt(a, "accepted")))
            self.assertEqual(coordinator.start("B"), "blocked")
            self.assertEqual([ticket.task for ticket in executor.calls], ["A", "D"])

            plan.candidate.write_bytes(b"import fractions\n")
            unrelated_review = plan.record_a_review(reviewer="demo-auditor")
            self.assertEqual(coordinator.start("B", reviewed_plan_sha=unrelated_review), "blocked")
            self.assertEqual([ticket.task for ticket in executor.calls], ["A", "D"])
            plan.candidate.write_bytes(old_bytes)

            invalid_review = plan.record_a_review(reviewer="demo-author")
            self.assertEqual(coordinator.start("B", reviewed_plan_sha=invalid_review), "blocked")
            trusted_review = plan.record_a_review(reviewer="demo-auditor")
            self.assertEqual(coordinator.start("B", reviewed_plan_sha=invalid_review), "blocked")
            self.assertEqual(coordinator.start("B", reviewed_plan_sha=trusted_review), "accepted")
            self.assertEqual(coordinator.start("B", reviewed_plan_sha=trusted_review), "accepted")
            self.assertEqual([ticket.task for ticket in executor.calls], ["A", "D", "B"])

    def test_script_is_runnable_from_a_clean_directory(self):
        example = REPOSITORY / "examples" / "rehearse_offline_coordinator.py"
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-B", str(example)], cwd=directory,
                                    capture_output=True, timeout=30, check=False)
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        content = json.loads(result.stdout)
        self.assertEqual(content["submissions"], ["A", "D", "B"])
        self.assertEqual(content["lost_reply"], "unknown")
        self.assertEqual(content["before_review"], "blocked")
        self.assertEqual(content["after_review"], "accepted")
