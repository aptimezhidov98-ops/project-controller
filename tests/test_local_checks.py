"""Run one trusted unittest fixture and independently inspect its pinned local receipt."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_ci_properties import PROTOCOL_IDS, example
from test_quality_python import run_cli

from scripts import check_ci_properties as ci

IDS = sorted(ci.REQUIRED_PROPERTIES)
ROOT = Path(__file__).resolve().parents[1]
FLAGS = ("quality", "--local-checks", "--profile", "controller-unittest")


class LocalCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "report.json"

    def record(self, cases, *, installed=True, interrupt=False):
        self.path.unlink(missing_ok=True)
        suite = unittest.TestSuite(cases)
        stream = io.StringIO()
        with (redirect_stderr(stream), redirect_stdout(stream),
              patch.object(ci.importlib.util, "find_spec", return_value=object() if installed else None),
              patch.object(unittest.defaultTestLoader, "discover", return_value=suite,
                           side_effect=KeyboardInterrupt if interrupt else None) as discover):
            code = ci.cli(["--local-report", str(self.path)])
        self.assertEqual(discover.call_count, int(installed))
        self.assertNotIn("PRIVATE", stream.getvalue())
        data = self.path.read_bytes()
        self.assertLessEqual(len(data), 16 * 1024)
        self.assertNotIn(b"PRIVATE", data)
        return code, json.loads(data)

    def inspect(self):
        pin = hashlib.sha256(self.path.read_bytes()).hexdigest()
        code, out, err = run_cli(*FLAGS, "--report", self.path, "--report-sha256", pin)
        self.assertEqual(err, "")
        result = json.loads(out)
        self.assertEqual(result["acceptance"], "not_evaluated")
        self.assertEqual(result["attestation"], "not_attested")
        return code, result

    def test_requirements_do_not_discover_run_open_or_attest(self):
        with patch.object(unittest.defaultTestLoader, "discover", side_effect=AssertionError):
            code, out, err = run_cli(*FLAGS)
        report = json.loads(out)
        self.assertEqual((code, err, report["result"], report["suite"]), (0, "", "not_observed", "not_observed"))
        self.assertEqual(report["requirement"], "full_unittest_and_four_properties")
        self.assertEqual(report["properties"], dict.fromkeys(IDS, "not_observed"))

    def test_run_once_counts_match_and_unrelated_failure_skip_never_pass(self):
        for outcome, expected, code in (("ok", "passed", 0), ("failure", "failed", 3), ("skip", "incomplete", 4)):
            with self.subTest(outcome=outcome):
                producer, _ = self.record([*(example(x) for x in IDS), example("PRIVATE other", outcome)])
                self.assertEqual(producer, int(code != 0))
                status, result = self.inspect()
                self.assertEqual((status, result["result"], result["source"]), (code, expected, "reported_from_local_run"))
                self.assertEqual(result["properties"], dict.fromkeys(IDS, "passed"))
                self.assertEqual(result["counts"]["run"], 5)

    def test_current_generated_cases_count_without_changing_v1_names(self):
        code, written = self.record([example(name) for name in set(IDS) | PROTOCOL_IDS])
        inspected, report = self.inspect()
        self.assertEqual((code, inspected, written["schema"], report["requirement"]),
                         (0, 0, "local_unittest/v1", "full_unittest_and_four_properties"))
        self.assertEqual(written["properties"], dict.fromkeys(IDS, "passed"))
        self.assertEqual(report["properties"], written["properties"])
        self.assertEqual(written["counts"]["run"], 7)

    def test_each_non_success_is_distinct_including_unexpected_success_and_missing(self):
        target, *others = IDS
        for outcome, observed in (("failure", "failed"), ("error", "error"), ("skip", "skipped"),
                                  ("xfail", "expected_failure"), ("xpass", "unexpected_success"), ("absent", "missing")):
            with self.subTest(outcome=outcome):
                cases = [example(x) for x in others]
                if outcome != "absent":
                    item = example(target, outcome)
                    if outcome == "xpass":
                        type(item).runTest = unittest.expectedFailure(type(item).runTest)
                    cases.append(item)
                producer, _ = self.record(cases)
                code, report = self.inspect()
                self.assertEqual(producer, 1)
                self.assertEqual(report["properties"][target], observed)
                self.assertIn(code, (3, 4))
                self.assertNotEqual(report["result"], "passed")

    def test_repeated_id_and_interrupted_or_unavailable_suite_never_prove_success_or_absence(self):
        for duplicate in ("ok", "failure"):
            producer, _ = self.record([*(example(x) for x in IDS), example(IDS[0], duplicate)])
            code, result = self.inspect()
            self.assertEqual((producer, code, result["result"]), (1, 4, "unverified"))
            self.assertEqual(result["properties"][IDS[0]], "unverified")
        producer, _ = self.record([], interrupt=True)
        code, result = self.inspect()
        self.assertEqual((producer, code, result["suite"], set(result["properties"].values())),
                         (130, 4, "unverified", {"unverified"}))
        producer, _ = self.record([], installed=False)
        code, result = self.inspect()
        self.assertEqual((producer, code, result["tool"], result["suite"], result["counts"]),
                         (1, 4, "tool_unavailable", "not_started", None))
        self.assertEqual(set(result["properties"].values()), {"not_observed"})

    def test_incomplete_or_contradictory_lifecycles_are_unverified_even_with_four_success_callbacks(self):
        class Broken(unittest.TestCase):
            def run(self, result=None):
                result.startTest(self)
                result.addSuccess(self)
                result.addSuccess(self)
                result.stopTest(self)

        class Interrupted(unittest.TestCase):
            def runTest(self):
                raise KeyboardInterrupt

        for case, expected in ((Broken(), 1), (Interrupted(), 130)):
            producer, _ = self.record([*(example(x) for x in IDS), case])
            code, result = self.inspect()
            self.assertEqual((producer, code, result["source"], result["suite"], result["counts"]),
                             (expected, 4, "reported_from_local_run", "unverified", None))
            self.assertEqual(set(result["properties"].values()), {"unverified"})

    def test_old_dependency_free_guard_direct_and_module_entrypoints(self):
        for command in (["-m", "scripts.check_ci_properties"], ["scripts/check_ci_properties.py"]):
            env = dict(os.environ, PYTHONPATH="")
            proc = subprocess.run([sys.executable, "-S", "-B", *command], cwd=ROOT, env=env,
                                  capture_output=True, timeout=15)
            self.assertEqual((proc.returncode, proc.stdout, proc.stderr.decode().splitlines()),
                             (1, b"", ["Hypothesis is required in this CI job."]))

    def test_reader_rejects_bad_pin_duplicate_unknown_ids_and_inconsistent_totals(self):
        _, good = self.record([example(x) for x in IDS])
        valid = self.path.read_bytes()
        for raw in (b"{}", b" " * (16384 + 1), b"not-json",
                    valid.replace(b'{', b'{"profile":"extra",', 1),
                    valid.replace(b'"properties":{', b'"properties":{"' + IDS[0].encode() + b'":"missing",', 1),
                    json.dumps({**good, "extra": "PRIVATE"}).encode(),
                    json.dumps({**good, "suite": "not_started"}).encode(),
                    json.dumps({**good, "tool": "tool_unavailable"}).encode(),
                    json.dumps({**good, "properties": dict.fromkeys(IDS, "not_observed")}).encode(),
                    json.dumps({**good, "properties": {"PRIVATE": "passed"}}).encode(),
                    json.dumps({**good, "counts": {**good["counts"], "passed": True}}).encode(),
                    json.dumps({**good, "counts": {**good["counts"], "run": 5}}).encode(),
                    json.dumps({**good, "counts": {**good["counts"], "run": 3, "passed": 3}}).encode(),
                    json.dumps({**good, "counts": {**good["counts"], "run": -1}}).encode(),
                    json.dumps({**good, "counts": {**good["counts"], "run": 10**12}}).encode()):
            self.path.write_bytes(raw)
            code, result = self.inspect()
            self.assertEqual((code, result["source"], result["result"]), (4, "unverified", "unverified"))
            self.assertNotIn("PRIVATE", json.dumps(result))
        self.path.write_bytes(valid)
        code, out, err = run_cli(*FLAGS, "--report", self.path, "--report-sha256", "0"*64)
        self.assertEqual((code, err, json.loads(out)["result"]), (4, "", "unverified"))

    def test_reader_args_are_exclusive_and_writer_cannot_run_in_an_unrelated_checkout_or_overwrite(self):
        for extra in (("--profile", "controller-unittest"), ("--local-checks",), ("--report", "x"),
                      ("--report-sha256", "1"*64), ("--repository", "."), ("--property-tests",)):
            self.assertEqual(run_cli(*FLAGS, *extra)[0], 2)
        self.path.write_bytes(b"keep")
        with (redirect_stderr(io.StringIO()), patch.object(unittest.defaultTestLoader, "discover", side_effect=AssertionError)):
            self.assertNotEqual(ci.cli(["--local-report", str(self.path)]), 0)
        self.assertEqual(self.path.read_bytes(), b"keep")
        with (redirect_stderr(io.StringIO()), patch.object(unittest.defaultTestLoader, "discover", side_effect=AssertionError)):
            self.assertEqual(ci.cli(["--local-report", str(ROOT / "tests" / "test_new_receipt.py")]), 2)
        code, out, _ = run_cli(*FLAGS, "--report", self.path.parent, "--report-sha256", "0"*64)
        self.assertEqual((code, json.loads(out)["source"]), (4, "unverified"))
        other = self.path.parent
        (other / "tests").mkdir()
        (other / "tests" / "test_no.py").write_text("raise RuntimeError('must not discover me')", encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        p = subprocess.run([sys.executable, "-B", "-m", "scripts.check_ci_properties", "--local-report",
                            str(other / "new.json")], cwd=other, env=env, capture_output=True, timeout=10)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn(b"must not discover me", p.stderr)
        self.assertFalse((other / "new.json").exists())
