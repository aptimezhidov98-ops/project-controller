"""Public CLI and I/O contract for optional local quality impact."""

import builtins
import json
import os
import unittest
from unittest.mock import patch

import test_gate_local as gates
from test_plan_local import run_cli, task


class GateDependentCLITests(unittest.TestCase):
    def setUp(self):
        case = gates.GateLocalTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.fixture(gates.FORBIDDEN)
        case.plan["tasks"].append(task("dependent", gates.TASK))
        case.flags["--reviewed-plan-sha256"] = case.write_plan()
        self.case = case

    def test_flag_adds_only_dependency_advice_without_touching_inputs_or_reads(self):
        original = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.case.paths.values()}

        def invoke(extra=()):
            forbidden = AssertionError("gate must not contact a network or run the candidate")
            with (patch("builtins.open", wraps=builtins.open) as open_calls,
                  patch("os.lstat", wraps=os.lstat) as stat_calls,
                  patch("socket.socket.connect", side_effect=forbidden),
                  patch("subprocess.Popen", side_effect=forbidden)):
                result = self.case.invoke(extra=extra)
            opened = [(call.args, set(call.kwargs)) for call in open_calls.call_args_list]
            return result, opened, stat_calls.call_args_list

        original_result, original_open, original_stat = invoke()
        (code, out, err), checked_open, checked_stat = invoke(("--with-dependents",))
        self.assertEqual((code, err), (3, ""))
        actual = json.loads(out)
        self.assertEqual(actual.pop("dependency_impact"),
                         {"scope": "evaluated_task_only", "status": "stop",
                          "affected_task_ids": ["dependent"]})
        self.assertEqual((code, actual, err), (original_result[0], json.loads(original_result[1]),
                                               original_result[2]))
        self.assertGreater(len(original_open), 0)
        self.assertEqual(checked_open, original_open)
        self.assertEqual(checked_stat, original_stat)
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.case.paths.values()}, original)
        self.assertEqual(set(self.case.directory.iterdir()), set(original))

    def test_planning_advice_never_replaces_same_snapshot_quality_evidence(self):
        plan = self.case.paths["plan"]
        self.case.plan["tasks"].append(task("independent"))
        expected_pin = self.case.write_plan()
        self.case.flags["--reviewed-plan-sha256"] = expected_pin

        def advice():
            code, out, err = run_cli("plan", "--file", plan, "--coordination")
            self.assertEqual((code, err), (0, ""))
            return {row["id"]: row for row in json.loads(out)["tasks"]}

        immutability = plan.read_bytes(), plan.stat().st_mtime_ns
        original = advice()
        self.assertEqual(original[gates.TASK]["coordination"],
                         {"action": "none", "reason": "accepted_in_plan"})
        for key in ("dependent", "independent"):
            self.assertEqual(original[key]["coordination"],
                             {"action": "prepare", "reason": "planning_only"})

        code, out, err = self.case.invoke(extra=("--with-dependents",))
        self.assertEqual((code, err), (3, ""))
        report = json.loads(out)
        self.assertEqual(report["reviewed_plan_sha256"], expected_pin)
        self.assertEqual(report["verdict"], "blocked")
        self.assertEqual(report["dependency_impact"], {
            "scope": "evaluated_task_only", "status": "stop",
            "affected_task_ids": ["dependent"],
        })
        self.assertEqual((plan.read_bytes(), plan.stat().st_mtime_ns), immutability)

        # A change in the independent task does not invalidate A's revision,
        # but the old gate observation does not describe the new whole plan.
        self.case.plan["tasks"][-1]["scope"] = ["different.py"]
        self.assertNotEqual(self.case.write_plan(), expected_pin)
        changed = advice()
        self.assertEqual(changed[gates.TASK], original[gates.TASK])
        self.assertEqual(changed["dependent"], original["dependent"])
        self.assertNotEqual(changed["independent"]["input_revision"],
                            original["independent"]["input_revision"])
        code, out, err = self.case.invoke(extra=("--with-dependents",))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("does not match its SHA-256 pin", err)

    def test_invalid_flag_combinations_cannot_read_the_plan(self):
        invalid = (
            ("--with-dependents", "--with-dependents"),
            ("--with-dependents=true",), ("--", "--with-dependents"),
            ("--with-dependents", "--task", gates.TASK),
        )
        with patch("os.lstat", side_effect=AssertionError("invalid input must not read")):
            for opts in invalid:
                with self.subTest(opts=opts):
                    code, out, err = self.case.invoke(extra=opts)
                    self.assertEqual((code, out), (2, ""))
                    self.assertTrue(err)
                    self.assertNotIn(str(self.case.directory), err)

    def test_option_is_local_to_gate_and_does_not_change_invalid_evidence_status(self):
        with patch("os.lstat", side_effect=AssertionError("quality has no gate impact flag")):
            args = [v for k, value in self.case.flags.items()
                    if k not in ("--reviewed-plan-sha256", "--tree") for v in (k, value)]
            self.assertEqual(run_cli("quality", "--with-dependents", *args)[0], 2)
        self.case.plan["tasks"].append(task("new", gates.TASK))
        self.case.write_plan()  # The expected reviewed-plan SHA still pins the earlier graph.
        original = self.case.invoke()
        self.assertEqual(original[0], 1)
        self.assertEqual(original[1], "")
        self.assertEqual(self.case.invoke(extra=("--with-dependents",)), original)
