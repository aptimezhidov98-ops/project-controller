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

    def test_reads_and_inspects_plan_once_and_never_touches_files(self):
        self.prepare(gates.FORBIDDEN)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.case.paths.values()}
        forbidden = AssertionError("offline gate must not use a network, write, or launch a process")
        with (
            patch.object(gate, "_read_plan", wraps=gate._read_plan) as read,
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
        with patch.object(gate, "_check_files", side_effect=AssertionError("unexpected evidence I/O")):
            code, out, err = self.case.invoke(extra=("--with-coordination",))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("does not match its SHA-256 pin", err)

    def test_duplicate_coordination_flag_is_rejected_before_io(self):
        self.prepare(gates.CLEAR)
        with patch.object(gate, "_read_plan", side_effect=AssertionError("unexpected plan I/O")):
            code, out, err = self.case.invoke(extra=("--with-coordination", "--with-coordination"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("Invalid gate arguments", err)
