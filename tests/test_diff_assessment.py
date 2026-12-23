"""Public end-to-end aggregate assessment against fixed local Git commits."""

import copy
import json
import unittest
from pathlib import Path

import test_diff_coverage as inventory
import test_gate_local as gate
from test_quality_python import FILE, POLICY, TASK, raw, sha

from project_controller.task_plan import inspect_plan

SECOND = "pkg/second.py"
THIRD = "pkg/third.py"


@unittest.skipUnless(inventory.GIT, "Git is required for local change assessment")
class DiffAssessmentTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture
        for path in (FILE, SECOND):
            fixture.put(path, gate.ORIGINAL)
        self.base = fixture.commit()

    def pin(self, *files):
        payload = raw({"schema_version": 1, "project": "demo", "tasks": [item[0] for item in files]})
        manifest = raw({"schema_version": 1, "project": "demo",
                        "tasks": {item[0]["id"]: item[1] for item in files}})
        self.repo.put("evidence/plan.json", payload)
        self.repo.put("evidence/manifest.json", manifest)
        return ("--reviewed-plan", self.repo.root / "evidence/plan.json", "--reviewed-plan-sha256",
                sha(payload), "--required-quality", self.repo.root / "evidence/manifest.json",
                "--required-quality-sha256", sha(manifest))

    def evidence(self, result, label, candidate, *, approved=True, commit_pair=None):
        fixture = gate.GateLocalTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.fixture(candidate, scope=[label])
        task = copy.deepcopy(fixture.task)
        task["id"] = {FILE: TASK, SECOND: "second-review", THIRD: "third-review"}[label]
        if commit_pair is not None:
            task["inputs"].update(review_base_commit=commit_pair[0], review_result_commit=commit_pair[1])
        task.pop("result")
        task.pop("review")
        row, = inspect_plan({"schema_version": 1, "project": "demo", "tasks": [task]})["tasks"]
        tree = self.repo.git("rev-parse", result + "^{tree}")
        bindings = {"input_revision": row["input_revision"], "assignment_id": task["assignment_id"],
                    "artifact_sha256": sha(candidate), "tree": tree}
        task["result"] = {**bindings, "definition_revision": row["definition_revision"], "author": "builder"}
        if approved:
            task["review"] = {**bindings, "reviewer": "reviewer", "decision": "accepted"}
        return task, {"label": label, **{k: str(fixture.paths[k]) for k in ("policy", "original", "candidate")}}

    def assess(self, result, expected_code, *flags):
        run = self.repo.call(self.base, result, *flags, "--assess-change")
        self.assertEqual((run.returncode, run.stderr), (expected_code, b""))
        document = json.loads(run.stdout)
        self.assertEqual((document["acceptance"], document["authorization"]),
                         ("not_evaluated", "not_evaluated"))
        return document

    def change_two(self, *, first=gate.CLEAR, second=gate.CLEAR):
        self.repo.put(FILE, first)
        self.repo.put(SECOND, second)
        return self.repo.commit()

    def test_one_missing_check_never_verifies_the_whole_change(self):
        result = self.change_two()
        flags = self.pin(self.evidence(result, FILE, gate.CLEAR))
        old = self.repo.report(self.base, result, *flags)
        self.assertNotIn("assessment", old)
        document = self.assess(result, 4, *flags)
        self.assertEqual(document["assessment"]["status"], "recheck")
        self.assertEqual({row["path"]: row["coverage"] for row in document["changes"]},
                         {FILE: "verified_for_scope", SECOND: "unverified"})

    def test_exact_violation_blocks_even_without_review_and_offers_manual_repair(self):
        result = self.change_two(second=gate.FORBIDDEN)
        flags = self.pin(self.evidence(result, SECOND, gate.FORBIDDEN, approved=False))
        document = self.assess(result, 3, *flags)
        assessment = document["assessment"]
        self.assertEqual(assessment["status"], "blocked")
        rows = {row["path"]: row for row in document["changes"]}
        self.assertEqual(rows[FILE]["coverage"], "unverified")
        self.assertEqual((rows[SECOND]["coverage"], rows[SECOND]["reason"]),
                         ("blocked", "forbidden_import"))
        self.assertEqual(rows[SECOND]["finding"], {"rule": "no-ui", "line": 1, "count": 1})
        draft = assessment["repair_draft"]
        self.assertEqual((draft["status"], draft["draft"]["file"], draft["draft"]["lines"]),
                         ("prepared", SECOND, [1]))
        self.assertNotIn("PRIVATE", json.dumps(document))

    def test_both_pinned_clean_files_only_verify_local_scope_and_never_approve(self):
        result = self.change_two()
        flags = self.pin(*(self.evidence(result, label, gate.CLEAR) for label in (FILE, SECOND)))
        before = self.repo.git("status", "--porcelain")
        document = self.assess(result, 0, *flags)
        self.assertEqual(document["assessment"]["status"], "verified_for_scope")
        self.assertIsNone(document["assessment"]["repair_draft"])
        self.assertEqual(before, self.repo.git("status", "--porcelain"))

    def test_stale_review_or_mismatched_policy_never_scores_positive(self):
        result = self.change_two()
        second = self.evidence(result, SECOND, gate.CLEAR)
        first = self.evidence(result, FILE, gate.CLEAR)
        first[0]["review"]["tree"] = "a" * 40
        self.assertEqual(self.assess(result, 4, *self.pin(first, second))["assessment"]["status"], "recheck")
        first[0]["review"]["tree"] = first[0]["result"]["tree"]
        Path(first[1]["policy"]).write_bytes(raw({**POLICY, "rule": {**POLICY["rule"], "module": "pkg.other"}}))
        document = self.assess(result, 4, *self.pin(first, second))
        row = next(item for item in document["changes"] if item["path"] == FILE)
        self.assertEqual(row["reason"], "file_evidence_unavailable")
        self.assertIsNone(document["assessment"]["repair_draft"])

    def test_three_file_repair_requires_fresh_and_complete_evidence(self):
        self.repo.put(THIRD, gate.ORIGINAL)
        self.base = self.repo.commit()
        self.repo.put(THIRD, gate.CLEAR)
        invalid = self.change_two(second=gate.FORBIDDEN)
        repaired = self.change_two()

        old_review = self.evidence(invalid, SECOND, gate.FORBIDDEN)
        first = self.evidence(invalid, FILE, gate.CLEAR)
        blocked = self.assess(invalid, 3, *self.pin(first, old_review))
        self.assertEqual(blocked["assessment"]["status"], "blocked")
        self.assertEqual({row["path"]: row["coverage"] for row in blocked["changes"]},
                         {FILE: "verified_for_scope", SECOND: "blocked", THIRD: "unverified"})

        first, second, third = (self.evidence(repaired, path, gate.CLEAR)
                                for path in (FILE, SECOND, THIRD))
        stale = copy.deepcopy(second)
        stale[0]["review"] = old_review[0]["review"]
        for entries, unverified in (((first, stale, third), SECOND), ((first, second), THIRD)):
            with self.subTest(unverified=unverified):
                pending = self.assess(repaired, 4, *self.pin(*entries))
                self.assertEqual(pending["assessment"]["status"], "recheck")
                self.assertIsNone(pending["assessment"]["repair_draft"])
                self.assertEqual([row["path"] for row in pending["changes"] if row["coverage"] == "unverified"],
                                 [unverified])

        complete = self.assess(repaired, 0, *self.pin(first, second, third))
        self.assertEqual(complete["assessment"]["status"], "verified_for_scope")
        self.assertEqual({row["coverage"] for row in complete["changes"]}, {"verified_for_scope"})

    def previous(self, payload, *, pin=None):
        data = raw(payload)
        self.repo.put("evidence/previous-repair.json", data)
        return ("--previous-repair", self.repo.root / "evidence/previous-repair.json",
                "--previous-repair-sha256", pin or sha(data))

    def test_selected_correction_only_compares_and_three_file_findings_stay_visible(self):
        self.repo.put(THIRD, gate.ORIGINAL)
        self.base = self.repo.commit()
        self.repo.put(THIRD, gate.CLEAR)
        result = self.change_two(first=gate.FORBIDDEN, second=gate.FORBIDDEN * 2)
        first = self.evidence(result, FILE, gate.FORBIDDEN)
        second = self.evidence(result, SECOND, gate.FORBIDDEN * 2)
        flags = self.pin(first, second)
        baseline = self.assess(result, 3, *flags)
        self.assertEqual(baseline["assessment"]["counts"], {"blocked": 2, "unverified": 1, "verified_for_scope": 0})
        repair = baseline["assessment"]["repair_draft"]
        self.assertEqual(repair["draft"]["file"], FILE)
        code, stdout, err = gate.run_cli(
            "gate", "--plan", flags[1], "--reviewed-plan-sha256", flags[3], "--task", first[0]["id"],
            "--input-revision", first[0]["result"]["input_revision"], "--label", FILE,
            "--policy", first[1]["policy"], "--original", first[1]["original"], "--candidate", first[1]["candidate"],
            "--candidate-sha256", sha(gate.FORBIDDEN), "--tree", first[0]["result"]["tree"], "--draft-fix")
        self.assertEqual((code, err), (3, ""))
        self.assertEqual(json.loads(stdout)["repair_draft"], repair)
        previous = self.previous(json.loads(stdout)["repair_draft"])
        before = self.repo.git("status", "--porcelain")
        observed = self.assess(result, 3, *flags, *previous)
        self.assertEqual(self.repo.git("status", "--porcelain"), before)
        self.assertEqual(observed["assessment"].pop("repair_progress")["status"], "same_observed_violation")
        self.assertEqual(observed, baseline)
        changed = copy.deepcopy(repair)
        changed["draft"]["file"] = SECOND
        changed["draft"]["lines"] = [1, 2]
        observed = self.assess(result, 3, *flags, *self.previous(changed))
        self.assertEqual(observed["assessment"].pop("repair_progress")["status"], "not_comparable")
        self.assertEqual(observed, baseline)
        observed = self.assess(result, 3, *flags, *self.previous(repair, pin="0" * 64))
        self.assertEqual(observed["assessment"].pop("repair_progress")["status"], "unknown")
        self.assertEqual(observed, baseline)

    def test_old_repair_does_not_create_new_draft_or_change_verified_or_unverified_assessment(self):
        invalid = self.change_two(second=gate.FORBIDDEN)
        corrected = self.change_two()
        # Complete both commits before writing the caller's evidence files.
        old = self.assess(invalid, 3, *self.pin(self.evidence(invalid, SECOND, gate.FORBIDDEN)))
        previous = self.previous(old["assessment"]["repair_draft"])
        first = self.evidence(corrected, FILE, gate.CLEAR)
        second = self.evidence(corrected, SECOND, gate.CLEAR)
        for evidence, code in (((first, second), 0), ((first,), 4)):
            with self.subTest(code=code):
                flags = self.pin(*evidence)
                baseline = self.assess(corrected, code, *flags)
                observed = self.assess(corrected, code, *flags, *previous)
                self.assertEqual(observed["assessment"].pop("repair_progress")["status"], "not_evaluated")
                self.assertEqual(observed, baseline)
                self.assertIsNone(observed["assessment"]["repair_draft"])

    def test_diff_previous_options_require_assessment_and_exact_pair(self):
        result = self.change_two()
        flags = self.pin(self.evidence(result, FILE, gate.CLEAR), self.evidence(result, SECOND, gate.CLEAR))
        prior = self.previous(None)
        for extra in (prior, ("--assess-change", *prior[:2]), ("--assess-change", *prior[2:]),
                      ("--assess-change", *prior, *prior[:2]), ("--assess-change", *prior[:3], "wrong")):
            with self.subTest(extra=extra):
                run = self.repo.call(self.base, result, *flags, *extra)
                self.assertEqual((run.returncode, run.stdout), (2, b""))

    def test_synthetic_candidate_or_ambiguous_evidence_is_not_a_proven_violation(self):
        result = self.change_two()
        first = self.evidence(result, FILE, gate.FORBIDDEN)
        second = self.evidence(result, SECOND, gate.CLEAR)
        document = self.assess(result, 4, *self.pin(first, second))
        row = next(item for item in document["changes"] if item["path"] == FILE)
        self.assertEqual(row["reason"], "git_blob_mismatch")
        self.assertIsNone(document["assessment"]["repair_draft"])
        duplicate = copy.deepcopy(first)
        duplicate[0]["id"] = "different-review"
        document = self.assess(result, 4, *self.pin(first, second, duplicate))
        row = next(item for item in document["changes"] if item["path"] == FILE)
        self.assertEqual(row["reason"], "ambiguous_file_evidence")
        self.assertIsNone(document["assessment"]["repair_draft"])

    def test_uncovered_delete_rename_and_new_language_remain_visible(self):
        (self.repo.root / FILE).rename(self.repo.root / "moved.py")
        (self.repo.root / SECOND).unlink()
        self.repo.put("extra.js", b"const x = 1;")
        result = self.repo.commit()
        document = self.assess(result, 4, *self.pin())
        self.assertEqual(document["assessment"]["status"], "recheck")
        self.assertEqual({row["path"]: row["status"] for row in document["changes"]},
                         {FILE: "deleted", SECOND: "deleted", "moved.py": "added", "extra.js": "added"})

    def test_no_assessment_without_pins_and_no_positive_empty_assessment(self):
        run = self.repo.call(self.base, self.base, "--assess-change")
        self.assertEqual((run.returncode, run.stdout), (2, b""))
        document = self.assess(self.base, 4, *self.pin())
        self.assertEqual((document["assessment"]["status"], document["changes"]), ("recheck", []))
