"""Display-only source coordinates over two committed blobs; no execution or acceptance."""

import json
import unittest
from itertools import combinations, product
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import test_diff_assessment as assessment
import test_gate_local as gate
from test_quality_python import FILE, run_cli

from project_controller import diff_coverage, finding_diff_lines, scoped_file_check
from project_controller.git_change_inventory import LocalGit


@unittest.skipUnless(assessment.inventory.GIT, "Git is required for pinned line comparisons")
class FindingDiffLineTests(unittest.TestCase):
    def scenario(self, before, after):
        s = assessment.DiffAssessmentTests()
        s.setUp()
        self.addCleanup(s.doCleanups)
        s.repo.put(FILE, before)
        s.base = s.repo.commit()
        s.repo.put(FILE, after)
        result = s.repo.commit()
        with patch.object(gate, "ORIGINAL", before):
            evidence = s.evidence(result, FILE, after, commit_pair=(s.base, result))
        return s, result, evidence

    def compare(self, s, result, evidence, code, label=FILE):
        flags = (*s.pin(evidence), "--finding-locations", label)
        regular = s.assess(result, code, *flags)
        detailed = s.assess(result, code, *flags, "--diff-lines")
        mapping = detailed.pop("diff_lines")
        self.assertEqual(detailed, regular)  # includes bindings, decision, original findings and repair
        self.assertNotIn("PRIVATE", json.dumps(mapping))
        return regular, mapping

    def test_two_changed_imports_and_a_preexisting_third_stay_blocked_and_repairable(self):
        old = b"# PRIVATE head\nold = 1\n# separator\nother = 2\n# tail\nimport pkg.ui as existing\n"
        new = old.replace(b"old = 1", b"import pkg.ui as first").replace(b"other = 2", b"import pkg.ui as second")
        s, result, evidence = self.scenario(old, new)
        s.repo.put(FILE, b"# uncommitted PRIVATE data\n")
        report, mapping = self.compare(s, result, evidence, 3)
        self.assertEqual(report["finding_locations"]["lines"], [2, 4, 6])
        self.assertEqual(report["assessment"]["repair_draft"]["draft"]["lines"], [2, 4, 6])
        self.assertEqual((mapping["state"], mapping["positions"]), ("mapped", [
            {"line": 2, "relation": "inside_change"}, {"line": 4, "relation": "inside_change"},
            {"line": 6, "relation": "outside_change"}]))
        self.assertEqual(mapping["removed_base_ranges"], [[2, 2], [4, 4]])
        self.assertEqual(mapping["binding"], {"base_blob": s.repo.git("rev-parse", s.base + ":" + FILE),
                                             "result_blob": s.repo.git("rev-parse", result + ":" + FILE)})
        self.assertEqual(self.compare(s, result, evidence, 3)[1], mapping)

    def test_deletion_before_only_old_finding_uses_separate_base_coordinates(self):
        old = b"one = 1\r\ntwo = 2\r\n# anchor\r\nimport pkg.ui\r\n"
        new = b"# anchor\r\nimport pkg.ui\r\n"
        s, result, evidence = self.scenario(old, new)
        report, mapping = self.compare(s, result, evidence, 3)
        self.assertEqual(report["assessment"]["repair_draft"]["draft"]["lines"], [2])
        self.assertEqual(mapping["state"], "mapped")
        self.assertEqual(mapping["positions"], [{"line": 2, "relation": "outside_change"}])
        self.assertEqual(mapping["removed_base_ranges"], [[1, 2]])

    def test_incomplete_or_ambiguous_never_shows_outside_or_an_empty_complete_set(self):
        for old, new, reason in (
            (b"import pkg.ui\n", b"import pkg.ui\n"*2, "ambiguous_alignment"),
            (b"# old\r", b"# old\rimport pkg.ui\r", "ambiguous_line_endings"),
            (b"# old\n", gate.FORBIDDEN*65, "incomplete_locations"),
            (b"# old\n", b"from pkg import *\nimport pkg.ui\n", "incomplete_locations"),
            (b"# old\n"*256, b"# new\n"*256+gate.FORBIDDEN, "comparison_limit"),
        ):
            with self.subTest(reason=reason):
                s, result, evidence = self.scenario(old, new)
                _, mapping = self.compare(s, result, evidence, 3)
                self.assertEqual((mapping["state"], mapping["reason"], mapping["positions"], mapping["removed_base_ranges"]),
                                 ("unavailable", reason, None, None))

    def test_stale_evidence_and_unselected_file_never_gain_a_binding(self):
        s, result, evidence = self.scenario(b"# original\n", gate.FORBIDDEN)
        _, mapping = self.compare(s, result, evidence, 3, label="pkg/unrelated.py")
        self.assertIsNone(mapping["binding"])
        Path(evidence[1]["policy"]).write_text("stale policy")
        _, mapping = self.compare(s, result, evidence, 4)
        self.assertEqual((mapping["state"], mapping["binding"], mapping["positions"]), ("unavailable", None, None))

    def test_different_commit_at_identical_tree_keeps_actual_block_but_not_stale_coordinate_binding(self):
        s, original_result, evidence = self.scenario(b"# original\n", gate.FORBIDDEN)
        s.repo.git("commit", "--allow-empty", "--no-gpg-sign", "-qm", "same tree, another commit")
        result = s.repo.git("rev-parse", "HEAD")
        self.assertNotEqual(result, original_result)
        self.assertEqual(s.repo.git("rev-parse", result+"^{tree}"), s.repo.git("rev-parse", original_result+"^{tree}"))
        regular, mapping = self.compare(s, result, evidence, 3)
        self.assertEqual(regular["assessment"]["status"], "blocked")
        self.assertEqual((mapping["reason"], mapping["positions"]), ("incomplete_locations", None))

    def test_deadline_and_blob_read_error_after_assessment_keep_the_block_and_repair(self):
        s, result, evidence = self.scenario(b"# PRIVATE head\nx = 0\n", b"# PRIVATE head\nimport pkg.ui\n")
        args = ("diff-coverage", "--repository", s.repo.root, "--base", s.base, "--result", result,
                "--assess-change", *s.pin(evidence), "--finding-locations", FILE)
        regular = s.assess(result, 3, *s.pin(evidence), "--finding-locations", FILE)
        read = LocalGit.blob
        for outcome, reason in (("deadline", "deadline_exceeded"), ("wrong", "blob_mismatch"),
                                ("unreadable", "pinned_blob_unavailable")):
            calls = []
            def read_blob(repo, oid, cap, *, calls=calls, outcome=outcome):
                calls.append(oid)
                if len(calls) == 3 and outcome == "wrong":
                    return b"mismatched bytes"
                if len(calls) == 3 and outcome == "unreadable":
                    raise OSError("PRIVATE storage detail")
                return read(repo, oid, cap)

            deadline = (0, 0, float("inf")) if outcome == "deadline" else (0,) * 30
            with (self.subTest(outcome=outcome), patch.object(LocalGit, "blob", read_blob),
                  patch.object(finding_diff_lines, "monotonic", side_effect=deadline)):
                rc, out, err = run_cli(*args, "--diff-lines")
                self.assertEqual((rc, err), (3, ""))
                report = json.loads(out)
                mapping = report.pop("diff_lines")
                self.assertEqual(report, regular)
                self.assertEqual((mapping["state"], mapping["reason"], mapping["positions"]), ("unavailable", reason, None))
                self.assertNotIn("PRIVATE", out)
                self.assertLessEqual(len(calls), 4)  # two original checks, then at most two pinned mapping reads

    def test_out_of_range_producer_line_is_unmappable_not_outside(self):
        s, result, evidence = self.scenario(b"# changed\n", gate.FORBIDDEN)
        args = ("diff-coverage", "--repository", s.repo.root, "--base", s.base, "--result", result,
                "--assess-change", *s.pin(evidence), "--finding-locations", FILE, "--diff-lines")
        evaluate = scoped_file_check.evaluate_file_gate
        def observed_gate(*args):
            quality, review, verdict = evaluate(*args)
            quality["findings"][0]["line"] = 2  # one physical result line
            return quality, review, verdict
        with patch.object(scoped_file_check, "evaluate_file_gate", side_effect=observed_gate):
            code, out, err = run_cli(*args)
        self.assertEqual((code, err), (3, ""))
        report = json.loads(out)
        self.assertEqual(report["finding_locations"]["lines"], [2])
        self.assertEqual((report["diff_lines"]["reason"], report["diff_lines"]["positions"]), ("invalid_coordinate", None))

    def test_changed_line_endings_and_missing_final_newline_are_byte_changes(self):
        for old, new in ((b"import pkg.ui\n", b"import pkg.ui"),
                         (b"import pkg.ui\n", b"import pkg.ui\r\n")):
            with self.subTest(candidate=new):
                s, result, evidence = self.scenario(old, new)
                _, mapping = self.compare(s, result, evidence, 3)
                self.assertEqual(mapping["positions"], [{"line": 1, "relation": "inside_change"}])
                self.assertEqual(mapping["removed_base_ranges"], [[1, 1]])

    def test_no_findings_can_show_base_ranges_but_overflow_or_oversized_input_cannot(self):
        for n in (64, 65):
            # 64 distinct removed stretches fit exactly; never cut a longer list into a complete looking report.
            old = b"".join(f"# drop {i}\n# keep {i}\n".encode() for i in range(n))
            new = b"".join(f"# keep {i}\n".encode() for i in range(n))
            s, result, evidence = self.scenario(old, new)
            _, mapping = self.compare(s, result, evidence, 0)
            if n == 64:
                self.assertEqual(mapping["positions"], [])
                self.assertEqual(mapping["removed_base_ranges"], [[2*i+1, 2*i+1] for i in range(n)])
            else:
                self.assertEqual((mapping["reason"], mapping["positions"], mapping["removed_base_ranges"]),
                                 ("comparison_limit", None, None))
        s, result, evidence = self.scenario(b"# old\n"*1025, gate.FORBIDDEN)
        _, mapping = self.compare(s, result, evidence, 3)
        self.assertEqual(mapping["reason"], "comparison_limit")

    def test_requires_assessment_and_one_selection_before_repository_access(self):
        oid = "a"*40
        base = ("diff-coverage", "--repository", "not-a-repository", "--base", oid, "--result", oid)
        flags = ("--required-quality", "manifest", "--required-quality-sha256", "a"*64,
                 "--reviewed-plan", "plan", "--reviewed-plan-sha256", "b"*64)
        for extra in ((), ("--finding-locations", FILE), ("--assess-change",),
                      ("--assess-change", "--finding-locations", FILE, "--diff-lines"),
                      ("--assess-change", "--finding-locations", "../PRIVATE.py")):
            with self.subTest(extra=extra), patch.object(diff_coverage, "LocalGit") as repository:
                rc, out, err = run_cli(*base, *flags, "--diff-lines", *extra)
                self.assertEqual((rc, out), (2, ""))
                self.assertNotIn("PRIVATE", err)
                repository.assert_not_called()


