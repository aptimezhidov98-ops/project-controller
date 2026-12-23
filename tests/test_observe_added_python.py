"""One selected, actually absent/new path: public CLI and real local Git evidence."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_diff_coverage as fixtures
from test_plan_local import run_cli, task
from test_quality_python import POLICY, raw, sha

from project_controller.git_change_inventory import InventoryError, LocalGit, _run_git
from project_controller.task_plan import inspect_plan

FILE = "pkg/new_module.py"
COMMAND = "observe-added-python"


@unittest.skipUnless(fixtures.GIT, "Git is required for the exact local object checks")
class NewPythonObservation(unittest.TestCase):
    def setUp(self):
        self.repo = fixtures.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.plan, self.policy = [Path(temp.name)/name for name in ("PRIVATE-plan", "PRIVATE-policy")]
        self.repo.put("keep.txt", b"unrelated\n")
        self.base = self.repo.commit()
        self.policy.write_bytes(raw(POLICY))
        self.task = task("rule-task")
        self.task["scope"] = [FILE]
        self.task["inputs"] = {"quality_policy": sha(raw(POLICY)), "review_base_commit": self.base}
        self.document = {"schema_version": 1, "project": "demo", "tasks": [self.task]}

    def add(self, data=b"from pkg.domain import render\n", label=FILE):
        self.repo.put(label, data)
        self.result = self.repo.commit()
        self.task["inputs"]["review_result_commit"] = self.result

    def flags(self):
        data = raw(self.document)
        self.plan.write_bytes(data)
        row, = inspect_plan(self.document)["tasks"]
        return {"repository": str(self.repo.root), "base": self.base, "result": self.result,
                "plan": str(self.plan), "reviewed-plan-sha256": sha(data), "task": self.task["id"],
                "input-revision": row["input_revision"] or "f"*64, "label": FILE,
                "policy": str(self.policy), "policy-sha256": sha(raw(POLICY))}

    @staticmethod
    def invoke(flags, *extra):
        return run_cli(COMMAND, *(v for key, value in flags.items() for v in ("--"+key, value)), *extra)

    def report(self, flags=None, *, status="unverified"):
        rc, output, err = self.invoke(flags or self.flags())
        self.assertEqual((rc, err), ({"violation_observed": 3, "clear_for_rule_only": 0, "unverified": 4}[status], ""))
        obj = json.loads(output)
        self.assertEqual(obj["status"], status)
        self.assertEqual([obj[k] for k in ("review", "acceptance", "authorization")], ["not_evaluated"]*3)
        for private in (str(self.repo.root), "PRIVATE", "keep.txt", "pkg.domain", "pkg.ui", "seen_in_original",
                        "quality_original", "original_sha256", '"draft":', '"next_action":'):
            self.assertNotIn(private, output)
        return obj

    def test_selects_only_one_new_regular_blob_and_does_not_read_worktree(self):
        self.repo.put("other/new.py", b"raise ValueError('PRIVATE other')\n")
        data = b"from pkg.domain import render\n"
        self.add(data)
        self.repo.put(FILE, b"from pkg.ui import render\n")
        with patch("project_controller.git_change_inventory._run_git", wraps=_run_git) as git:
            out = self.report(status="clear_for_rule_only")
        commands = [c.args[2] for c in git.call_args_list]
        self.assertEqual([c[-1] for c in commands if c[0] == "ls-tree"], [":(literal)"+FILE]*2)
        self.assertIn("--no-renames", next(c for c in commands if c[0] == "diff-tree"))
        self.assertEqual([c[-1] for c in commands if c[:2] == ("cat-file", "blob")],
                         [self.repo.git("rev-parse", self.result+":"+FILE)])
        self.assertEqual(out["evidence"]["base_state"], "absent")
        self.assertEqual(out["evidence"]["result_sha256"], sha(data))
        self.assertEqual(out["evidence"]["result_tree"], self.repo.git("rev-parse", self.result+"^{tree}"))
        self.assertEqual(out["lines"], [])

    def test_direct_violation_is_distinct_from_clear_and_partial_observation(self):
        self.add(b"from pkg import *\nimport pkg.ui\n")
        out = self.report(status="violation_observed")
        self.assertEqual(out["lines"], [2])
        self.assertIn("wildcard_import_unresolved", out["issues"])
        before = self.base
        for source, code in ((b"from pkg import *\n", "wildcard_import_unresolved"),
                             (b"def broken(:\n", "unparseable_source"),
                             (b"x=1\n"*400, "source_too_complex"), (b"\xff", "unsupported_source")):
            with self.subTest(code=code):
                self.add(source)
                self.assertEqual(self.base, before)
                self.assertIn(code, self.report()["issues"])

    def test_new_empty_file_not_confused_with_preexisting_empty_blob(self):
        self.add(b"")
        self.assertEqual(self.report(status="clear_for_rule_only")["evidence"]["result_sha256"], sha(b""))
        self.base = self.result
        self.task["inputs"]["review_base_commit"] = self.base
        self.add(b"from pkg.ui import render\n")
        with patch.object(LocalGit, "blob", side_effect=AssertionError("not a new file")):
            self.assertEqual(self.report()["reason"], "not_new_regular_file")

    def test_deletion_anywhere_or_type_change_leaves_possible_move_and_no_blob(self):
        (self.repo.root/"keep.txt").unlink()
        self.add()
        with patch.object(LocalGit, "blob", side_effect=AssertionError("possible move")):
            self.assertEqual(self.report()["reason"], "possible_move")
        oid = self.repo.git("rev-parse", self.base+":keep.txt")
        self.repo.git("update-index", "--add", "--cacheinfo", "120000", oid, "keep.txt")
        self.repo.git("commit", "--no-gpg-sign", "-qm", "type change")
        self.result = self.repo.git("rev-parse", "HEAD")
        self.task["inputs"]["review_result_commit"] = self.result
        with patch.object(LocalGit, "blob", side_effect=AssertionError("changed type")):
            self.assertEqual(self.report()["reason"], "possible_move")

    def test_new_link_is_not_read(self):
        oid = self.repo.git("rev-parse", self.base+":keep.txt")
        self.repo.git("update-index", "--add", "--cacheinfo", "120000", oid, FILE)
        self.repo.git("commit", "--no-gpg-sign", "-qm", "link")
        self.result = self.repo.git("rev-parse", "HEAD")
        self.task["inputs"]["review_result_commit"] = self.result
        with patch.object(LocalGit, "blob", side_effect=AssertionError("link")):
            self.assertEqual(self.report()["reason"], "not_new_regular_file")

    def test_successful_empty_literal_listing_required_not_failed_or_nonempty_response(self):
        self.add()
        for value in (InventoryError("PRIVATE"), b"unexpected", b"100644 blob "+b"a"*40+b"\t"+FILE.encode()+b"\0"):
            def alter(exe, root, args, limit, deadline, *, input_data=None, value=value):
                if args[0] == "ls-tree":
                    if isinstance(value, Exception):
                        raise value
                    return value
                return _run_git(exe, root, args, limit, deadline, input_data=input_data)
            with (self.subTest(value=value), patch("project_controller.git_change_inventory._run_git", side_effect=alter),
                  patch.object(LocalGit, "blob", side_effect=AssertionError("failed absence proof"))):
                self.assertIsNone(self.report()["evidence"])

    def test_raw_tree_and_bytes_must_match_no_retry_or_oversized_positive(self):
        self.add()
        with (patch.object(LocalGit, "regular_blob_at", return_value="b"*40),
              patch.object(LocalGit, "blob", side_effect=AssertionError("conflicting tree"))):
            self.assertEqual(self.report()["reason"], "result_blob_unconfirmed")
        for value in (b"other", b"x"*65537):
            with self.subTest(size=len(value)), patch.object(LocalGit, "blob", return_value=value) as reader:
                self.assertEqual(self.report()["reason"], "result_blob_unconfirmed")
                self.assertEqual(reader.call_count, 1)

    def test_scope_and_two_independent_pins_and_revision_checked_before_git(self):
        self.add()
        flags = self.flags()
        with patch("project_controller.added_python.LocalGit", side_effect=AssertionError("invalid input pins")):
            for field in ("policy-sha256", "reviewed-plan-sha256", "input-revision"):
                with self.subTest(field=field):
                    self.assertIsNone(self.report({**flags, field: "a"*64})["evidence"])
            self.task["scope"].append("other.py")
            self.assertIsNone(self.report()["evidence"])
            self.task["scope"] = [FILE]
            self.task["inputs"]["quality_original"] = sha(b"")
            self.assertIsNone(self.report()["evidence"])
            del self.task["inputs"]["quality_original"]
            self.task["inputs"]["review_base_commit"] = self.result
            self.assertIsNone(self.report()["evidence"])

    def test_same_tree_new_commit_changes_input_revision_and_requires_new_pins(self):
        self.add()
        old = self.flags()
        first = self.report(old, status="clear_for_rule_only")["evidence"]
        self.repo.git("commit", "--allow-empty", "--no-gpg-sign", "-qm", "another commit")
        self.result = self.repo.git("rev-parse", "HEAD")
        self.task["inputs"]["review_result_commit"] = self.result
        fresh = self.flags()
        with patch("project_controller.added_python.LocalGit", side_effect=AssertionError("old revision")):
            self.assertIsNone(self.report({**fresh, "input-revision": old["input-revision"]})["evidence"])
            self.assertIsNone(self.report({**fresh, "result": old["result"]})["evidence"])
        second = self.report(fresh, status="clear_for_rule_only")["evidence"]
        self.assertEqual(first["result_tree"], second["result_tree"])
        self.assertNotEqual(first["result_commit"], second["result_commit"])

    def test_existing_result_must_agree_but_cannot_supply_a_review_or_change_rule_facts(self):
        data = b"import pkg.ui\n"
        self.add(data)
        self.task["assignment_id"] = "run-1"
        row, = inspect_plan(self.document)["tasks"]
        binding = {"input_revision": row["input_revision"], "assignment_id": "run-1",
                   "artifact_sha256": sha(data), "tree": self.repo.git("rev-parse", self.result+"^{tree}")}
        self.task["result"] = {**binding, "definition_revision": row["definition_revision"], "author": "builder"}
        self.task["review"] = {**binding, "reviewer": "reviewer", "decision": "accepted"}
        self.report(status="violation_observed")
        self.task["result"]["artifact_sha256"] = self.task["review"]["artifact_sha256"] = "a"*64
        self.assertEqual(self.report()["reason"], "recorded_result_mismatch")
        self.task["result"]["tree"] = self.task["review"]["tree"] = "b"*40
        with patch.object(LocalGit, "blob", side_effect=AssertionError("conflicting tree")):
            self.assertEqual(self.report()["reason"], "recorded_result_mismatch")
        self.task["result"]["tree"] = binding["tree"]
        with patch("project_controller.added_python.LocalGit", side_effect=AssertionError("stale record")):
            self.assertEqual(self.report()["reason"], "task_record_unconfirmed")

    def test_invalid_policy_duplicate_keys_or_failed_git_inventory_is_not_clear(self):
        self.add()
        data = b'{"schema_version":1,"rule":{},"rule":{}}'
        self.policy.write_bytes(data)
        self.task["inputs"]["quality_policy"] = sha(data)
        flags = {**self.flags(), "policy-sha256": sha(data)}
        with patch("project_controller.added_python.LocalGit", side_effect=AssertionError("invalid policy")):
            self.assertIsNone(self.report(flags)["evidence"])
        self.policy.write_bytes(raw(POLICY))
        self.task["inputs"]["quality_policy"] = sha(raw(POLICY))
        with (patch.object(LocalGit, "changes", side_effect=InventoryError("PRIVATE incomplete inventory")),
              patch.object(LocalGit, "blob", side_effect=AssertionError("missing inventory"))):
            self.assertIsNone(self.report()["evidence"])

    def test_same_object_wrong_tree_mode_is_not_confirmed(self):
        self.add()
        def altered_mode(exe, root, args, limit, deadline, *, input_data=None):
            data = _run_git(exe, root, args, limit, deadline, input_data=input_data)
            if args[0] == "ls-tree" and data:
                return data.replace(b"100644 ", b"100755 ", 1)
            return data
        with (patch("project_controller.git_change_inventory._run_git", side_effect=altered_mode),
              patch.object(LocalGit, "blob", side_effect=AssertionError("tree and diff mode disagree"))):
            self.assertIsNone(self.report()["evidence"])

    def test_observation_never_upgrades_existing_diff_coverage_or_strict_manual_admission(self):
        self.add()
        before = self.repo.call(self.base, self.result)
        self.report(status="clear_for_rule_only")
        after = self.repo.call(self.base, self.result)
        self.assertEqual((before.stdout, before.stderr, before.returncode), (after.stdout, after.stderr, 0))
        changed, = json.loads(after.stdout)["changes"]
        self.assertEqual((changed["status"], changed["coverage"]), ("added", "unverified"))
        flags = self.flags()
        manifest = self.policy.parent / "checks.json"
        data = raw({"schema_version": 1, "project": "demo", "tasks": {self.task["id"]: None}})
        manifest.write_bytes(data)
        rc, out, err = run_cli("plan", "--file", self.plan, "--draft-task", self.task["id"], "--input-revision",
                               flags["input-revision"], "--reviewed-plan-sha256", flags["reviewed-plan-sha256"],
                               "--required-quality", manifest, "--required-quality-sha256", sha(data), "--before-dispatch")
        self.assertEqual((rc, err), (4, ""))
        self.assertIsNone(json.loads(out)["draft"])

    def test_invalid_args_do_not_accept_review_reports_or_echo_bad_paths(self):
        self.add()
        flags = self.flags()
        for bad, extra in (({**flags, "label": "../PRIVATE.py"}, ()), ({**flags, "label": "credentials/key.py"}, ()),
                           ({**flags, "result": "HEAD"}, ()), (flags, ("--verdict", "passed")),
                           (flags, ("--policy", "PRIVATE-duplicate"))):
            with self.subTest(extra=extra):
                rc, out, err = self.invoke(bad, *extra)
                self.assertEqual((rc, out), (2, ""))
                self.assertNotIn("PRIVATE", err)

    def test_output_limits_locations_without_hiding_proven_hits(self):
        self.add(b"import pkg.ui\n"*40)
        out = self.report(status="violation_observed")
        self.assertEqual((out["lines"], out["omitted_lines"]), (list(range(1, 33)), 8))
