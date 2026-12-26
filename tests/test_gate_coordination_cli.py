"""One reviewed snapshot supplies plan advice and scoped quality impact."""

import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_gate_local as gates
from test_plan_local import run_cli, task

from project_controller import gate, quality


class GateCoordinationTests(unittest.TestCase):
    def setUp(self):
        self.case = gates.GateLocalTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def prepare(self, candidate, decision="accepted"):
        self.case.fixture(candidate)
        self.case.task["review"]["decision"] = decision
        tail = task("C-tail", "B-dependent")
        tail["inputs"]["contract"] = None
        self.case.plan["tasks"].extend([tail, task("D-independent"), task("B-dependent", gates.TASK)])
        self.case.flags["--reviewed-plan-sha256"] = self.case.write_plan()

    def test_quality_impact_and_plan_advice_stay_separate(self):
        for candidate, decision, code, impact in (
            (gates.FORBIDDEN, "accepted", 3, "stop"),
            (gates.CLEAR, "changes_requested", 3, "stop"),
            (gates.CLEAR, "reviewed", 4, "recheck"),
            (gates.CLEAR, "accepted", 0, "no_local_veto"),
        ):
            with self.subTest(candidate=candidate, decision=decision):
                self.prepare(candidate, decision)
                before = self.case.invoke(extra=("--with-dependents",))
                plain_plan = run_cli("plan", "--file", self.case.paths["plan"], "--coordination")
                self.assertEqual((plain_plan[0], plain_plan[2]), (0, ""))
                status, out, err = self.case.invoke(extra=("--with-coordination", "--with-dependents"))
                self.assertEqual((status, err), (code, ""))
                self.assertNotIn("PRIVATE", out)
                actual = json.loads(out)
                expected = [
                    {"id": row["id"], **row["coordination"],
                     "quality_impact": "not_evaluated" if row["id"] == "D-independent" else impact}
                    for row in json.loads(plain_plan[1])["tasks"]
                ]
                self.assertEqual(actual.pop("coordination"),
                                 {"scope": "evaluated_task_only", "tasks": expected})
                self.assertEqual((status, actual, err), (before[0], json.loads(before[1]), before[2]))
                self.assertEqual(actual["acceptance"], "not_evaluated")

    def test_reopened_correction_needs_a_fresh_plan_and_independent_review(self):
        self.prepare(gates.FORBIDDEN)
        case = self.case

        def reopen(code, impact=None):
            argv = [str(value) for pair in case.flags.items() for value in pair]
            result = subprocess.run(
                [sys.executable, "-B", "-m", "project_controller", "gate",
                 "--with-coordination", *argv],
                capture_output=True, check=False, encoding="utf-8", timeout=10,
            )
            self.assertEqual(result.returncode, code, result.stderr)
            if impact is None:
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr)
                return
            self.assertEqual(result.stderr, "")
            report = json.loads(result.stdout)
            self.assertEqual(report["acceptance"], "not_evaluated")
            rows = {row["id"]: row for row in report["coordination"]["tasks"]}
            self.assertEqual(rows["B-dependent"]["quality_impact"], impact)
            self.assertEqual(rows["C-tail"]["quality_impact"], impact)
            self.assertEqual(rows["C-tail"]["action"], "recheck")
            self.assertEqual(rows["C-tail"]["reason"], "unknown_input")
            self.assertEqual(rows["D-independent"]["quality_impact"], "not_evaluated")

        reopen(3, "stop")
        case.paths["candidate"].write_bytes(gates.CLEAR)
        reopen(1)  # Candidate bytes changed, but the caller's pin did not.
        case.flags["--candidate-sha256"] = gates.sha(gates.CLEAR)
        case.task["result"]["artifact_sha256"] = gates.sha(gates.CLEAR)
        case.flags["--reviewed-plan-sha256"] = case.write_plan()
        reopen(4, "recheck")  # New result, old review of the original bytes.
        case.task["review"]["artifact_sha256"] = gates.sha(gates.CLEAR)
        fresh_pin = case.write_plan()
        reopen(1)  # The review changed, but the caller's whole-plan pin did not.
        case.flags["--reviewed-plan-sha256"] = fresh_pin
        reopen(0, "no_local_veto")

    def test_closed_attempt_cannot_revalidate_evidence_after_reassignment(self):
        self.prepare(gates.CLEAR)
        case = self.case
        plan_path = case.paths["plan"]
        journal = case.directory / "old-attempt.json"
        state_dir = case.directory / "claim-state"
        state_dir.mkdir()
        old_revision = case.flags["--input-revision"]

        def cli(code, *argv):
            result = subprocess.run(
                [sys.executable, "-B", "-m", "project_controller", *map(str, argv)],
                capture_output=True, check=False, encoding="utf-8", timeout=10,
            )
            self.assertEqual(result.returncode, code, result.stderr)
            if code == 1:
                self.assertEqual(result.stdout, "")
                return result.stderr
            self.assertEqual(result.stderr, "")
            return json.loads(result.stdout)

        def identity(revision, attempt):
            return ("--task-id", gates.TASK, "--input-revision", revision, "--attempt-id", attempt)

        def gate_for(code):
            argv = [value for pair in case.flags.items() for value in pair]
            return cli(code, "gate", "--with-coordination", *argv)

        def snapshot():
            return {p.relative_to(case.directory): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in case.directory.rglob("*")}

        old_claim = ("claim", "--state-dir", state_dir, *identity(old_revision, "first"))
        self.assertEqual(gate_for(0)["verdict"], "verified_for_scope")
        self.assertEqual(cli(0, *old_claim)["status"], "reserved")
        cli(0, "journal", "--file", journal, *identity(old_revision, "first"), "--through", "sent")
        self.assertEqual(cli(0, *old_claim, "--close", "--confirm-stopped")["status"], "closed")

        case.task["assignment_id"] = "replacement-job"
        new_pin = case.write_plan()  # The old result and review still refer to the first assignment.
        before = snapshot()
        self.assertIn("does not match its SHA-256 pin", gate_for(1))
        plan_rows = cli(0, "plan", "--file", plan_path)["tasks"]
        planned = {row["id"]: row for row in plan_rows}
        self.assertEqual(snapshot(), before)
        new_revision = planned[gates.TASK]["input_revision"]
        self.assertIsNotNone(new_revision)
        self.assertNotEqual(new_revision, old_revision)
        new_claim = ("claim", "--state-dir", state_dir, *identity(new_revision, "second"))
        self.assertEqual(cli(0, *new_claim)["status"], "reserved")
        # This is a late, simulated arrival for the already closed attempt.
        cli(0, "journal", "--file", journal, *identity(old_revision, "first"), "--through", "result_received")

        before = snapshot()
        self.assertEqual(cli(0, *old_claim, "--inspect")["status"], "closed")
        self.assertEqual(cli(0, *new_claim, "--inspect")["status"], "active")
        old_result = cli(0, "journal", "--file", journal, "--plan", plan_path, "--expect-attempt", "second")
        self.assertEqual(old_result["journal"]["status"], "result_received")
        self.assertEqual(old_result["alignment"], {"status": "stale", "reason": "attempt_mismatch"})
        case.flags.update({"--reviewed-plan-sha256": new_pin, "--input-revision": new_revision})
        held = gate_for(4)
        self.assertEqual(held["verdict"], "unverified")
        rows = {row["id"]: row for row in held["coordination"]["tasks"]}
        self.assertEqual(rows["B-dependent"], {"id": "B-dependent", "action": "wait",
                                               "reason": "dependency_unaccepted", "quality_impact": "recheck"})
        independent = rows["D-independent"]
        self.assertEqual((independent["action"], independent["quality_impact"]), ("prepare", "not_evaluated"))
        self.assertEqual(snapshot(), before)

        pins = {"input_revision": new_revision, "assignment_id": "replacement-job",
                "artifact_sha256": case.flags["--candidate-sha256"], "tree": case.flags["--tree"]}
        case.task["result"] = {**pins, "definition_revision": planned[gates.TASK]["definition_revision"],
                               "author": "replacement-author"}
        case.task["review"] = {**pins, "reviewer": "independent-reviewer", "decision": "accepted"}
        case.flags["--reviewed-plan-sha256"] = case.write_plan()
        before = snapshot()
        fresh = gate_for(0)
        self.assertEqual((fresh["verdict"], fresh["acceptance"]), ("verified_for_scope", "not_evaluated"))
        rows = {row["id"]: row for row in fresh["coordination"]["tasks"]}
        self.assertEqual((rows["B-dependent"]["action"], rows["B-dependent"]["quality_impact"]),
                         ("prepare", "no_local_veto"))
        self.assertEqual(rows["D-independent"], independent)
        self.assertEqual(snapshot(), before)

    def test_reads_and_inspects_plan_once_and_never_touches_files(self):
        self.prepare(gates.FORBIDDEN)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.case.paths.values()}
        forbidden = AssertionError("offline gate must not use a network, write, or launch a process")
        with (
            patch.object(gate, "read_snapshot", wraps=gate.read_snapshot) as read,
            patch.object(quality, "inspect_plan", wraps=quality.inspect_plan) as inspect,
            patch("socket.socket.connect", side_effect=forbidden),
            patch("subprocess.Popen", side_effect=forbidden),
            patch("os.replace", side_effect=forbidden),
        ):
            code, out, err = self.case.invoke(extra=("--with-coordination",))
        self.assertEqual((code, err), (3, ""))
        self.assertIn("coordination", json.loads(out))
        self.assertNotIn("dependency_impact", json.loads(out))
        read.assert_called_once_with(str(self.case.paths["plan"]),
                                     expected_sha256=self.case.flags["--reviewed-plan-sha256"])
        inspect.assert_called_once()
        self.assertEqual(set(self.case.directory.iterdir()), set(before))
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}, before)

    def test_wrong_whole_plan_pin_precedes_other_reads(self):
        self.prepare(gates.CLEAR)
        independent = next(row for row in self.case.plan["tasks"] if row["id"] == "D-independent")
        independent["scope"] = ["different.py"]
        self.case.write_plan()
        with patch("project_controller.quality.read_local_bytes", side_effect=AssertionError("unexpected evidence I/O")) as reader:
            code, out, err = self.case.invoke(extra=("--with-coordination",))
        reader.assert_not_called()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("does not match its SHA-256 pin", err)

    def test_duplicate_coordination_flag_is_rejected_before_io(self):
        self.prepare(gates.CLEAR)
        with patch.object(gate, "read_snapshot", side_effect=AssertionError("unexpected plan I/O")):
            code, out, err = self.case.invoke(extra=("--with-coordination", "--with-coordination"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("Invalid gate arguments", err)
