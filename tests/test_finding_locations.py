"""Public offline checks for selected, result-side direct finding coordinates."""

import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_diff_assessment as assessment
import test_gate_local as gate
from test_quality_python import FILE, run_cli, sha

from project_controller import diff_coverage, scoped_file_check
from project_controller.git_change_inventory import LocalGit

SECOND, THIRD = assessment.SECOND, assessment.THIRD


@unittest.skipUnless(assessment.inventory.GIT, "Git is required for pinned file evidence")
class FindingLocationTests(unittest.TestCase):
    def setUp(self):
        suite = assessment.DiffAssessmentTests()
        suite.setUp()
        self.addCleanup(suite.doCleanups)
        self.s = suite

    def view(self, label, result, code, flags, *other):
        baseline = self.s.assess(result, code, *flags, *other)
        detailed = self.s.assess(result, code, *flags, *other, "--finding-locations", label)
        view = detailed.pop("finding_locations")
        self.assertEqual(detailed, baseline)
        self.assertEqual(view["file"], label)
        self.assertEqual(view["scope"], "direct_candidate_lines")
        self.assertEqual(view["shown"], len(view["lines"]))
        self.assertNotIn("PRIVATE", json.dumps(view))
        self.assertLess(len(json.dumps(view).encode()), 2048)
        return baseline, view

    def test_second_blocked_file_with_gaps_and_third_missing_keeps_whole_assessment(self):
        self.s.repo.put(THIRD, gate.ORIGINAL)
        self.s.base = self.s.repo.commit()
        self.s.repo.put(THIRD, gate.CLEAR)
        candidate = b"\n" + gate.FORBIDDEN + b"\n\n" + gate.FORBIDDEN + b"\n"*5 + gate.FORBIDDEN
        result = self.s.change_two(first=gate.FORBIDDEN, second=candidate)
        first = self.s.evidence(result, FILE, gate.FORBIDDEN)
        second = self.s.evidence(result, SECOND, candidate, approved=False)
        flags = self.s.pin(first, second)
        self.s.repo.put(SECOND, b"PRIVATE unrelated working-tree content")
        baseline, view = self.view(SECOND, result, 3, flags)
        self.assertEqual(baseline["assessment"]["counts"], {"blocked": 2, "unverified": 1, "verified_for_scope": 0})
        self.assertEqual(baseline["assessment"]["repair_draft"]["draft"]["file"], FILE)
        self.assertEqual((view["state"], view["total"], view["omitted"], view["lines"]),
                         ("available", 3, 0, [2, 5, 11]))
        self.assertEqual(view["binding"], {"rule": "no-ui", "policy_sha256": second[0]["inputs"]["quality_policy"],
                         "candidate_sha256": sha(candidate), "input_revision": second[0]["result"]["input_revision"],
                         "tree": baseline["result_tree"], "reviewed_plan_sha256": flags[3]})
        for label, state in ((THIRD, "unavailable"), ("pkg/not_changed.py", "not_applicable")):
            _, no = self.view(label, result, 3, flags)
            self.assertEqual((no["state"], no["total"], no["omitted"], no["lines"], no["binding"]),
                             (state, None, None, [], None))

    def test_current_coordinates_truncated_only_after_accounting_for_all_findings(self):
        candidate = gate.FORBIDDEN*100
        result = self.s.change_two(second=candidate)
        flags = self.s.pin(self.s.evidence(result, SECOND, candidate))
        _, view = self.view(SECOND, result, 3, flags)
        self.assertEqual((view["state"], view["total"], view["shown"], view["omitted"], view["lines"]),
                         ("partial", 100, 64, 36, list(range(1, 65))))

    def test_current_direct_check_with_unresolved_analysis_and_unparseable_result(self):
        for candidate, code, state, total, lines in (
            (b"from pkg import *\n" + gate.FORBIDDEN, 3, "partial", 1, [2]),
            (b"def (", 4, "unavailable", None, []),
            (gate.CLEAR, 4, "available", 0, []),  # other file isn't verified
        ):
            with self.subTest(candidate=candidate):
                result = self.s.change_two(second=candidate)
                flags = self.s.pin(self.s.evidence(result, SECOND, candidate))
                _, view = self.view(SECOND, result, code, flags)
                self.assertEqual((view["state"], view["total"], view["lines"]), (state, total, lines))

    def test_review_only_and_indirect_only_have_no_direct_violation_coordinates(self):
        self.s.repo.put("pkg/__init__.py", b"")
        self.s.repo.put("pkg/bridge.py", gate.FORBIDDEN)
        self.s.base = self.s.repo.commit()
        candidate = b"import pkg.bridge\n"
        result = self.s.change_two(second=candidate)
        good = self.s.evidence(result, SECOND, candidate)
        rejected = copy.deepcopy(good)
        rejected[0]["review"]["decision"] = "changes_requested"
        for evidence, other in ((rejected, ()), (good, ("--follow-local-imports",))):
            flags = self.s.pin(evidence)
            baseline, view = self.view(SECOND, result, 3, flags, *other)
            self.assertEqual(baseline["assessment"]["status"], "blocked")
            self.assertEqual((view["state"], view["lines"], view["total"]), ("not_applicable", [], None))

    def test_stale_result_or_damaged_policy_never_inherit_coordinates(self):
        result = self.s.change_two(second=gate.FORBIDDEN)
        evidence = self.s.evidence(result, SECOND, gate.FORBIDDEN)
        stale = copy.deepcopy(evidence)
        stale[0]["result"]["tree"] = "b"*40
        _, view = self.view(SECOND, result, 4, self.s.pin(stale))
        self.assertEqual((view["state"], view["total"], view["binding"]), ("unavailable", None, None))
        Path(evidence[1]["policy"]).write_text("wrong")
        _, view = self.view(SECOND, result, 4, self.s.pin(evidence))
        self.assertEqual((view["state"], view["total"], view["binding"]), ("unavailable", None, None))

    def test_deleted_selected_file_does_not_get_a_zero_or_a_candidate_binding(self):
        (self.s.repo.root / SECOND).unlink()
        self.s.repo.put(FILE, gate.CLEAR)
        result = self.s.repo.commit()
        flags = self.s.pin(self.s.evidence(result, FILE, gate.CLEAR))
        _, view = self.view(SECOND, result, 4, flags)
        self.assertEqual((view["state"], view["reason"], view["omitted"], view["binding"]),
                         ("not_applicable", "unsupported_change", None, None))

    def test_same_git_reads_same_gate_calls_and_literal_duplicate_coordinates(self):
        result = self.s.change_two(second=gate.FORBIDDEN)
        flags = self.s.pin(self.s.evidence(result, SECOND, gate.FORBIDDEN))
        args = ("diff-coverage", "--repository", self.s.repo.root, "--base", self.s.base, "--result", result,
                "--assess-change", *flags)
        original_blob, original_gate = LocalGit.blob, scoped_file_check.evaluate_file_gate
        def observed_gate(*args):
            quality, review, verdict = original_gate(*args)
            # Controlled observation at the internal producer boundary. Preserve
            # order and multiplicity even though today's parser coalesces by line.
            row, = quality["findings"]
            quality["findings"] = [{**row, "line": n} for n in (2, 1, 2)]
            return quality, review, verdict

        reads = []
        gate_calls = []
        for extra in ((), ("--finding-locations", SECOND)):
            with patch.object(LocalGit, "blob", autospec=True, side_effect=original_blob) as blob, patch.object(
                scoped_file_check, "evaluate_file_gate", side_effect=observed_gate
            ) as check:
                code, out, err = run_cli(*args, *extra)
                self.assertEqual((code, err), (3, ""))
                reads.append([call.args[1:] for call in blob.call_args_list])
                gate_calls.append(check.call_count)
        self.assertTrue(reads[0])
        self.assertEqual(reads[0], reads[1])
        self.assertEqual(gate_calls, [1, 1])
        self.assertEqual(json.loads(out)["finding_locations"]["lines"], [2, 1, 2])

    def test_invalid_selection_before_any_io_with_no_raw_label_in_diagnostic(self):
        result = self.s.change_two()
        flags = self.s.pin(self.s.evidence(result, SECOND, gate.CLEAR))
        base = ("diff-coverage", "--repository", self.s.repo.root, "--base", self.s.base, "--result", result)
        for extra in (("--finding-locations", SECOND), ("--assess-change", "--finding-locations", "../PRIVATE.py"),
                      ("--assess-change", "--finding-locations", "secrets/PRIVATE.py"),
                      ("--assess-change", "--finding-locations", "PRIVATE.txt"),
                      ("--assess-change", "--finding-locations", SECOND, "--finding-locations", FILE),
                      ("--assess-change", "--finding-locations", SECOND, "--format", "context"),
                      ("--assess-change", "--finding-locations", SECOND, "--UNKNOWN-PRIVATE")):
            with self.subTest(extra=extra), patch.object(diff_coverage, "LocalGit") as repository:
                code, out, err = run_cli(*base, *flags, *extra)
                self.assertEqual((code, out), (2, ""))
                self.assertNotIn("PRIVATE", err)
                repository.assert_not_called()
