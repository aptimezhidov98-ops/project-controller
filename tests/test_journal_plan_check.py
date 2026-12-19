"""Public contract for read-only alignment of a simulation with the current plan."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_plan_local import graph, run_cli, task


class JournalPlanCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.file = self.directory / "simulation.json"
        self.plan = self.directory / "plan.json"
        self.document = graph()
        self.document["tasks"].append(task("E"))
        self.row("A")["assignment_id"] = "planner-assignment"
        self.row("E")["assignment_id"] = "other-planner-assignment"
        self.row("D")["inputs"]["contract"] = "d1"
        self.save()
        revision = next(row["input_revision"] for row in self.plan_report()["tasks"] if row["id"] == "A")
        code, out, err = run_cli("journal", "--file", self.file, "--task-id", "A",
                                 "--input-revision", revision, "--attempt-id", "transport-1",
                                 "--through", "result_received")
        self.assertEqual((code, err), (0, ""))
        self.simulation = json.loads(out)

    def row(self, key):
        return next(row for row in self.document["tasks"] if row["id"] == key)

    def save(self):
        self.plan.write_text(json.dumps(self.document), encoding="utf-8")

    def plan_report(self):
        code, out, err = run_cli("plan", "--file", self.plan)
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)

    def args(self, attempt="transport-1"):
        return ("journal", "--file", self.file, "--plan", self.plan, "--expect-attempt", attempt)

    def report(self, attempt="transport-1"):
        code, out, err = run_cli(*self.args(attempt))
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)

    def test_matched_simulated_receipt_does_not_replace_plan_acceptance(self):
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in (self.file, self.plan)]
        directory = sorted(self.directory.iterdir())
        no_effect = AssertionError("combined read may not send, write, or start an executor")
        with (patch("socket.socket.connect", side_effect=no_effect),
              patch("subprocess.Popen", side_effect=no_effect),
              patch("project_controller.journal._write_journal", side_effect=no_effect),
              patch("project_controller.journal.history_lock", side_effect=no_effect)):
            actual = self.report()
        self.assertEqual(set(actual), {"schema_version", "journal", "alignment", "plan",
                                      "preparation_candidates"})
        self.assertEqual(actual["alignment"], {"status": "match", "reason": None})
        self.assertEqual(actual["journal"], {k: v for k, v in self.simulation.items() if k != "next_action"})
        self.assertEqual(actual["plan"], self.plan_report())
        self.assertEqual(actual["preparation_candidates"], ["D"])
        stages = {row["id"]: row for row in actual["plan"]["tasks"]}
        self.assertEqual(stages["A"]["stage"], "assigned")
        self.assertEqual(stages["B"]["issues"], [{"code": "dependency_unaccepted", "dependency": "A"}])
        self.assertEqual(stages["C"]["issues"], [{"code": "dependency_unaccepted", "dependency": "B"}])
        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in (self.file, self.plan)], before)
        self.assertEqual(sorted(self.directory.iterdir()), directory)
        self.assertEqual(json.loads(run_cli("journal", "--file", self.file)[1]), self.simulation)

    def test_same_revision_cannot_reuse_old_attempt_after_reassignment(self):
        self.row("A")["assignment_id"] = "temporary-assignment"
        self.save()
        self.assertEqual(self.report()["alignment"], {"status": "stale", "reason": "input_revision_mismatch"})
        self.row("A")["assignment_id"] = "planner-assignment"
        self.save()
        actual = self.report("transport-3")
        self.assertEqual(actual["alignment"], {"status": "stale", "reason": "attempt_mismatch"})
        self.assertEqual(actual["preparation_candidates"], ["D"])
        self.assertEqual(self.report()["alignment"], {"status": "match", "reason": None})

    def test_missing_or_unresolved_task_is_not_a_match(self):
        self.row("A")["inputs"]["contract"] = None
        self.save()
        self.assertEqual(self.report()["alignment"],
                         {"status": "unverified", "reason": "input_revision_unavailable"})
        self.document["tasks"] = [self.row("D"), self.row("E")]
        self.save()
        self.assertEqual(self.report()["alignment"], {"status": "unverified", "reason": "task_not_in_plan"})
        self.assertEqual(self.report("different")["alignment"], {"status": "stale", "reason": "attempt_mismatch"})

    def test_incomplete_duplicate_and_write_mixed_modes_reject_before_reads(self):
        no_read = AssertionError("invalid options should not access files")
        valid = self.args()
        for argv in (
            valid[:-2], ("journal", "--file", self.file, "--expect-attempt", "transport-1"),
            (*valid, "--file", self.file), (*valid, "--plan", self.plan),
            (*valid, "--expect-attempt", "transport-1"), self.args("bad/id"),
            (*valid, "--task-id", "A", "--through", "sent"),
        ):
            with self.subTest(argv=argv), patch("os.lstat", side_effect=no_read):
                code, out, err = run_cli(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err)
                self.assertNotIn(str(self.directory), err)