class LineAlignmentTests(unittest.TestCase):
    def test_exact_table_budget_is_inclusive(self):
        old = [b"a"]*255
        new = [b"b"]*255
        self.assertEqual(finding_diff_lines._unchanged(old, new, monotonic()+10), {})
        with self.assertRaisesRegex(finding_diff_lines._CannotMap, "comparison_limit"):
            finding_diff_lines._unchanged(old, [*new, b"b"], monotonic()+10)

    def test_every_short_alignment_against_independent_enumeration(self):
        sequences = [list(seq) for size in range(4) for seq in product((b"a", b"b"), repeat=size)]
        for old, new in product(sequences, repeat=2):
            for size in range(min(len(old), len(new)), -1, -1):
                solutions = [tuple(zip(left, right)) for left in combinations(range(len(old)), size)
                             for right in combinations(range(len(new)), size)
                             if [old[i] for i in left] == [new[j] for j in right]]
                if solutions:
                    break
            with self.subTest(base=old, result=new):
                if len(solutions) > 1:
                    with self.assertRaisesRegex(finding_diff_lines._CannotMap, "ambiguous_alignment"):
                        finding_diff_lines._unchanged(old, new, monotonic()+10)
                else:
                    actual = finding_diff_lines._unchanged(old, new, monotonic()+10)
                    self.assertEqual(set(actual.values()), {(i+1, j+1) for i, j in solutions[0]})
