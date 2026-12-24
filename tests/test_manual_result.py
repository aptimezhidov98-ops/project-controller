"""Record only the receipt of a current, exactly identified change set."""

import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from unittest.mock import patch

import test_change_set_result as changes
import test_gate_local as gate
from test_quality_python import raw, run_cli, sha

from project_controller import project_plan_save
from project_controller.task_plan import inspect_plan


@unittest.skipUnless(changes.git_fixture.GIT, "Git is required for exact local change evidence")
class ManualResultTests(unittest.TestCase):
    def setUp(self):
        fixture = changes.ChangeSetResultTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.source = fixture.evidence_dir / "plan.json"
        self.manifest = fixture.evidence_dir / "manifest.json"
        self.output = fixture.evidence_dir / "received.json"
        fixture.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        fixture.bind()
        # Independent oracle via actual Git, not the receipt implementation.
        self.expected = fixture.a.pop("result")
        fixture.a.pop("review")
        fixture.ci = None
        fixture.entry["selected_files"] = changes.FILES[:2]
        self.flags = self.options()

    def options(self):
        args = list(self.fixture.args())
        args[args.index("--assess-result")] = "--record-result"
        return [*args, "--output-plan", self.output, "--result-author", "builder"]

    def invoke(self, *mode, code=0, flags=None):
        rc, out, err = run_cli(*(self.flags if flags is None else flags), *mode)
        self.assertEqual((rc, err), (code, ""))
        result = json.loads(out)
        self.assertEqual(result["authorization"], "not_evaluated")
        self.assertEqual(result["acceptance"], "not_evaluated")
        self.assertNotIn(str(self.fixture.evidence_dir), out)
        self.assertNotIn(str(self.fixture.repo.root), out)
        return result

    def preview(self, *, code=0, flags=None):
        report = self.invoke("--result-preview", code=code, flags=flags)
        self.assertFalse(self.output.exists())
        return report

    def token(self):
        report = self.preview()
        entry = report["manual_result"]
        self.assertEqual(entry["status"], "recordable")
        self.assertRegex(entry["confirmation_sha256"], r"^[0-9a-f]{64}$")
        return entry["confirmation_sha256"]

    def confirm(self, token, *, code=0, flags=None):
        return self.invoke("--confirm-result", token, code=code, flags=flags)["manual_result"]

    def selected_args(self, *mode, source=None):
        args = [*self.flags[:-4]]
        idx = args.index("--record-result")
        args[idx:idx+2] = list(mode)
        if source is not None:
            args[args.index("--file") + 1] = source
            args[args.index("--reviewed-plan-sha256") + 1] = sha(source.read_bytes())
        return args

    def test_receipt_is_not_acceptance_even_with_violation_and_unchecked_file(self):
        f = self.fixture
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in f.evidence_dir.iterdir()}
        git = f.repo.git("status", "--porcelain")
        ordinary_rc, ordinary_out, err = run_cli(*self.selected_args("--assess-result", "A"))
        self.assertEqual((ordinary_rc, err), (3, ""))
        preview = self.preview()
        self.assertEqual({k: v for k, v in preview.items() if k != "manual_result"}, json.loads(ordinary_out))
        self.assertEqual(preview["artifact_sha256"], self.expected["artifact_sha256"])
        self.assertEqual(preview["tree"], self.expected["tree"])
        self.assertEqual([x["verdict"] for x in preview["files"]], ["clear", "rejected", "unverified"])
        self.assertEqual(preview["verdict"], "blocked")
        self.assertEqual(preview["review_status"], "unverified")
        self.assertEqual(preview["ci"]["status"], "recheck")
        token = preview["manual_result"]["confirmation_sha256"]
        self.assertEqual(self.token(), token)
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before})
        result = self.confirm(token)
        self.assertEqual(result["status"], "published")
        expected = deepcopy(f.plan)
        expected["tasks"][0]["result"] = self.expected
        self.assertEqual(json.loads(self.output.read_bytes()), expected)
        self.assertEqual(result["output_sha256"], sha(self.output.read_bytes()))
        self.assertEqual(preview["manual_result"]["prospective_sha256"], result["output_sha256"])
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before})
        self.assertEqual(git, f.repo.git("status", "--porcelain"))
        rows = {r["id"]: r for r in inspect_plan(expected)["tasks"]}
        self.assertEqual((rows["A"]["stage"], rows["A"]["result_status"]), ("produced", "applicable"))
        for name, code in (("B", 4), ("C", 4), ("D", 0)):
            flags = self.selected_args("--draft-task", name, source=self.output)
            flags[flags.index("--input-revision") + 1] = rows[name]["input_revision"] or "0"*64
            self.assertEqual(run_cli(*flags, "--before-dispatch")[0], code)
        after = self.selected_args("--assess-result", "A", source=self.output)
        self.assertEqual(run_cli(*after)[0], 3)
        self.assertEqual(run_cli(*after, "--acceptance-preview", "--output-plan", f.evidence_dir / "accepted.json")[0], 3)
        self.assertEqual(self.confirm(token, code=4)["status"], "incomplete")
        self.assertEqual(json.loads(self.output.read_bytes()), expected)

    def test_clear_and_unselected_are_not_reviewed_or_accepted(self):
        f = self.fixture
        f.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        f.bind()
        oracle = f.a.pop("result")
        f.a.pop("review")
        f.ci = None
        f.entry["selected_files"] = []
        self.flags = self.options()
        preview = self.preview()
        self.assertEqual(preview["verdict"], "recheck")
        self.assertTrue(all(x["verdict"] == "unverified" for x in preview["files"]))
        self.confirm(preview["manual_result"]["confirmation_sha256"])
        self.assertEqual(json.loads(self.output.read_bytes())["tasks"][0]["result"], oracle)

    def test_unassigned_blocked_or_any_prior_result_and_review_do_not_record(self):
        f = self.fixture
        original = deepcopy(f.a)
        for modify in (
            lambda a: a.pop("assignment_id"),
            lambda a: a["inputs"].update(unknown=None),
            lambda a: a["depends_on"].append("D"),
            lambda a: a.update(result=deepcopy(self.expected)),
            lambda a: a.update(result={**self.expected, "assignment_id": "old-job"}),
            lambda a: a.update(result=self.expected, review={**{k: self.expected[k] for k in
                ("input_revision", "assignment_id", "artifact_sha256", "tree")}, "reviewer": "reviewer", "decision": "reviewed"}),
        ):
            f.a.clear()
            f.a.update(deepcopy(original))
            modify(f.a)
            self.flags = self.options()
            self.assertIsNone(self.preview(code=4)["manual_result"]["confirmation_sha256"])
        f.a.clear()
        f.a.update(original)
        self.flags = self.options()
        bad = [*self.flags]
        bad[bad.index("--input-revision") + 1] = "0"*64
        self.assertIsNone(self.preview(code=4, flags=bad)["manual_result"]["confirmation_sha256"])
        self.token()

    def test_manifest_policy_and_identity_must_be_confirmed(self):
        f = self.fixture
        for override in ("--reviewed-plan-sha256", "--required-quality-sha256"):
            flags = [*self.flags]
            flags[flags.index(override) + 1] = "0"*64
            self.assertIsNone(self.preview(code=4, flags=flags)["manual_result"]["confirmation_sha256"])
        good = f.policy.read_bytes()
        f.policy.write_bytes(good + b" ")
        self.assertIsNone(self.preview(code=4)["manual_result"]["confirmation_sha256"])
        f.policy.write_bytes(good)
        for commit in (None, "0"*40, f.base):
            f.entry["result_commit"] = commit
            self.flags = self.options()
            self.assertIsNone(self.preview(code=4)["manual_result"]["confirmation_sha256"])
        f.entry["result_commit"] = f.result
        f.a["scope"] = changes.FILES[:2]
        self.flags = self.options()
        self.assertIsNone(self.preview(code=4)["manual_result"]["confirmation_sha256"])
        f.a["scope"] = changes.FILES[:]
        self.flags = self.options()
        self.token()
        invalid_root = list(self.flags)
        invalid_root[invalid_root.index("--change-repository") + 1] = f.repo.root / "pkg"
        self.assertIsNone(self.preview(code=4, flags=invalid_root)["manual_result"]["confirmation_sha256"])
        f.repo.put("pkg/extra.py", gate.CLEAR)
        f.entry["result_commit"] = f.repo.commit()
        self.flags = self.options()
        self.assertIsNone(self.preview(code=4)["manual_result"]["confirmation_sha256"])
        # A non-regular modification cannot be disguised as an ordinary whole-set result.
        (f.repo.root / "pkg/extra.py").unlink()
        (f.repo.root / changes.FILES[0]).unlink()
        f.entry["result_commit"] = f.repo.commit()
        self.flags = self.options()
        self.assertIsNone(self.preview(code=4)["manual_result"]["confirmation_sha256"])

    def test_token_binds_author_destination_and_exact_commit_even_on_same_tree(self):
        f = self.fixture
        token = self.token()
        for flag, value in (("--result-author", "other"), ("--output-plan", self.output.with_name("another.json"))):
            flags = list(self.flags)
            flags[flags.index(flag) + 1] = value
            self.assertEqual(self.confirm(token, code=4, flags=flags)["status"], "incomplete")
            self.assertFalse(self.output.with_name("another.json").exists())
        alternate = f.repo.git("commit-tree", self.expected["tree"], "-p", f.result, "-m", "different commit")
        self.assertNotEqual(alternate, f.result)
        f.entry["result_commit"] = alternate
        self.manifest.write_bytes(raw(f.manifest))
        self.flags[self.flags.index("--required-quality-sha256") + 1] = sha(self.manifest.read_bytes())
        self.confirm(token, code=4)
        new = self.preview()
        self.assertEqual(new["tree"], self.expected["tree"])
        self.assertNotEqual(new["artifact_sha256"], self.expected["artifact_sha256"])

    def test_current_assignment_and_declared_repository_reference(self):
        f = self.fixture
        token = self.token()
        f.a["assignment_id"] = "new-assignment"
        for field in ("ci_repository", "ci_branch", "ci_policy"):
            f.a["inputs"].pop(field)
        self.flags = self.options()
        self.confirm(token, code=4)
        new = self.preview()
        self.assertNotEqual(token, new["manual_result"]["confirmation_sha256"])
        self.assertEqual(new["ci"]["status"], "not_required")
        self.confirm(new["manual_result"]["confirmation_sha256"])
        result = json.loads(self.output.read_bytes())["tasks"][0]["result"]
        self.assertEqual(result["assignment_id"], "new-assignment")
        self.assertNotIn("reference", result)
        self.assertEqual(result["artifact_sha256"], self.expected["artifact_sha256"])

    def test_ordinary_file_and_directory_bindings_for_receipt(self):
        f = self.fixture
        for path in (self.source, self.manifest, f.policy):
            alias = path.with_name("alias.json")
            try:
                os.link(path, alias)
            except OSError:
                # A platform without hardlink support can still test the link-count contract.
                lstat = os.lstat
                def linked(name, *args, path=path, lstat=lstat, **kwargs):
                    info = lstat(name, *args, **kwargs)
                    if os.path.basename(name) == path.name:
                        return type("Metadata", (), {**{field: getattr(info, field) for field in dir(info)
                                                       if field.startswith("st_")}, "st_nlink": 2})()
                    return info
                with patch("project_controller.project_plan_view.os.lstat", side_effect=linked):
                    self.assertIsNone(self.preview(code=4)["manual_result"]["confirmation_sha256"])
            else:
                self.assertIsNone(self.preview(code=4)["manual_result"]["confirmation_sha256"])
                alias.unlink()
        linked_policy = f.evidence_dir / "linked-policy.json"
        try:
            linked_policy.symlink_to(f.policy)
        except (OSError, NotImplementedError):
            pass
        else:
            f.entry["policy"] = str(linked_policy)
            self.flags = self.options()
            self.assertIsNone(self.preview(code=4)["manual_result"]["confirmation_sha256"])
            f.entry["policy"] = str(f.policy)
        self.flags = self.options()
        self.token()

    def test_same_bytes_replacement_and_changes_during_staging_are_rechecked(self):
        token = self.token()
        for path in (self.source, self.manifest, self.fixture.policy):
            with self.subTest(path=path.name):
                replacement = path.with_name("replacement.json")
                replacement.write_bytes(path.read_bytes())
                replacement.replace(path)
                self.assertEqual(self.confirm(token, code=4)["status"], "incomplete")
                self.assertFalse(self.output.exists())
                token = self.token()
        write = project_plan_save._write_bytes
        for path in (self.source, self.manifest, self.fixture.policy):
            original = path.read_bytes()
            def mutate(fd, data, path=path, original=original):
                write(fd, data)
                path.write_bytes(original + b" ")
            with self.subTest(path=path.name), patch.object(project_plan_save, "_write_bytes", side_effect=mutate):
                self.confirm(token, code=4)
            self.assertFalse(self.output.exists())
            path.write_bytes(original)
            token = self.token()

    def test_output_path_and_concurrent_receipt_never_clobber(self):
        token = self.token()
        for path in (self.source, self.manifest, self.fixture.repo.root / "other.json",
                     self.output.with_name(".git.json"), self.output.with_suffix(".py")):
            flags = list(self.flags)
            flags[flags.index("--output-plan") + 1] = path
            self.confirm(token, code=4, flags=flags)
        self.output.write_bytes(b"existing")
        self.confirm(token, code=4)
        self.assertEqual(self.output.read_bytes(), b"existing")
        self.output.unlink()
        def run():
            return subprocess.run([sys.executable, "-B", "-m", "project_controller",
                                   *map(str, self.flags), "--confirm-result", token],
                                  capture_output=True, timeout=30, check=False)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(run) for _ in range(2)]
            results = [f.result() for f in outcomes]
        self.assertEqual(sorted(r.returncode for r in results), [0, 4])
        data = self.output.read_bytes()
        self.confirm(token, code=4)
        self.assertEqual(self.output.read_bytes(), data)

    def test_postpublication_same_bytes_wrong_inode_is_uncertain(self):
        token = self.token()
        publish = project_plan_save._publish
        def replaced(temp, target, parent):
            publish(temp, target, parent)
            replacement = self.output.with_name("replacement.json")
            replacement.write_bytes(self.output.read_bytes())
            replacement.replace(self.output)
        with patch.object(project_plan_save, "_publish", side_effect=replaced):
            result = self.confirm(token, code=4)
        self.assertEqual(result["status"], "publication_unconfirmed")
        self.assertIsNone(result["output_sha256"])
        data = self.output.read_bytes()
        self.confirm(token, code=4)
        self.assertEqual(self.output.read_bytes(), data)

    def test_old_and_new_cli_modes_cannot_mix_or_repeat(self):
        valid = ("--result-preview",)
        invalid = (
            (), ("--result-preview", "--result-preview"), ("--confirm-result", "a"*64, "--result-preview"),
            ("--confirm-result", "bad"), (*valid, "--record-result", "A"),
            (*valid, "--result-author", "builder"), (*valid, "--output-plan", self.output),
            (*valid, "--accept-result", "A"), (*valid, "--assess-result", "A"),
            (*valid, "--acceptance-preview"), (*valid, "--confirm-acceptance", "a"*64),
            (*valid, "--draft-task", "B"), (*valid, "--before-dispatch"),
            (*valid, "--coordination"), (*valid, "--readiness-report"),
            (*valid, "--reviewed-ci", self.manifest), (*valid, "--context-repository", self.fixture.repo.root),
        )
        for mode in invalid:
            with self.subTest(mode=mode):
                rc, out, _ = run_cli(*self.flags, *mode)
                self.assertEqual((rc, out), (2, ""))
                self.assertFalse(self.output.exists())
        self.token()
