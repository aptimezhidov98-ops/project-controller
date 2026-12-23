"""Cross-command checks for selected newly added Python files in an assessed diff."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_diff_assessment as assessment
import test_diff_coverage as fixtures
from test_plan_local import run_cli, task
from test_quality_python import POLICY, raw, sha

from project_controller.git_change_inventory import InventoryError, LocalGit, _run_git
from project_controller.task_plan import inspect_plan, read_snapshot


@unittest.skipUnless(fixtures.GIT, "Git is required for local aggregate observations")
class AddedFileAssessmentTests(unittest.TestCase):
    def setUp(self):
        self.repo = fixtures.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.policy = self.directory / "PRIVATE-policy.json"
        self.policy.write_bytes(raw(POLICY))
        self.repo.put("keep.txt", b"original\n")
        self.base = self.repo.commit()
        self.files = {"A": b"import pkg.ui\n" * 36 + b"from pkg import *\n", "B": b"from pkg.domain import render\n",
                      "C": b"value = 1\n" * 400, "D": b'print("PRIVATE-unselected")\n'}

    def prepare(self, *, files=None, deletion=False):
        if deletion:
            (self.repo.root/"keep.txt").unlink()
        paths = {key: f"pkg/{key.lower()}.py" for key in (files or self.files)}
        for key, data in (files or self.files).items():
            self.repo.put(paths[key], data)
        self.result = self.repo.commit()
        self.plan = {"schema_version": 1, "project": "demo", "tasks": [
            {**task(key), "scope": [label], "inputs": {
                "quality_policy": sha(raw(POLICY)), "review_base_commit": self.base, "review_result_commit": self.result,
            }} for key, label in paths.items()]}
        self.write()

    def write(self):
        plan, manifest = self.directory/"PRIVATE-plan", self.directory/"PRIVATE-checks"
        document = raw(self.plan)
        declarations = raw({"schema_version": 1, "project": "demo", "tasks": {t["id"]: None for t in self.plan["tasks"]}})
        plan.write_bytes(document)
        manifest.write_bytes(declarations)
        self.evidence = ["--reviewed-plan", str(plan), "--reviewed-plan-sha256", sha(document),
                         "--required-quality", str(manifest), "--required-quality-sha256", sha(declarations)]
        rows = {r["id"]: r["input_revision"] for r in inspect_plan(self.plan)["tasks"]}
        self.selections = {t["id"]: [t["id"], rows[t["id"]], t["scope"][0], str(self.policy), sha(raw(POLICY))]
                           for t in self.plan["tasks"]}

    def aggregate(self, selections, *, extra=(), assess=True, code=4):
        flags = [value for selection in selections for value in ("--observe-added", *selection)]
        result = run_cli("diff-coverage", "--repository", self.repo.root, "--base", self.base, "--result", self.result,
                         *self.evidence, *(["--assess-change"] if assess else []), *flags, *extra)
        rc, output, err = result
        self.assertEqual(rc, code, err or output[:200])
        self.assertNotIn("PRIVATE", output + err)
        if code in (1, 2):
            self.assertEqual(output, "")
            return None
        self.assertEqual(err, "")
        doc = json.loads(output)
        self.assertEqual((doc["authorization"], doc["acceptance"]), ("not_evaluated", "not_evaluated"))
        return doc

    def standalone(self, selection):
        keys = ("--task", "--input-revision", "--label", "--policy", "--policy-sha256")
        rc, stdout, err = run_cli("observe-added-python", "--repository", self.repo.root, "--base", self.base,
                                  "--result", self.result, "--plan", self.evidence[1], *self.evidence[2:4],
                                  *(v for pair in zip(keys, selection) for v in pair))
        self.assertEqual(err, "")
        doc = json.loads(stdout)
        self.assertEqual(rc, {"clear_for_rule_only": 0, "violation_observed": 3, "unverified": 4}[doc["status"]])
        return doc

    def test_selected_reports_match_single_observations_in_actual_diff_order(self):
        self.prepare()
        choices = [self.selections[k] for k in ("C", "A", "B")]
        old = self.aggregate([], code=4)
        self.assertEqual(old["assessment"]["counts"]["unverified"], 4)
        with (patch("project_controller.git_change_inventory._run_git", wraps=_run_git) as git,
              patch("project_controller.file_evidence_inventory.read_snapshot", wraps=read_snapshot) as read_plan):
            doc = self.aggregate(choices, code=3)
        self.assertEqual(read_plan.call_count, 1)
        commands = [c.args[2] for c in git.call_args_list]
        self.assertEqual([cmd[-1] for cmd in commands if cmd[:2] == ("rev-parse", "--verify")],
                         [self.base+"^{tree}", self.result+"^{tree}"])
        self.assertEqual(sum(cmd[0] == "diff-tree" for cmd in commands), 1)
        self.assertEqual(sum(cmd[0] == "ls-tree" for cmd in commands), 6)
        self.assertEqual(sorted(cmd[-1] for cmd in commands if cmd[:2] == ("cat-file", "blob")),
                         sorted(self.repo.git("rev-parse", self.result+":"+s[2]) for s in choices))
        self.assertEqual(doc, self.aggregate(reversed(choices), code=3))
        args = [v for chosen in choices for v in ("--observe-added", *chosen)]
        process = self.repo.call(self.base, self.result, *self.evidence, "--assess-change", *args)
        self.assertEqual((process.returncode, process.stderr, json.loads(process.stdout)), (3, b"", doc))
        rows = {r["path"]: r for r in doc["changes"]}
        for selection in choices:
            self.assertEqual(rows[selection[2]]["added_rule_observation"], self.standalone(selection))
        self.assertEqual(rows["pkg/a.py"]["added_rule_observation"]["omitted_lines"], 4)
        self.assertEqual(rows["pkg/a.py"]["coverage"], "blocked")
        self.assertIn("source_too_complex", rows["pkg/c.py"]["added_rule_observation"]["issues"])
        self.assertNotIn("added_rule_observation", rows["pkg/d.py"])
        self.assertIsNone(doc["assessment"]["repair_draft"])
        self.assertEqual(doc["assessment"]["counts"], {"verified_for_scope": 0, "blocked": 1, "unverified": 3})

    def test_clear_only_does_not_verify_or_create_repair_and_dirty_worktree_is_ignored(self):
        self.prepare()
        selection = self.selections["B"]
        self.repo.put(selection[2], b"import pkg.ui\n")
        doc = self.aggregate([selection])
        row = next(r for r in doc["changes"] if r["path"] == selection[2])
        self.assertEqual(row["added_rule_observation"]["status"], "clear_for_rule_only")
        self.assertEqual((row["coverage"], doc["assessment"]["status"]), ("unverified", "recheck"))
        self.assertIsNone(doc["assessment"]["repair_draft"])

    def test_two_different_pin_failures_do_not_hide_an_independent_violation(self):
        self.prepare()
        a, b, c = [self.selections[k] for k in "ABC"]
        b[1] = "0"*64
        c[4] = "1"*64
        doc = self.aggregate([b, a, c], code=3)
        rows = {r["path"]: r for r in doc["changes"]}
        for selection in (b, c):
            self.assertEqual(rows[selection[2]]["added_rule_observation"], self.standalone(selection))
            self.assertIsNone(rows[selection[2]]["added_rule_observation"]["evidence"])
        self.assertEqual(doc["assessment"]["counts"]["blocked"], 1)

    def test_absence_failures_and_possible_move_have_no_positive_observation(self):
        self.prepare()
        with (patch.object(LocalGit, "path_absent", side_effect=InventoryError("PRIVATE")),
              patch.object(LocalGit, "blob", side_effect=AssertionError("absence was not proven"))):
            choice = self.selections["A"]
            doc = self.aggregate([choice])
            self.assertEqual(doc["changes"][0]["added_rule_observation"], self.standalone(choice))
        self.prepare(deletion=True)
        with patch.object(LocalGit, "blob", side_effect=AssertionError("possible move")):
            doc = self.aggregate([self.selections["A"]])
            row = next(r for r in doc["changes"] if r["path"] == "pkg/a.py")
            self.assertEqual(row["added_rule_observation"]["reason"], "possible_move")

    def test_limits_and_duplicate_task_or_path_are_rejected_before_io(self):
        self.prepare(files={"F"+str(i): f"v = {i}\n".encode() for i in range(9)})
        choices = list(self.selections.values())
        doc = self.aggregate(choices[:8])
        self.assertEqual(sum("added_rule_observation" in r for r in doc["changes"]), 8)
        bad_scope = choices[1].copy()
        bad_scope[2] = choices[0][2]
        bad_task = choices[1].copy()
        bad_task[0] = choices[0][0]
        with patch("project_controller.diff_coverage.LocalGit", side_effect=AssertionError("invalid input")):
            for selections in (choices, [choices[0], bad_scope], [choices[0], bad_task], [choices[0], choices[0]]):
                self.aggregate(selections, code=2)
            self.aggregate(choices[:1], assess=False, code=2)
            self.aggregate(choices[:1], extra=("--format", "context"), code=2)
            self.aggregate(choices[:1], extra=("--compose-file-checks",), code=2)
            for index, value in ((1, "bad-revision"), (2, "../PRIVATE.py"), (4, "bad-pin")):
                bad = choices[0].copy()
                bad[index] = value
                self.aggregate([bad], code=2)

    def test_outside_selection_does_not_create_new_inventory_row(self):
        self.prepare()
        bad = self.selections["A"].copy()
        bad[2] = "pkg/not_changed.py"
        with patch.object(LocalGit, "blob", side_effect=AssertionError("out-of-diff request")):
            self.aggregate([self.selections["B"], bad], code=1)

    def test_selected_new_rule_cannot_erase_an_existing_block_or_replace_its_manual_draft(self):
        existing = assessment.DiffAssessmentTests()
        existing.setUp()
        self.addCleanup(existing.doCleanups)
        self.repo, self.base = existing.repo, existing.base
        self.repo.put(assessment.FILE, assessment.gate.FORBIDDEN)
        self.prepare(files={"B": b"v = 1\n"})
        previous = existing.evidence(self.result, assessment.FILE, assessment.gate.FORBIDDEN)
        self.plan["tasks"].append(previous[0])
        selection = self.selections["B"]
        self.evidence = list(existing.pin(previous, (self.plan["tasks"][0], None)))
        old = self.aggregate([], code=3)
        self.assertEqual(old["assessment"]["repair_draft"]["draft"]["file"], assessment.FILE)
        doc = self.aggregate([selection], code=3)
        row = next(r for r in doc["changes"] if r["path"] == selection[2])
        self.assertEqual(row.pop("added_rule_observation")["status"], "clear_for_rule_only")
        self.assertEqual(doc, old)

    def test_stale_same_tree_pair_and_symlink_are_not_observed_as_clean_files(self):
        self.prepare()
        self.repo.git("commit", "--allow-empty", "--no-gpg-sign", "-qm", "empty")
        self.result = self.repo.git("rev-parse", "HEAD")
        selection = self.selections["B"]
        with patch.object(LocalGit, "blob", side_effect=AssertionError("stale definition")):
            doc = self.aggregate([selection])
            row = next(r for r in doc["changes"] if r["path"] == selection[2])
            self.assertEqual(row["added_rule_observation"], self.standalone(selection))
            self.assertEqual(row["added_rule_observation"]["reason"], "task_pins_unconfirmed")
        oid = self.repo.git("rev-parse", self.result+":"+selection[2])
        self.repo.git("update-index", "--add", "--cacheinfo", "120000", oid, selection[2])
        self.repo.git("commit", "--no-gpg-sign", "-qm", "link")
        self.result = self.repo.git("rev-parse", "HEAD")
        for t in self.plan["tasks"]:
            t["inputs"]["review_result_commit"] = self.result
        self.write()
        selection = self.selections["B"]
        with patch.object(LocalGit, "blob", side_effect=AssertionError("nonregular file")):
            doc = self.aggregate([selection])
            row = next(r for r in doc["changes"] if r["path"] == selection[2])
            self.assertEqual(row["added_rule_observation"], self.standalone(selection))
            self.assertEqual(row["added_rule_observation"]["reason"], "not_new_regular_file")

    def test_later_git_timeout_is_unknown_without_erasing_earlier_observed_violation(self):
        self.prepare()
        earlier, later = [self.selections[k] for k in ("A", "B")]
        lookup = LocalGit.regular_blob_at
        def checked(repo, tree, path, *, expected_mode):
            if path == later[2]:
                raise InventoryError("PRIVATE comparison deadline")
            return lookup(repo, tree, path, expected_mode=expected_mode)
        with patch.object(LocalGit, "regular_blob_at", checked):
            doc = self.aggregate([later, earlier], code=3)
            rows = {r["path"]: r for r in doc["changes"]}
            self.assertEqual(rows[earlier[2]]["coverage"], "blocked")
            self.assertEqual(rows[later[2]]["added_rule_observation"], self.standalone(later))
            self.assertEqual(rows[later[2]]["added_rule_observation"]["status"], "unverified")
