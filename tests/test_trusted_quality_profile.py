"""Read-only declaration of the exact fixed local quality profile, not a local runner."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_ci_properties import PROTOCOL_IDS
from test_quality_python import raw, run_cli, sha

from scripts import check_ci_properties as ci

PROFILE = "controller-strict-quality-v2"
SCHEMA = "local_quality/v2"
FLAGS = ("quality", "--local-checks", "--profile", PROFILE)
EXPECTED = {"project": "controller-fixture", "commit": "a" * 40, "tree": "b" * 40, "input_revision": "c" * 64}
STATIC = ("ruff_lint", "ruff_complexity", "mypy")
REQUIRED = [*STATIC, "unittest_strict"]
PROPERTIES = sorted(ci.REQUIRED_PROPERTIES | PROTOCOL_IDS)
TERMINAL = ("passed", "failed", "error", "skipped", "expected_failure", "unexpected_success")


def declaration():
    return {"schema": SCHEMA, "profile": PROFILE, "binding": EXPECTED.copy(),
            "checks": dict.fromkeys(STATIC, "passed"),
            "suite": {"planned": 9, "unique": 9, "counts": {**dict.fromkeys(TERMINAL, 0), "run": 9, "passed": 9},
                      "properties": dict.fromkeys(PROPERTIES, "passed")}}


class TrustedQualityProfileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.report = self.root / "receipt.json"

    def args(self, binding=None):
        values = EXPECTED if binding is None else binding
        return [item for key, value in values.items() for item in ("--" + key.replace("_", "-"), value)]

    def inspect(self, value=None, *, content=None, expected=None, pin=None, code=0):
        self.report.write_bytes(raw(value) if content is None else content)
        before = self.report.read_bytes()
        expected_pin = sha(before) if pin is None else pin
        with (patch("subprocess.Popen", side_effect=AssertionError("no execution")),
              patch.object(unittest.TestLoader, "discover", side_effect=AssertionError("no discovery"))):
            rc, out, err = run_cli(*FLAGS, *self.args(expected), "--report", self.report, "--report-sha256", expected_pin)
        self.assertEqual((rc, err), (code, ""), out)
        self.assertEqual(self.report.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.report])
        view = json.loads(out)
        self.assertEqual((view["execution"], view["attestation"], view["acceptance"], view["authorization"], view["github_parity"]),
                         ("not_observed", "not_attested", "not_evaluated", "not_evaluated", "not_evaluated"))
        self.assertNotIn(str(self.root), out)
        return view

    def test_description_fixed_check_inventory_and_current_seven_properties_no_effects(self):
        with (patch("project_controller.local_checks.read_local_bytes", side_effect=AssertionError("no read")),
              patch("subprocess.Popen", side_effect=AssertionError("no execution")),
              patch.object(unittest.TestLoader, "discover", side_effect=AssertionError("no discovery"))):
            code, out, err = run_cli(*FLAGS)
        self.assertEqual((code, err), (0, ""))
        info = json.loads(out)
        self.assertEqual(info["schema"], "local_checks/v2")
        self.assertEqual(info["report_schema"], SCHEMA)
        self.assertEqual(info["scope"], "controller_or_synthetic_fixture_only")
        self.assertEqual(info["binding_fields"], list(EXPECTED))
        self.assertEqual(info["required_checks"], REQUIRED)
        self.assertEqual(info["required_properties"], PROPERTIES)
        self.assertEqual(set(info["checks"].values()), {"not_observed"})
        self.assertEqual((info["result"], info["binding_status"], info["execution"], info["authorization"]),
                         ("not_observed", "not_selected", "not_observed", "not_evaluated"))
        self.assertEqual(ci.CURRENT_REQUIRED_PROPERTIES, set(PROPERTIES))
        code, old, err = run_cli("quality", "--local-checks", "--profile", "controller-unittest")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(set(json.loads(old)["properties"]), ci.REQUIRED_PROPERTIES)

    def test_exact_pinned_complete_declaration_is_not_execution_or_attestation(self):
        view = self.inspect(declaration())
        self.assertEqual((view["result"], view["source"], view["binding_status"]),
                         ("reported_complete", "pinned_declaration", "matches_expected"))
        self.assertEqual(view["binding"], EXPECTED)
        self.assertEqual(view["checks"], dict.fromkeys(REQUIRED, "passed"))
        self.assertEqual(view["suite"], declaration()["suite"])
        # A description with selected expected pins but no report is not a pass.
        code, out, err = run_cli(*FLAGS, *self.args())
        self.assertEqual((code, err, json.loads(out)["result"]), (4, "", "not_observed"))

    def test_exact_expected_identity_checks_every_field_even_same_tree_and_rehashed_report(self):
        for field, altered in (("project", "foreign-project"), ("commit", "d" * 40),
                               ("tree", "e" * 40), ("input_revision", "f" * 64)):
            with self.subTest(field=field):
                document = declaration()
                document["binding"][field] = altered
                view = self.inspect(document, code=4)
                self.assertEqual((view["result"], view["binding_status"]), ("unverified", "mismatch"))
                self.assertNotIn(altered, json.dumps(view))
                self.assertIsNone(view["suite"])
                self.assertEqual(set(view["checks"].values()), {"not_observed"})
        view = self.inspect(declaration(), pin="0" * 64, code=4)
        self.assertEqual((view["result"], view["source"]), ("unverified", "unverified"))

    def test_partial_unknown_missing_duplicate_and_skipped_never_report_complete(self):
        for alter in (
                lambda d: d.update(suite=None),
                lambda d: d["checks"].update(ruff_lint="unavailable"),
                lambda d: d["checks"].update(mypy="unverified"),
                lambda d: d["checks"].update(ruff_complexity="not_observed"),
                lambda d: d["suite"].update(planned=10),
                lambda d: d["suite"].update(unique=8),
                lambda d: d["suite"]["counts"].update(passed=8, skipped=1),
                lambda d: d["suite"]["counts"].update(passed=8, expected_failure=1),
                lambda d: d["suite"]["properties"].update({PROPERTIES[-1]: "missing"}),
                lambda d: d["suite"]["properties"].update({PROPERTIES[-1]: "unverified"})):
            document = declaration()
            alter(document)
            view = self.inspect(document, code=4)
            self.assertNotEqual(view["result"], "reported_complete")
        # An independently declared failure is not hidden by another unknown.
        document = declaration()
        document["checks"].update(ruff_lint="failed", mypy="unavailable")
        document["suite"] = None
        view = self.inspect(document, code=3)
        self.assertEqual(view["result"], "reported_failure")
        self.assertEqual(view["checks"]["mypy"], "unavailable")
        document = declaration()
        document["suite"]["counts"].update(passed=8, error=1)
        view = self.inspect(document, code=3)
        self.assertEqual(view["checks"]["unittest_strict"], "failed")

    def test_unique_count_must_accommodate_distinct_required_observations(self):
        # Seven distinct required names cannot occupy fewer unique test IDs.
        for unique in (0, 6):
            for failed in (False, True):
                with self.subTest(unique=unique, failed=failed):
                    document = declaration()
                    document["suite"]["unique"] = unique
                    if failed:
                        document["suite"]["counts"].update(passed=8, failed=1)
                        document["suite"]["properties"][PROPERTIES[0]] = "failed"
                    view = self.inspect(document, code=4)
                    self.assertEqual((view["source"], view["result"]), ("unverified", "unverified"))
                    self.assertIsNone(view["suite"])
        # Even when required cases are absent, zero distinct IDs with a counted
        # terminal event is impossible. A genuinely empty partial observation is not.
        document = declaration()
        document["suite"]["unique"] = 0
        document["suite"]["properties"] = dict.fromkeys(PROPERTIES, "missing")
        self.assertEqual(self.inspect(document, code=4)["source"], "unverified")
        document["suite"]["counts"] = {**dict.fromkeys(TERMINAL, 0), "run": 0}
        view = self.inspect(document, code=4)
        self.assertEqual((view["source"], view["result"]), ("pinned_declaration", "incomplete"))
        # A partial but logically possible repeat remains a non-passing declaration,
        # and a distinct valid declared failure is not hidden by it.
        document = declaration()
        document["suite"]["unique"] = 7
        view = self.inspect(document, code=4)
        self.assertEqual((view["source"], view["checks"]["unittest_strict"]), ("pinned_declaration", "unverified"))
        document["suite"]["counts"].update(passed=8, failed=1)
        document["suite"]["properties"][PROPERTIES[0]] = "failed"
        view = self.inspect(document, code=3)
        self.assertEqual((view["source"], view["checks"]["unittest_strict"]), ("pinned_declaration", "failed"))
        document = declaration()
        document["suite"]["unique"] = 6
        document["suite"]["properties"][PROPERTIES[-1]] = "unverified"
        self.assertEqual(self.inspect(document, code=4)["source"], "unverified")
        document["suite"]["properties"][PROPERTIES[-1]] = "missing"
        self.assertEqual(self.inspect(document, code=4)["source"], "pinned_declaration")

    def test_invalid_shapes_no_unknown_echo_or_execute_from_report(self):
        alterations = (
            lambda d: d.update(command="PRIVATE"),
            lambda d: d.update(schema="local_unittest/v1"),
            lambda d: d.update(profile="unknown"),
            lambda d: d["binding"].update(extra="PRIVATE"),
            lambda d: d["binding"].pop("tree"),
            lambda d: d["checks"].update(shell="PRIVATE"),
            lambda d: d["checks"].update(ruff_complexity="PRIVATE"),
            lambda d: d["checks"].pop("mypy"),
            lambda d: d["suite"].update(extra="PRIVATE"),
            lambda d: d["suite"].update(planned=True),
            lambda d: d["suite"].update(planned=0),
            lambda d: d["suite"].update(unique=10),
            lambda d: d["suite"].update(unique=False),
            lambda d: d["suite"].update(planned=8),
            lambda d: d["suite"]["counts"].update(run=10**12),
            lambda d: d["suite"]["counts"].update(passed=True),
            lambda d: d["suite"]["counts"].update(passed=8),
            lambda d: d["suite"]["properties"].pop(PROPERTIES[-1]),
            lambda d: d["suite"]["properties"].update({"PRIVATE": "passed"}),
            lambda d: d["suite"]["properties"].update({PROPERTIES[0]: "not_observed"}),
            lambda d: d["suite"]["properties"].update({PROPERTIES[0]: "failed"}),
            lambda d: d["suite"].update(properties=[]))
        for change in alterations:
            document = declaration()
            change(document)
            view = self.inspect(document, code=4)
            self.assertEqual(view["source"], "unverified")
            self.assertNotIn("PRIVATE", json.dumps(view))
        for malformed in (b"{}", b" " * (16 * 1024 + 1), b"not-json", b"[" * 10 + b"]" * 10,
                          raw(declaration()).replace(b'"checks": {', b'"checks": {"mypy":"passed",', 1)):
            self.assertEqual(self.inspect(content=malformed, code=4)["result"], "unverified")
        legacy = ci.LocalRun.unfinished().document()
        self.assertEqual(self.inspect(legacy, code=4)["source"], "unverified")
        self.report.write_bytes(raw(declaration()))
        rc, output, _ = run_cli("quality", "--local-checks", "--profile", "controller-unittest", "--report", self.report,
                                "--report-sha256", sha(self.report.read_bytes()))
        self.assertEqual((rc, json.loads(output)["source"]), (4, "unverified"))

    def test_no_report_reads_on_ambiguous_or_incomplete_arguments(self):
        self.report.write_bytes(raw(declaration()))
        pin = sha(self.report.read_bytes())
        report_args = ("--report", self.report, "--report-sha256", pin)
        cases = [(*report_args,), (*self.args(), *report_args, "--project", "duplicate"),
                 (*self.args(), *report_args, "--command", "PRIVATE"),
                 (*self.args(), "--report", self.report), ("--project", EXPECTED["project"]),
                 (*self.args({**EXPECTED, "commit": "0" * 40}), *report_args),
                 (*self.args({**EXPECTED, "tree": "not-oid"}), *report_args),
                 (*self.args({**EXPECTED, "input_revision": "0" * 64}), *report_args)]
        for args in cases:
            with self.subTest(args=args), patch("project_controller.local_checks.read_local_bytes", side_effect=AssertionError):
                self.assertEqual(run_cli(*FLAGS, *args)[0], 2)
        self.assertEqual(run_cli("quality", "--local-checks", "--profile", "controller-unittest", *self.args())[0], 2)

    def test_selected_missing_directory_and_nonlocal_file_never_establish_report(self):
        for path in (self.root / "absent.json", self.root, "https://example.invalid/private.json"):
            with self.subTest(path=path), patch("subprocess.Popen", side_effect=AssertionError("no execution")):
                code, out, err = run_cli(*FLAGS, *self.args(), "--report", path, "--report-sha256", "1" * 64)
                self.assertEqual((code, err), (4, ""))
                view = json.loads(out)
                self.assertEqual((view["source"], view["result"], view["execution"]),
                                 ("unverified", "unverified", "not_observed"))
                self.assertNotIn(str(path), out)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_fresh_process_reopens_exact_declaration_without_write(self):
        import subprocess
        import sys

        self.report.write_bytes(raw(declaration()))
        before = self.report.read_bytes()
        flags = [*FLAGS, *self.args(), "--report", self.report, "--report-sha256", sha(before)]
        child = subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, flags)],
                               capture_output=True, timeout=15, check=False)
        self.assertEqual((child.returncode, child.stderr), (0, b""))
        result = json.loads(child.stdout)
        self.assertEqual((result["result"], result["execution"], result["authorization"]),
                         ("reported_complete", "not_observed", "not_evaluated"))
        self.assertEqual(self.report.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.report])
