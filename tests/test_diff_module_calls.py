"""Public CLI cases for new bare calls at Python module scope."""

import json
import unittest

import test_diff_assessment as assessment
import test_diff_coverage as inventory
import test_gate_local as gate
from test_quality_python import FILE

PATH = "pkg/module.py"


@unittest.skipUnless(inventory.GIT, "Git is required for local module call comparison")
class DiffModuleCallTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture

    def compare(self, base, result, *flags):
        return self.repo.report(base, result, "--compare-module-calls", *flags)

    def test_exact_pins_count_extra_calls_and_report_only_locations(self):
        self.repo.put(PATH, b'run("private-argument")\n')
        base = self.repo.commit()
        self.repo.put(PATH, b'# moved first\nrun( "private-argument" )\nrun("private-argument")\nother()\n')
        result = self.repo.commit()
        self.repo.put(PATH, b"ignored_worktree()\n")
        before = self.repo.git("status", "--porcelain")
        plain = self.repo.report(base, result, "--compare-complexity", "--compare-tests")
        report = self.compare(base, result, "--compare-complexity", "--compare-tests")
        self.assertNotIn("private-argument", json.dumps(report))
        calls = report.pop("module_calls")
        self.assertEqual(report, plain)
        self.assertEqual(before, self.repo.git("status", "--porcelain"))
        self.assertEqual(calls["status"], "measured")
        self.assertEqual(calls["added"], [{"file": PATH, "line": 3}, {"file": PATH, "line": 4}])

    def test_only_bare_module_body_call_statements_count(self):
        self.repo.put(PATH, b"pass\n")
        base = self.repo.commit()
        self.repo.put(PATH, b"""@decorate()
def later(x=default()):
    nested()
class Worker:
    nested()
if ready:
    nested()
value = compute()
outer(inner())
""")
        report = self.compare(base, self.repo.commit())["module_calls"]
        self.assertEqual(report["added"], [{"file": PATH, "line": 9}])

    def test_changed_arguments_are_a_new_call_shape(self):
        self.repo.put(PATH, b"run(1)\n")
        base = self.repo.commit()
        self.repo.put(PATH, b"run(2)\n")
        result = self.repo.commit()
        self.assertEqual(self.compare(base, result)["module_calls"]["added"], [{"file": PATH, "line": 1}])

    def test_invalid_prior_snapshot_is_partial_not_empty_evidence(self):
        self.repo.put(PATH, b"def invalid(:\n")
        base = self.repo.commit()
        self.repo.put(PATH, b"run()\n")
        evidence = self.compare(base, self.repo.commit())["module_calls"]
        self.assertEqual((evidence["status"], evidence["added"]), ("partial", []))
        self.assertEqual(evidence["unverified"], [{"file": PATH, "side": "before", "reason": "unparseable_source"}])

    def test_added_and_deleted_file_cases(self):
        self.repo.put(PATH, b"gone()\n")
        base = self.repo.commit()
        (self.repo.root / PATH).unlink()
        moved = "pkg/moved.py"
        self.repo.put(moved, b"gone()\n")
        result = self.repo.commit()
        self.assertEqual(self.compare(base, result)["module_calls"]["added"], [{"file": moved, "line": 1}])
        self.assertEqual(self.compare(result, result)["module_calls"]["status"], "not_applicable")

    def test_advisory_leaves_strict_assessment_and_exit_unchanged(self):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        candidate = gate.ORIGINAL + b"\nprint('demo')\n"
        fixture.repo.put(FILE, candidate)
        result = fixture.repo.commit()
        pinned = fixture.pin(fixture.evidence(result, FILE, candidate))
        before = fixture.assess(result, 0, *pinned)
        after = fixture.assess(result, 0, *pinned, "--compare-module-calls")
        self.assertEqual(after.pop("module_calls")["added"], [{"file": FILE, "line": 3}])
        self.assertEqual(before, after)
