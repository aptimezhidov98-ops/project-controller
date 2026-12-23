"""Public CLI checks: strict preparation controls whether any context may be read."""

import json
import unittest
from unittest.mock import patch

import test_diff_coverage as inventory
import test_gate_local as gates
import test_plan_before_dispatch as preparation
from test_plan_local import run_cli

from project_controller.git_change_inventory import LocalGit, _run_git

LABEL = "pkg/worker.py"
BEFORE = b"def prepare():\n    return 'PRIVATE-source-string'\n"
AFTER = gates.ORIGINAL


@unittest.skipUnless(inventory.GIT, "Git is required for exact local input commits")
class StrictContextPreview(unittest.TestCase):
    def setUp(self):
        suite = preparation.PlanBeforeDispatchTests()
        suite.setUp()
        self.addCleanup(suite.doCleanups)
        self.prep = suite
        self.repo = inventory.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)
        self.repo.put(LABEL, BEFORE)
        self.repo.put("unrelated.py", b"from pkg.worker import prepare\n")
        self.base = self.repo.commit()
        self.repo.put(LABEL, AFTER)
        self.repo.put("other.py", b"outside_scope = True\n")
        self.head = self.repo.commit()
        suite.b["inputs"].update(context_base_commit=self.base, context_head_commit=self.head,
                                 opaque_user_input="PRIVATE-never-copy")
        self.save()

    def save(self):
        self.prep.suite.plan_pin = self.prep.fixture.write_plan()

    def flags(self, name="B"):
        return (*self.prep.suite.draft_arguments(name), "--before-dispatch")

    def options(self, label=LABEL):
        return ("--preview-context-file", label, "--context-repository", self.repo.root)

    def test_preview_keeps_exact_strict_payload_and_no_other_text(self):
        self.prep.accept_a()
        args = self.flags()
        code, ordinary, err = run_cli(*args)
        self.assertEqual((code, err), (0, ""))
        self.repo.put(LABEL, b"private uncommitted changes")
        code, stdout, err = run_cli(*args, *self.options())
        self.assertEqual((code, err), (0, ""))
        report = json.loads(stdout)
        self.assertEqual(report["status"], "preview_ready")
        self.assertEqual(report["draft"], json.loads(ordinary)["draft"])
        self.assertEqual((report["authorization"], report["acceptance"]), ("not_evaluated", "not_evaluated"))
        self.assertEqual((report["transmission"], report["execution"]), ("not_performed", "not_performed"))
        context = report["context"]
        self.assertEqual((context["base_commit"], context["head_commit"]), (self.base, self.head))
        self.assertEqual(context["definitions"], [{"name": "prepare", "change": "removed", "before_line": 1, "after_line": None}])
        for private in ("unrelated.py", "other.py", "PRIVATE-source-string", "PRIVATE-never-copy",
                        str(self.prep.candidate), str(self.repo.root), "uncommitted"):
            self.assertNotIn(private, stdout)

    def test_strict_stop_recheck_and_stale_task_echo_original_denial_without_git(self):
        for state in ("stop", "recheck", "stale"):
            if state == "recheck":
                self.prep.accept_a()
                self.prep.suite.manifest["tasks"]["B"] = None
            args = list(self.flags())
            if state == "stale":
                self.prep.b["inputs"]["context_head_commit"] = self.base
                self.save()
                args[args.index("--reviewed-plan-sha256") + 1] = self.prep.suite.plan_pin
            original = run_cli(*args)
            with self.subTest(state=state), patch("project_controller.draft_context.LocalGit") as git:
                self.assertEqual(original, run_cli(*args, *self.options()))
                self.assertEqual(original[0], 4)
                self.assertIsNone(json.loads(original[1])["draft"])
                self.assertNotIn("context", json.loads(original[1]))
                git.assert_not_called()

    def independent(self, *, label=LABEL, base=None, head=None):
        d = self.prep.fixture.plan["tasks"][-1]
        d["scope"] = [label]
        d["inputs"].update(context_base_commit=base or self.base, context_head_commit=head or self.head)
        self.save()
        return d

    def preview(self, name="D", label=LABEL, expected=4):
        code, stdout, err = run_cli(*self.flags(name), *self.options(label))
        self.assertEqual((code, err), (expected, ""))
        result = json.loads(stdout)
        if expected == 4:
            self.assertIsNone(result.get("context"))
            self.assertIsNone(result["draft"])
        return result

    def test_independent_task_d_is_unchanged_and_reads_nothing_beyond_literal_file(self):
        self.independent()
        args = self.flags("D")
        original = run_cli(*args)
        with patch("project_controller.git_change_inventory._run_git", wraps=_run_git) as git:
            code, out, err = run_cli(*args, *self.options())
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["draft"], json.loads(original[1])["draft"])
        queries = [item.args[2] for item in git.call_args_list]
        self.assertEqual([q[-1] for q in queries if q[0] == "ls-tree"], [":(literal)" + LABEL]*2)
        self.assertFalse(any(q[0] == "diff-tree" for q in queries))
        self.assertEqual(sum(q[:2] == ("cat-file", "blob") for q in queries), 2)
        self.assertEqual(original, run_cli(*args))

    def test_missing_bad_input_pins_or_scope_rejected_before_root_is_opened(self):
        d = self.independent()
        for key, value in (("context_base_commit", None), ("context_head_commit", "HEAD"),
                           ("context_head_commit", "0"*40), ("scope", [LABEL, "other.py"]),
                           ("scope", ["other.py"])):
            self.independent()
            with self.subTest(key=key, value=value):
                if key == "scope":
                    d[key] = value
                elif value is None:
                    d["inputs"].pop(key)
                else:
                    d["inputs"][key] = value
                self.save()
                with patch("project_controller.draft_context.LocalGit") as git:
                    self.preview()
                    git.assert_not_called()

    def test_same_tree_other_commit_changes_revision_and_need_fresh_preparation(self):
        self.independent()
        args = list(self.flags("D"))
        prior = self.preview(expected=0)
        self.repo.git("commit", "--allow-empty", "--no-gpg-sign", "-qm", "Second exact commit")
        second = self.repo.git("rev-parse", "HEAD")
        self.independent(head=second)
        args[args.index("--reviewed-plan-sha256")+1] = self.prep.suite.plan_pin
        with patch("project_controller.draft_context.LocalGit") as git:
            code, out, _ = run_cli(*args, *self.options())
            self.assertEqual((code, json.loads(out)["reason"]), (4, "input_revision_mismatch"))
            git.assert_not_called()
        fresh = self.preview(expected=0)
        self.assertEqual(fresh["context"]["head_tree"], prior["context"]["head_tree"])
        self.assertEqual(fresh["context"]["head_commit"], second)
        self.assertNotEqual(prior["draft"]["input_revision"], fresh["draft"]["input_revision"])

    def test_actual_head_must_match_deferred_rule_original(self):
        self.prep.accept_a()
        self.prep.b["inputs"]["context_head_commit"] = self.base
        self.save()
        self.assertEqual(json.loads(run_cli(*self.flags())[1])["status"], "prepared")
        report = self.preview("B")
        self.assertEqual(report["reason"], "context_head_original_mismatch")
        self.independent()
        cases = (b"different observation", b"x"*(65536+1))
        for replacement in cases:
            with self.subTest(length=len(replacement)), patch.object(LocalGit, "blob", return_value=replacement):
                self.assertEqual(self.preview()["reason"], "context_blob_unconfirmed")

    def test_sensitive_draft_not_sanitized_or_copied_and_sensitive_definition_not_named(self):
        d = self.independent()
        d["constraints"] = ["Keep ghp_fixtureMarker out of the report."]
        self.save()
        self.assertIn("ghp_fixtureMarker", run_cli(*self.flags("D"))[1])
        with patch("project_controller.draft_context.LocalGit") as git:
            result = self.preview()
            self.assertEqual(result["reason"], "context_copy_content_unavailable")
            self.assertNotIn("ghp_fixtureMarker", json.dumps(result))
            git.assert_not_called()
        d["constraints"] = ["Keep the original requirements."]
        self.repo.put(LABEL, b"def ghp_fixtureMarker(): pass\n")
        self.independent(head=self.repo.commit())
        result = self.preview()
        self.assertEqual(result["reason"], "context_name_unavailable")
        self.assertNotIn("ghp_fixtureMarker", json.dumps(result))

    def test_no_truncation_or_fallback_for_large_unparseable_or_ambiguous_source(self):
        for data, reason in ((b"x"*65537, "context_unavailable"), (b"def bad(:\n", "context_syntax_unconfirmed"),
                             (b"def f(): pass\ndef f(): pass\n", "context_syntax_unconfirmed"),
                             (b"".join(f"def row_{i}(): pass\n".encode() for i in range(63)), "context_output_limit")):
            with self.subTest(reason=reason):
                self.repo.put(LABEL, data)
                self.independent(head=self.repo.commit())
                self.assertEqual(self.preview()["reason"], reason)

    def test_missing_tree_file_or_link_never_follows_the_working_tree(self):
        self.independent(head="f"*40)
        self.assertEqual(self.preview()["reason"], "context_unavailable")
        (self.repo.root/LABEL).unlink()
        deleted = self.repo.commit()
        self.independent(head=deleted)
        self.assertEqual(self.preview()["reason"], "context_unavailable")
        # A Git index link is reproducible on Windows even when OS symlink privileges are absent.
        other = self.repo.git("rev-parse", self.head + ":other.py")
        self.repo.git("update-index", "--add", "--cacheinfo", "120000", other, LABEL)
        self.repo.git("commit", "--no-gpg-sign", "-qm", "Link entry")
        self.independent(head=self.repo.git("rev-parse", "HEAD"))
        with patch.object(LocalGit, "blob", side_effect=AssertionError("unexpected source read")):
            self.assertEqual(self.preview()["reason"], "context_unavailable")

    def test_same_content_does_not_claim_unchanged_file_mode_or_whole_project(self):
        self.repo.git("update-index", "--chmod=+x", LABEL)
        self.repo.git("commit", "--no-gpg-sign", "-qm", "Mode only")
        self.independent(base=self.head, head=self.repo.git("rev-parse", "HEAD"))
        context = self.preview(expected=0)["context"]
        self.assertEqual((context["content"], context["definitions"]), ("same_bytes", []))
        self.assertNotEqual(context["base_tree"], context["head_tree"])
        self.assertNotIn("unchanged", json.dumps(context))

    def test_invalid_cli_combinations_fail_before_snapshot_or_any_git_read(self):
        flags = self.flags()
        for args in ((*self.prep.suite.draft_arguments("B", strict=False), *self.options()),
                     (*flags[:-1], *self.options()), (*flags, "--context-repository", self.repo.root),
                     (*flags, "--preview-context-file", LABEL), (*flags, *self.options("../pkg.py")),
                     (*flags, *self.options(".hidden/thing.py")), (*flags, *self.options("credentials.py")),
                     (*flags, *self.options(), *self.options()), (*flags, *self.options("ghp_private.py"))):
            with self.subTest(args=args), patch("project_controller.plan.read_snapshot") as snapshot:
                code, stdout, err = run_cli(*args)
                self.assertEqual((code, stdout), (2, ""))
                self.assertNotIn("ghp_private", err)
                snapshot.assert_not_called()

    def test_denial_does_not_repeat_a_credential_shaped_task_identifier(self):
        d = self.independent()
        d["id"] = "ghp_fixture_denied"
        d["depends_on"] = ["B"]
        self.prep.suite.manifest["tasks"][d["id"]] = self.prep.suite.manifest["tasks"].pop("D")
        self.save()
        flags = self.flags(d["id"])
        original = json.loads(run_cli(*flags)[1])
        with patch("project_controller.draft_context.LocalGit") as git:
            code, out, err = run_cli(*flags, *self.options())
            git.assert_not_called()
        self.assertEqual((code, err), (4, ""))
        self.assertNotIn(d["id"], out)
        safe = json.loads(out)
        self.assertEqual((safe["admission"]["status"], safe["reason"]),
                         (original["admission"]["status"], original["reason"]))
        self.assertIsNone(safe["draft"])
