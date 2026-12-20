"""Public CLI cases for removed test definitions in two pinned Git versions."""

import json
import unittest

import test_diff_assessment as assessment
import test_diff_coverage as inventory
import test_gate_local as gate

FILE = "tests/test_work.py"


@unittest.skipUnless(inventory.GIT, "Git is required for local test comparison")
class DiffTestLossTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture

    def compare(self, base, result, *flags):
        return self.repo.report(base, result, "--compare-tests", *flags)

    def test_removed_test_is_reported_at_its_old_location_from_commits(self):
        self.repo.put(FILE, b"class WorkTests:\n    def test_old(self): pass\n    def test_kept(self): pass\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"# moved line\nclass WorkTests:\n    def test_kept(self): pass\n")
        result = self.repo.commit()
        self.repo.put(FILE, b"def test_old(): pass\n")
        before = self.repo.git("status", "--porcelain")
        plain = self.repo.report(base, result, "--compare-complexity", "--compare-duplicates")
        report = self.compare(base, result, "--compare-complexity", "--compare-duplicates")
        evidence = report.pop("test_comparison")
        self.assertEqual(report, plain)
        self.assertEqual(before, self.repo.git("status", "--porcelain"))
        self.assertEqual(evidence["status"], "measured")
        self.assertEqual(evidence["removed"], [
            {"file": FILE, "function": "WorkTests.test_old", "line": 2},
        ])

    def test_deleted_test_file_counts_but_product_code_and_nested_helpers_do_not(self):
        self.repo.put(FILE, b"def test_top():\n    def test_nested(): pass\n")
        self.repo.put("pkg/test_work.py", b"def test_not_in_scope(): pass\n")
        base = self.repo.commit()
        (self.repo.root / FILE).unlink()
        (self.repo.root / "pkg/test_work.py").unlink()
        evidence = self.compare(base, self.repo.commit())["test_comparison"]
        self.assertEqual(evidence["removed"], [{"file": FILE, "function": "test_top", "line": 1}])

    def test_unparseable_result_is_partial_and_does_not_confirm_removal(self):
        self.repo.put(FILE, b"def test_old(): pass\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"def invalid(:\n")
        evidence = self.compare(base, self.repo.commit())["test_comparison"]
        self.assertEqual((evidence["status"], evidence["removed"]), ("partial", []))
        self.assertEqual([(issue["file"], issue["side"]) for issue in evidence["unverified"]], [(FILE, "after")])

    def test_no_conventional_test_paths_is_not_applicable(self):
        self.repo.put("pkg/code.py", b"def test_helper(): pass\n")
        revision = self.repo.commit()
        self.assertEqual(self.compare(revision, revision)["test_comparison"]["status"], "not_applicable")

    def test_repeated_flag_is_rejected(self):
        self.repo.put(FILE, b"def test_old(): pass\n")
        revision = self.repo.commit()
        run = self.repo.call(revision, revision, "--compare-tests", "--compare-tests")
        self.assertEqual((run.returncode, run.stdout), (2, b""))
        self.assertIn(b"Provide --compare-tests at most once", run.stderr)

    def test_test_advisory_leaves_blocked_assessment_unchanged(self):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        result = fixture.change_two(second=gate.FORBIDDEN)
        flags = fixture.pin(fixture.evidence(result, assessment.SECOND, gate.FORBIDDEN, approved=False))
        ordinary = fixture.repo.call(fixture.base, result, "--assess-change", *flags)
        compared = fixture.repo.call(fixture.base, result, "--assess-change", "--compare-tests", *flags)
        self.assertEqual((compared.returncode, ordinary.returncode, compared.stderr), (3, 3, b""))
        document = json.loads(compared.stdout)
        self.assertEqual(document.pop("test_comparison")["status"], "not_applicable")
        self.assertEqual(document, json.loads(ordinary.stdout))

    def test_moved_async_test_reports_only_old_lexical_location(self):
        self.repo.put(FILE, b"async def test_old(): pass\n")
        base = self.repo.commit()
        (self.repo.root / FILE).rename(self.repo.root / "tests/test_elsewhere.py")
        evidence = self.compare(base, self.repo.commit())["test_comparison"]
        self.assertEqual(evidence["removed"], [{"file": FILE, "function": "test_old", "line": 1}])

    def test_added_files_do_not_hide_a_proven_removal(self):
        self.repo.put(FILE, b"def test_old(): pass\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"pass\n")
        self.repo.put("tests/test_new.py", b"def cannot_parse(:\n")
        result = self.repo.commit()
        for flags in ((), ("--compare-complexity", "--compare-duplicates")):
            with self.subTest(flags=flags):
                evidence = self.compare(base, result, *flags)["test_comparison"]
                self.assertEqual(evidence["status"], "measured")
                self.assertEqual(evidence["removed"], [{"file": FILE, "function": "test_old", "line": 1}])

    def test_added_test_file_alone_is_not_applicable(self):
        self.repo.put("README.md", b"start\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"def test_new(): pass\n")
        evidence = self.compare(base, self.repo.commit())["test_comparison"]
        self.assertEqual(evidence["status"], "not_applicable")
