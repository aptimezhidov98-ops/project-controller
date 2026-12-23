"""Public CLI observations on independent pinned local file-check declarations."""

import copy
import json
import unittest
from pathlib import Path

import test_diff_assessment as assessment
import test_gate_local as gate
from test_quality_python import FILE, raw, sha

FILES = (FILE, assessment.SECOND, assessment.THIRD)


@unittest.skipUnless(assessment.inventory.GIT, "Git is required for local file checks")
class ComposedFileChecksTests(unittest.TestCase):
    def setUp(self):
        self.fixture = assessment.DiffAssessmentTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.repo = self.fixture.repo
        self.repo.put(FILES[2], gate.ORIGINAL)
        self.base = self.repo.commit()
        self.repo.put(FILES[2], gate.CLEAR)
        self.result = self.fixture.change_two()
        self.parts = 0

    def entries(self, *, candidate=gate.CLEAR, bound=True):
        pair = (self.base, self.result) if bound else None
        return [self.fixture.evidence(self.result, path, candidate if n == 0 else gate.CLEAR, commit_pair=pair)
                for n, path in enumerate(FILES)]

    def plan(self, entries):
        value = raw({"schema_version": 1, "project": "demo", "tasks": [task for task, _ in entries]})
        self.repo.put("evidence/plan.json", value)
        return ("--reviewed-plan", self.repo.root / "evidence/plan.json", "--reviewed-plan-sha256", sha(value))

    def manifest(self, tasks, *, size=None):
        data = raw({"schema_version": 1, "project": "demo", "tasks": tasks})
        if size is not None:
            data = data.ljust(size, b" ")
        path = self.repo.root / f"PRIVATE-part-{self.parts}.json"
        self.parts += 1
        path.write_bytes(data)
        return ("--part-quality", path, sha(data))

    def parts_for(self, entries):
        return [self.manifest({task["id"]: files}) for task, files in entries]

    def run_parts(self, plan, parts, *, base=None, result=None, extra=()):
        args = [item for part in parts for item in part]
        return self.repo.call(base or self.base, result or self.result, "--compose-file-checks", *plan, *args, *extra)

    def report(self, code, plan, parts, **kwargs):
        run = self.run_parts(plan, parts, **kwargs)
        self.assertEqual((run.returncode, run.stderr), (code, b""), run.stdout)
        self.assertNotIn(b"PRIVATE", run.stdout)
        doc = json.loads(run.stdout)
        self.assertEqual((doc["scope"], doc["acceptance"], doc["authorization"]),
                         ("commit_bound_local_file_checks", "not_evaluated", "not_evaluated"))
        return doc

    def test_partial_complete_order_and_local_read_only(self):
        entries = self.entries()
        plan, parts = self.plan(entries), self.parts_for(entries)
        before = self.repo.git("status", "--porcelain")
        partial = self.report(4, plan, parts[:2])
        self.assertEqual((partial["status"], partial["counts"]), ("partial", {
            "total": 3, "verified_for_scope": 2, "blocked": 0, "unverified": 1}))
        self.assertEqual({row["path"] for row in partial["changes"] if row["coverage"] == "unverified"}, {FILES[2]})
        full = self.report(0, plan, parts)
        self.assertEqual(full["status"], "complete_for_scope")
        self.assertEqual(full, self.report(0, plan, reversed(parts)))
        for key, oid in (("base", self.base), ("result", self.result)):
            self.assertEqual(full[key + "_commit"], oid)
            self.assertEqual(full[key + "_tree"], self.repo.git("rev-parse", oid + "^{tree}"))
        self.assertEqual({row["path"]: row["part_sha256"] for row in full["changes"]},
                         {label: [part[-1]] for label, part in zip(FILES, parts)})
        self.assertEqual(full["reviewed_plan_sha256"], plan[-1])
        self.assertEqual(full["part_sha256"], sorted(part[-1] for part in parts))
        self.assertEqual(self.repo.git("status", "--porcelain"), before)

    def test_replays_nulls_and_competing_claims_never_count_twice(self):
        entries = self.entries()
        plan, parts = self.plan(entries), self.parts_for(entries)
        duplicate = self.report(4, plan, [*parts, parts[0]])
        self.assertEqual(duplicate["counts"]["verified_for_scope"], 2)
        self.assertIn("duplicate_part", duplicate["issues"])
        task, files = entries[0]
        null = self.manifest({task["id"]: None})
        self.assertEqual(self.report(4, plan, [*parts, null])["counts"]["verified_for_scope"], 2)
        null_coverage = self.report(4, plan, [null, *parts[1:]])
        self.assertEqual(null_coverage["counts"]["unverified"], 1)
        other = self.fixture.evidence(self.result, FILE, gate.CLEAR, commit_pair=(self.base, self.result))
        other[0]["id"] = "another-review"
        plan = self.plan([*entries, other])
        omitted = self.report(4, plan, parts)
        self.assertEqual(omitted["counts"]["verified_for_scope"], 2)
        self.assertIn("missing_task_declaration", omitted["issues"])
        conflict = self.report(4, plan, [*parts, self.manifest({"another-review": files})])
        self.assertEqual(conflict["counts"]["verified_for_scope"], 2)

    def test_pins_cannot_be_added_to_a_completed_review_or_reused_for_another_commit(self):
        alternate_result = self.repo.git("commit-tree", self.result + "^{tree}", "-m", "other result")
        alternate_base = self.repo.git("commit-tree", self.base + "^{tree}", "-m", "other base")
        entries = self.entries()
        plan, parts = self.plan(entries), self.parts_for(entries)
        for kwargs in ({"base": alternate_base}, {"result": alternate_result}):
            self.assertEqual(self.report(4, plan, parts, **kwargs)["counts"]["verified_for_scope"], 0)
        old = self.entries(bound=False)
        old_parts = self.parts_for(old)
        self.assertEqual(self.report(4, self.plan(old), old_parts)["counts"]["verified_for_scope"], 0)
        for task, _ in old:
            task["inputs"].update(review_base_commit=self.base, review_result_commit=self.result)
        self.assertEqual(self.report(4, self.plan(old), old_parts)["counts"]["verified_for_scope"], 0)

    def test_changed_evidence_stale_review_and_untrusted_claim(self):
        entries = self.entries()
        plan, parts = self.plan(entries), self.parts_for(entries)
        task, files = entries[0]
        task["review"]["artifact_sha256"] = "1" * 64
        stale_plan = self.plan(entries)
        self.assert_invalid(self.run_parts(plan, parts), 1)
        self.assertEqual(self.report(4, stale_plan, parts)["counts"]["verified_for_scope"], 2)
        task["review"]["artifact_sha256"] = task["result"]["artifact_sha256"]
        fresh_plan = self.plan(entries)
        self.report(0, fresh_plan, parts)
        for key in ("policy", "candidate", "original"):
            file = Path(files[key])
            data = file.read_bytes()
            file.write_bytes(data + b" ")
            try:
                self.assertEqual(self.report(4, fresh_plan, parts)["changes"][0]["coverage"], "unverified")
            finally:
                file.write_bytes(data)
        parts[0] = self.manifest({task["id"]: {"verdict": "passed"}})
        self.assert_invalid(self.run_parts(fresh_plan, parts), 1)

    def test_fresh_mandatory_violation_survives_overlap_missing_and_unbound_review(self):
        self.repo.put(FILE, gate.FORBIDDEN)
        self.result = self.repo.commit()
        entries = self.entries(candidate=gate.FORBIDDEN, bound=False)
        plan, parts = self.plan(entries), self.parts_for(entries)
        for order in ([parts[0], parts[0]], [parts[1], parts[0], parts[0]]):
            doc = self.report(3, plan, order)
            self.assertEqual((doc["status"], doc["counts"]["blocked"]), ("blocked", 1))
            self.assertEqual(doc["changes"][0]["reason"], "forbidden_import")
            self.assertIn("duplicate_part", doc["issues"])

    def test_unbound_negative_review_is_not_current_or_independent_evidence(self):
        entries = self.entries(bound=False)
        entries[0][0]["review"]["decision"] = "changes_requested"
        doc = self.report(4, self.plan(entries), self.parts_for(entries))
        self.assertEqual((doc["counts"]["verified_for_scope"], doc["counts"]["blocked"]), (0, 0))

    def assert_invalid(self, run, code):
        self.assertEqual((run.returncode, run.stdout), (code, b""))
        self.assertTrue(run.stderr)
        self.assertNotIn(b"PRIVATE", run.stderr)
        self.assertNotIn(b"Traceback", run.stderr)

    def test_cli_mixing_syntax_and_individual_combined_byte_limits(self):
        entries = self.entries()
        plan = self.plan(entries)
        for parts in ([], [self.manifest({})] * 9):
            self.assert_invalid(self.run_parts(plan, parts), 2)
        part = self.manifest({})
        for extra in (("--compose-file-checks",), ("--assess-change",), ("--format", "context"),
                      ("--required-quality", "PRIVATE-other"), ("--compare-tests",)):
            self.assert_invalid(self.run_parts(plan, [part], extra=extra), 2)
        allowed = self.manifest({}, size=256 * 1024)
        self.report(4, plan, [allowed, allowed])
        self.assert_invalid(self.run_parts(plan, [allowed, allowed, part]), 1)
        self.assert_invalid(self.run_parts(plan, [self.manifest({}, size=256 * 1024 + 1)]), 1)

    def test_entries_count_repeats_and_empty_inventory_does_not_complete(self):
        task = self.entries()[0][0]
        tasks = [({**copy.deepcopy(task), "id": f"file-{i}"}, None) for i in range(65)]
        plan = self.plan(tasks)
        first = self.manifest({task["id"]: None for task, _ in tasks[:64]})
        more = self.manifest({tasks[-1][0]["id"]: None})
        self.report(4, plan, [first, first], result=self.base)
        self.assert_invalid(self.run_parts(plan, [first, first, more]), 1)
        self.assertEqual(self.report(4, plan, [more], result=self.base)["counts"]["total"], 0)

    def test_partial_cover_includes_added_deleted_unsupported_and_unknown_declarations(self):
        (self.repo.root / FILE).unlink()
        self.repo.put("new.js", b"const flag = true;")
        self.result = self.repo.commit()
        entries = self.entries()
        plan, parts = self.plan(entries), self.parts_for(entries)
        result = self.report(4, plan, parts[1:])
        self.assertEqual(result["counts"], {"total": 4, "verified_for_scope": 2, "blocked": 0, "unverified": 2})
        self.assertEqual({r["path"] for r in result["changes"] if r["coverage"] == "unverified"}, {FILE, "new.js"})
        self.assert_invalid(self.run_parts(plan, [self.manifest({"unknown": None})]), 1)
        self.assert_invalid(self.run_parts(plan, [(*parts[0][:2], "3" * 64)]), 1)

    def test_report_over_limit_is_not_truncated_to_apparent_success(self):
        for i in range(250):
            self.repo.put("名" * 65 + "/" + "語" * 60 + str(i) + ".txt", b"fixture")
        self.result = self.repo.commit()
        self.assert_invalid(self.run_parts(self.plan([]), [self.manifest({})]), 1)

    def test_current_reviewer_refusal_differs_from_old_same_tree_refusal(self):
        entries = self.entries()
        entries[0][0]["review"]["decision"] = "changes_requested"
        plan, parts = self.plan(entries), self.parts_for(entries)
        self.assertEqual(self.report(3, plan, parts)["changes"][0]["reason"], "review_changes_requested")
        other = self.repo.git("commit-tree", self.result + "^{tree}", "-m", "other result")
        self.assertEqual(self.report(4, plan, parts, result=other)["counts"]["blocked"], 0)

    def add_requirement(self, entries, paths, name):
        task = copy.deepcopy(entries[0][0])
        task.pop("review")
        task.pop("result")
        task.update(id=name, scope=list(paths))
        return task, None

    def test_omitting_an_overlapping_multifile_requirement_cannot_improve_coverage(self):
        entries = self.entries()
        pending = self.add_requirement(entries, FILES[:2], "pair-check")
        unrelated = self.add_requirement(entries, ("elsewhere/a.py", "elsewhere/b.py"), "other-check")
        parts = self.parts_for(entries)
        outside = self.plan([*entries, unrelated])
        self.report(0, outside, parts)
        self.report(0, outside, [*parts, self.manifest({"other-check": None})])
        plan = self.plan([*entries, pending, unrelated])
        null = self.manifest({"pair-check": None})
        for declarations in (parts, [*parts, null], [null, *reversed(parts)]):
            report = self.report(4, plan, declarations)
            self.assertEqual(report["counts"], {"total": 3, "verified_for_scope": 1, "unverified": 2, "blocked": 0})
            self.assertEqual({row["path"]: row["coverage"] for row in report["changes"]},
                             {FILES[0]: "unverified", FILES[1]: "unverified", FILES[2]: "verified_for_scope"})

    def test_omitted_multifile_requirement_preserves_direct_block_and_inventory(self):
        self.repo.put(FILE, gate.FORBIDDEN)
        self.result = self.repo.commit()
        entries = self.entries(candidate=gate.FORBIDDEN)
        pending = self.add_requirement(entries, (*FILES[:2], "unmodified.py"), "pending")
        plan, parts = self.plan([*entries, pending]), self.parts_for(entries)
        for declarations in (parts, [self.manifest({"pending": None}), *parts]):
            report = self.report(3, plan, declarations)
            self.assertEqual(report["counts"], {"total": 3, "verified_for_scope": 1, "unverified": 1, "blocked": 1})
            self.assertEqual({row["path"] for row in report["changes"]}, set(FILES))
            self.assertEqual(report["changes"][0]["reason"], "forbidden_import")

    def test_unmappable_mandatory_scope_is_partial_without_erasing_known_file_checks(self):
        entries = self.entries()
        parts = self.parts_for(entries)
        null = self.manifest({"mystery": None})
        for scope in ([], ["pkg/*"]):
            pending = self.add_requirement(entries, scope, "mystery")
            plan = self.plan([*entries, pending])
            for declarations in (parts, [null, *parts]):
                doc = self.report(4, plan, declarations)
                self.assertIn("unmappable_mandatory_scope", doc["issues"])
                self.assertEqual(doc["counts"], {"total": 3, "verified_for_scope": 3, "unverified": 0, "blocked": 0})
