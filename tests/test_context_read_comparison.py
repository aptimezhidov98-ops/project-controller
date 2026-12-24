"""Compare only the existing direct-import read strategy on ordinary local fixtures."""

import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

import test_diff_coverage as inventory

from project_controller.diff_coverage import diff_coverage_command
from project_controller.git_change_inventory import _run_git


@unittest.skipUnless(inventory.GIT, "Git is required for local context comparisons")
class ContextReadComparisonTests(inventory.LazyDiffRepository, unittest.TestCase):
    def base_commit(self, clients=10, *, malformed=False):
        self.repo.put("pkg/api.py", b"def parse(value): return value\n")
        for number in range(clients):
            self.repo.put(f"pkg/client_{number:02}.py", b"from pkg.api import parse\n")
        if malformed:
            self.repo.put("pkg/bad.py", b"def broken(:\n")
        return self.repo.commit()

    def pins(self, clients=10, *, malformed=False):
        base = self.base_commit(clients, malformed=malformed)
        self.repo.put("pkg/api.py", b"def parse(value): return value.strip()\n")
        return base, self.repo.commit()

    def run_context(self, base, result, *flags, imports=True, root=None):
        out = StringIO()
        error = StringIO()
        argv = ["--repository", str(root or self.repo.root), "--base", base, "--result", result,
                "--format", "context"]
        if imports:
            argv.append("--with-direct-imports")
        with redirect_stdout(out), redirect_stderr(error):
            try:
                code = diff_coverage_command([*argv, *flags])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), error.getvalue()

    def test_explicit_baseline_keeps_text_and_compare_reports_real_routes(self):
        base, result = self.pins()
        default = self.run_context(base, result)
        with patch("project_controller.git_change_inventory._run_git", wraps=_run_git) as calls:
            baseline = self.run_context(base, result, "--direct-import-read-mode", "sequential")
        self.assertEqual(default, baseline)
        self.assertFalse(any("--batch" in " ".join(c.args[2]) for c in calls.call_args_list))
        with patch("project_controller.git_change_inventory._run_git", wraps=_run_git) as calls:
            code, raw, error = self.run_context(base, result, "--compare-direct-import-reads")
        self.assertEqual((code, error), (0, ""))
        report = json.loads(raw)
        self.assertEqual(report["status"], "equal")
        self.assertIs(report["observations_equal"], True)
        self.assertEqual(report["sequential"]["mode_used"], "sequential")
        self.assertEqual(report["auto"]["mode_used"], "batch")
        for arm in (report["sequential"], report["auto"]):
            self.assertEqual(arm["brief_bytes"], len(default[1].encode()))
            self.assertEqual((arm["scanned"], arm["total"]), (11, 11))
            self.assertGreaterEqual(arm["elapsed_ms"], 0)
        self.assertEqual(sum(c.args[2] == ("cat-file", "--batch") for c in calls.call_args_list), 1)
        self.assertNotIn("pkg/", raw)
        self.assertNotIn(str(self.repo.root), raw)

    def test_incomplete_equal_is_not_complete(self):
        base, result = self.pins(50, malformed=True)
        code, raw, error = self.run_context(base, result, "--compare-direct-import-reads")
        self.assertEqual((code, error), (4, ""))
        report = json.loads(raw)
        self.assertEqual(report["status"], "incomplete")
        self.assertIs(report["observations_equal"], True)
        self.assertEqual(report["auto"]["scanned"], 48)
        self.assertEqual(report["auto"]["total"], 52)

    def test_small_selection_reports_actual_sequential_route(self):
        base, result = self.pins(2)
        code, raw, _ = self.run_context(base, result, "--compare-direct-import-reads")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(raw)["auto"]["mode_used"], "sequential")

    def test_unavailable_commit_does_not_leak_path(self):
        base = self.base_commit()
        code, raw, error = self.run_context(base, "f" * 40, "--compare-direct-import-reads")
        self.assertEqual((code, error), (4, ""))
        report = json.loads(raw)
        self.assertEqual(report["status"], "unavailable")
        self.assertIsNone(report["observations_equal"])
        self.assertNotIn(str(self.repo.root), raw)

    def test_invalid_options_rejected_before_io(self):
        base, result = "a" * 40, "b" * 40
        scenarios = [
            (("--direct-import-read-mode", "sequential"), False),
            (("--compare-direct-import-reads",), False),
            (("--compare-direct-import-reads", "--compare-direct-import-reads"), True),
            (("--direct-import-read-mode", "sequential", "--direct-import-read-mode", "sequential"), True),
            (("--direct-import-read-mode", "sequential", "--compare-direct-import-reads"), True),
            (("--direct-import-read-mode", "unknown"), True),
        ]
        for flags, imports in scenarios:
            with self.subTest(flags=flags, imports=imports), patch(
                    "project_controller.git_change_inventory._run_git") as transport:
                code, raw, _ = self.run_context(base, result, *flags, imports=imports, root="unread")
                self.assertEqual((code, raw), (2, ""))
                transport.assert_not_called()

    def test_ordinary_batch_read_failure_preserves_baseline_and_marks_incomplete(self):
        base, result = self.pins()
        with patch("project_controller.git_change_inventory.LocalGit.blobs", side_effect=OSError):
            code, raw, _ = self.run_context(base, result, "--compare-direct-import-reads")
        self.assertEqual(code, 4)
        report = json.loads(raw)
        self.assertEqual(report["status"], "incomplete")
        self.assertIs(report["observations_equal"], False)
        self.assertEqual(report["sequential"]["unverified"], 0)
        self.assertEqual((report["auto"]["mode_used"], report["auto"]["unverified"]), ("batch", 11))

    def test_no_targets_does_not_read_or_claim_speedup(self):
        base, result = self.pins(2)
        # A mistaken comparison against current HEAD must not satisfy this case.
        self.assertNotEqual(base, result)
        self.assertEqual(self.repo.git("rev-parse", "HEAD"), result)
        code, raw, _ = self.run_context(base, base, "--compare-direct-import-reads")
        self.assertEqual(code, 4)  # Existing brief marks the unscanned scope incomplete.
        report = json.loads(raw)
        self.assertEqual(report["status"], "incomplete")
        for arm in (report["auto"], report["sequential"]):
            self.assertEqual((arm["mode_used"], arm["scanned"]), ("not_run", 0))

    def test_changed_inventory_unverified_is_incomplete(self):
        base, _ = self.pins(2)
        self.repo.put("pkg/api.py", b"def malformed(:\n")
        result = self.repo.commit()
        code, raw, _ = self.run_context(base, result, "--compare-direct-import-reads")
        self.assertEqual(code, 4)
        report = json.loads(raw)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["auto"]["changed_unverified"], 1)


