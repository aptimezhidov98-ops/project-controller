"""Public CLI cases for advisory Python complexity on two pinned Git commits."""

import json
import threading
import unittest
from unittest.mock import patch

import test_diff_assessment as assessment
import test_diff_coverage as inventory
import test_gate_local as gate
from test_plan_local import run_cli
from test_quality_python import FILE

from project_controller import python_function_inventory


@unittest.skipUnless(inventory.GIT, "Git is required for local change comparison")
class DiffComplexityTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture

    def compare(self, base, result, *flags, code=0):
        response = self.repo.call(base, result, "--compare-complexity", *flags)
        self.assertEqual((response.returncode, response.stderr), (code, b""))
        document = json.loads(response.stdout)
        self.assertEqual((document["acceptance"], document["authorization"]),
                         ("not_evaluated", "not_evaluated"))
        return document

    def test_exact_pins_show_changed_functions_and_ignore_worktree(self):
        self.repo.put(FILE, b"def f(x):\n    return x\ndef fixed():\n    return 1\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"\ndef f(x):\n    if x > 0 and x < 10:\n        return x\n    return 0\n"
                           b"\n# formatting only\ndef fixed():\n    return 1\n")
        result = self.repo.commit()
        self.repo.put(FILE, b"def other():\n    return 0\n")
        before = self.repo.git("status", "--porcelain")
        doc = self.compare(base, result)
        self.assertEqual(before, self.repo.git("status", "--porcelain"))
        file, = doc["complexity"]["files"]
        observed, = file["functions"]
        self.assertEqual((file["path"], file["status"], observed["name"], observed["change"]),
                         (FILE, "compared", "f", "modified"))
        self.assertEqual((observed["before"], observed["after"], observed["delta"],
                          observed["before_line"], observed["after_line"]), (1, 3, 2, 1, 2))
        plain = self.repo.report(base, result)
        self.assertNotIn("complexity", plain)
        self.assertEqual(plain["changes"], doc["changes"])

    def test_nested_function_and_methods_are_scored_independently(self):
        old = (b"class A:\n    def work(self, x):\n        return x\n"
               b"class B:\n    def work(self, x):\n        if x:\n            return 1\n"
               b"def outer():\n    def inner(x):\n        return x\n    return inner\n")
        new = (b"class A:\n    def work(self, x):\n        return -x if x else x\n"
               b"class B:\n    def work(self, x):\n        if x:\n            return 1\n"
               b"def outer():\n    def inner(x):\n        for item in x:\n            if item:\n"
               b"                return item\n    return inner\n")
        self.repo.put(FILE, old)
        base = self.repo.commit()
        self.repo.put(FILE, new)
        result = self.repo.commit()
        row, = self.compare(base, result)["complexity"]["files"]
        scores = {x["name"]: (x["before"], x["after"]) for x in row["functions"]}
        self.assertEqual(scores["A.work"], (1, 2))
        self.assertNotIn("B.work", scores)
        self.assertEqual(scores["outer.<locals>.inner"], (1, 3))
        if "outer" in scores:
            self.assertEqual(scores["outer"], (1, 1))

    def test_added_and_removed_definitions_do_not_use_zero_as_a_baseline(self):
        self.repo.put("pkg/removed.py", b"def old():\n    return 1\n")
        self.repo.put(FILE, b"def a():\n    return 1\n")
        base = self.repo.commit()
        (self.repo.root / "pkg/removed.py").unlink()
        self.repo.put("pkg/added.py", b"def new(x):\n    if x:\n        return 1\n")
        self.repo.put(FILE, b"def b():\n    return 1\n")
        result = self.repo.commit()
        rows = {r["path"]: r for r in self.compare(base, result)["complexity"]["files"]}
        lookup = {name: {f["name"]: f for f in row["functions"]} for name, row in rows.items()}
        for name, path, change, absent in (("old", "pkg/removed.py", "removed", "after"),
                                            ("new", "pkg/added.py", "added", "before"),
                                            ("a", FILE, "removed", "after"),
                                            ("b", FILE, "added", "before")):
            item = lookup[path][name]
            self.assertEqual(item["change"], change)
            self.assertIsNone(item[absent])
            self.assertIsNone(item["delta"])

    def test_unparseable_and_ambiguous_names_stay_visible(self):
        self.repo.put(FILE, b"def f():\n    return 1\n")
        self.repo.put("pkg/second.py", b"def f():\n    return 1\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"def f(:")
        self.repo.put("pkg/second.py", b"def f():\n    return 2\ndef f():\n    return 3\n")
        result = self.repo.commit()
        info = self.compare(base, result)["complexity"]
        self.assertEqual(info["status"], "partial")
        rows = {row["path"]: row for row in info["files"]}
        self.assertEqual(rows[FILE]["reason"], "unparseable_source")
        self.assertEqual(rows["pkg/second.py"]["reason"], "ambiguous_function_name")
        self.assertTrue(all(not row["functions"] for row in rows.values()))

    def test_advisory_measurements_do_not_override_blocked_assessment(self):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        result = fixture.change_two(second=gate.FORBIDDEN)
        flags = fixture.pin(fixture.evidence(result, assessment.SECOND, gate.FORBIDDEN, approved=False))
        self.repo = fixture.repo
        compared = self.compare(fixture.base, result, "--assess-change", *flags, code=3)
        ordinary = fixture.assess(result, 3, *flags)
        self.assertEqual(compared.pop("complexity")["status"], "measured")
        self.assertEqual(compared, ordinary)

    def test_optional_reader_start_failure_keeps_all_three_mandatory_verdicts(self):
        for status, expected_code in (("blocked", 3), ("recheck", 4), ("verified_for_scope", 0)):
            with self.subTest(status=status):
                self.assert_optional_reader_failure(status, expected_code)

    def assert_optional_reader_failure(self, status, expected_code):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        result = fixture.change_two(second=gate.FORBIDDEN if status == "blocked" else gate.CLEAR)
        if status == "blocked":
            pins = fixture.pin(fixture.evidence(result, assessment.SECOND, gate.FORBIDDEN, approved=False))
        else:
            evidence = [fixture.evidence(result, FILE, gate.CLEAR)]
            if status == "verified_for_scope":
                evidence.append(fixture.evidence(result, assessment.SECOND, gate.CLEAR))
            pins = fixture.pin(*evidence)
        args = ("diff-coverage", "--repository", fixture.repo.root, "--base", fixture.base,
                "--result", result, *pins, "--assess-change")
        git_status = fixture.repo.git("status", "--porcelain")
        before = {p.name: p.read_bytes() for p in (fixture.repo.root / "evidence").iterdir()}
        code, out, error = run_cli(*args)
        self.assertEqual((code, error), (expected_code, ""))
        plain = json.loads(out)
        self.assertEqual(plain["assessment"]["status"], status)
        self.assertEqual((plain["acceptance"], plain["authorization"]), ("not_evaluated", "not_evaluated"))
        self.assertEqual(bool(plain["assessment"]["repair_draft"]), status == "blocked")
        if status == "blocked":
            self.assertEqual(plain["assessment"]["repair_draft"]["status"], "prepared")
        read = python_function_inventory.read_syntax
        failed = False

        def fail_first_read(*read_args, **kwargs):
            nonlocal failed
            if failed:
                return read(*read_args, **kwargs)
            failed = True
            # The normal Git reader and subprocess still run; only native thread startup fails.
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                return read(*read_args, **kwargs)

        with patch.object(python_function_inventory, "read_syntax", side_effect=fail_first_read):
            try:
                code, out, error = run_cli(*args, "--compare-complexity")
            except RuntimeError as err:
                self.fail(f"Optional reader failure discarded the mandatory assessment: {err}")
        self.assertEqual((code, error), (expected_code, ""))
        report = json.loads(out)
        advice = report.pop("complexity")
        self.assertEqual(report, plain)
        self.assertEqual(advice["status"], "partial")
        rows = {r["path"]: r for r in advice["files"]}
        self.assertEqual(rows[FILE], {"path": FILE, "status": "unverified", "reason": "source_unavailable",
                                     "functions": []})
        self.assertEqual(rows[assessment.SECOND]["status"], "compared")
        self.assertEqual(fixture.repo.git("status", "--porcelain"), git_status)
        self.assertEqual({p.name: p.read_bytes() for p in (fixture.repo.root / "evidence").iterdir()}, before)

    def test_mandatory_reader_start_failure_cannot_create_an_assessment(self):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        result = fixture.change_two()
        pins = fixture.pin(*(fixture.evidence(result, path, gate.CLEAR) for path in (FILE, assessment.SECOND)))
        args = ("diff-coverage", "--repository", fixture.repo.root, "--base", fixture.base,
                "--result", result, *pins, "--assess-change", "--compare-complexity")
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            try:
                code, out, error = run_cli(*args)
            except RuntimeError as err:
                self.fail(f"Mandatory reader failure escaped the controlled inventory error: {err}")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("reader", error)
        self.assertNotIn(str(fixture.repo.root), error)
        self.assertNotIn("Traceback", error)

    def test_metric_counts_named_syntax_without_running_async_body(self):
        self.repo.put(FILE, b"async def score(xs):\n    return xs\n")
        base = self.repo.commit()
        self.repo.put(FILE, (
            b"async def score(xs):\n"
            b"    try:\n        vals = [x if x else 0 for x in xs if x or False]\n"
            b"    except ValueError:\n        return []\n"
            b"    match vals:\n        case [head] if head:\n            return [head]\n"
            b"        case _:\n            return []\n"))
        result = self.repo.commit()
        file, = self.compare(base, result)["complexity"]["files"]
        observed, = file["functions"]
        self.assertEqual((observed["name"], observed["before"], observed["after"], observed["delta"]),
                         ("score", 1, 9, 8))

    def test_source_limits_and_executable_mode_change_cannot_claim_a_score(self):
        self.repo.put(FILE, b"def f():\n    return 1\n")
        self.repo.put("pkg/mode.py", b"pass\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"#" * (65 * 1024))
        self.repo.git("add", "-A")
        self.repo.git("update-index", "--chmod=+x", "pkg/mode.py")
        self.repo.git("commit", "--no-gpg-sign", "-qm", "test unsupported inputs")
        result = self.repo.git("rev-parse", "HEAD")
        files = self.compare(base, result)["complexity"]["files"]
        self.assertEqual({row["path"]: row["reason"] for row in files},
                         {FILE: "source_unavailable", "pkg/mode.py": "unsupported_file_change"})

    def test_advisory_output_limit_does_not_remove_inventory_or_confirm_comparison(self):
        def source(seed: int) -> bytes:
            return "".join(f"def function_with_deliberately_long_name_{i}():\n    return {seed}\n"
                           for i in range(55)).encode()

        paths = [f"pkg/module{i}.py" for i in range(5)]
        for path in paths:
            self.repo.put(path, source(1))
        base = self.repo.commit()
        for path in paths:
            self.repo.put(path, source(2))
        result = self.repo.commit()
        report = self.compare(base, result)
        self.assertEqual(report["complexity"], {"metric": "python_branch_points_v1",
                                                "status": "partial", "reason": "output_limit", "files": []})
        self.assertEqual([row["path"] for row in report["changes"]], paths)

    def test_duplicate_option_is_rejected(self):
        self.repo.put(FILE, b"pass\n")
        base = self.repo.commit()
        run = self.repo.call(base, base, "--compare-complexity", "--compare-complexity")
        self.assertEqual((run.returncode, run.stdout), (2, b""))