class ComparisonOutcomeTests(unittest.TestCase):
    def test_full_observations_and_pins_not_only_text(self):
        from dataclasses import replace

        from project_controller.change_context import ContextObservation
        from project_controller.context_imports import ContextImports, ImportHint
        from project_controller.context_read_comparison import _Arm, _outcome
        from project_controller.git_change_inventory import TreePythonFile
        from project_controller.python_function_inventory import Function, FunctionFile

        scan = ContextImports([ImportHint("pkg/client.py", 1, "pkg.api.parse")], 1, 1,
                              selection=(TreePythonFile("pkg/client.py", "a" * 40),), mode_used="batch")
        observed = ContextObservation([FunctionFile("pkg/api.py", {}, {"parse": Function(1, 1, "x", None)})],
                                      scan, "Same brief", 0)
        baseline = _Arm(1, ("a" * 40, "b" * 40), [], observed)
        alternatives = (
            (replace(observed, scan=replace(scan, mode_used="sequential")), ("equal", True)),
            (replace(observed, scan=replace(scan, hints=[])), ("different", False)),
            (replace(observed, inventory=[]), ("different", False)),
            (replace(observed, brief="Other brief"), ("different", False)),
            (replace(observed, scan=replace(scan, unverified=1)), ("incomplete", False)),
            (replace(observed, scan=replace(scan, selection=())), ("unavailable", None)),
        )
        for changed, expected in alternatives:
            with self.subTest(expected=expected):
                self.assertEqual(_outcome(baseline, replace(baseline, observation=changed)), expected)
        self.assertEqual(_outcome(baseline, replace(baseline, trees=("c" * 40, "b" * 40))), ("unavailable", None))
        self.assertEqual(_outcome(baseline, _Arm(3)), ("unavailable", None))
