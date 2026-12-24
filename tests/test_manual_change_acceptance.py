"""An explicit manual transition writes a new exact plan, never the source."""

import json
import os
import stat
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import test_change_set_result as changes
import test_gate_local as gate
from test_plan_local import task
from test_quality_python import run_cli, sha

from project_controller import manual_acceptance, project_plan_save
from project_controller.change_set_result import observe_change_set
from project_controller.gate import evaluate_file_gate
from project_controller.task_plan import MAX_BYTES, inspect_plan


@unittest.skipUnless(changes.git_fixture.GIT, "Git is required for exact local change evidence")
class ManualAcceptanceTests(unittest.TestCase):
    def setUp(self):
        fixture = changes.ChangeSetResultTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.target = fixture.evidence_dir / "accepted.json"

    def reviewed(self, *, candidate=None, ci="success"):
        f = self.fixture
        f.change(candidate or (gate.CLEAR, gate.CLEAR, gate.CLEAR))
        f.bind(verdict=ci)
        f.a["review"]["decision"] = "reviewed"
        self.flags = f.args()
        self.source = f.evidence_dir / "plan.json"

    def preview(self, *, code=None, extra=()):
        rc, out, err = run_cli(*self.flags, "--acceptance-preview", "--output-plan", self.target, *extra)
        self.assertEqual(err, "")
        if code is not None:
            self.assertEqual(rc, code)
        result = json.loads(out)
        self.assertEqual(result["authorization"], "not_evaluated")
        self.assertFalse(self.target.exists())
        return result

    def confirm_options(self, token, *, target=None):
        flags = list(self.flags)
        flags[flags.index("--assess-result")] = "--accept-result"
        return (*flags, "--output-plan", target or self.target, "--confirm-acceptance", token)

    def confirm(self, token, *, expected=0, target=None):
        rc, out, err = run_cli(*self.confirm_options(token, target=target))
        self.assertEqual((rc, err), (expected, ""))
        result = json.loads(out)
        self.assertEqual(result["authorization"], "not_evaluated")
        return result["manual_acceptance"]

    def token(self):
        report = self.preview(code=0)
        self.assertEqual(report["verdict"], "recheck")  # Reviewed is not yet accepted.
        entry = report["manual_acceptance"]
        self.assertEqual(entry["status"], "eligible")
        self.assertEqual(entry["findings"], [])
        self.assertRegex(entry["confirmation_sha256"], r"^[0-9a-f]{64}$")
        return entry["confirmation_sha256"]

    def test_explicit_transition_preserves_exact_source_and_other_inputs(self):
        self.reviewed()
        # Baseline: a reviewed whole result is not yet accepted.
        self.assertEqual(self.fixture.report(code=4)["review_status"], "reviewed")
        self.fixture.report("draft", "B", code=4)
        self.fixture.report("draft", "C", code=4)
        self.fixture.report("draft", "D", code=0)
        self.flags = self.fixture.args()
        token = self.token()
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.fixture.evidence_dir.iterdir()}
        git_before = self.fixture.repo.git("status", "--porcelain")
        result = self.confirm(token)
        self.assertEqual(result["status"], "published")
        expected = deepcopy(self.fixture.plan)
        expected["tasks"][0]["review"]["decision"] = "accepted"
        self.assertEqual(json.loads(self.target.read_bytes()), expected)
        self.assertEqual(result["output_sha256"], sha(self.target.read_bytes()))
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}, before)
        self.assertEqual(self.fixture.repo.git("status", "--porcelain"), git_before)
        stages = {r["id"]: r for r in inspect_plan(expected)["tasks"]}
        for name, rc in (("B", 0), ("C", 4), ("D", 0)):
            flags = list(self.flags)
            flags[flags.index("--file") + 1] = self.target
            flags[flags.index("--reviewed-plan-sha256") + 1] = sha(self.target.read_bytes())
            i = flags.index("--assess-result")
            flags[i:i+2] = ["--draft-task", name]
            flags[flags.index("--input-revision") + 1] = stages[name]["input_revision"] or "0"*64
            self.assertEqual(run_cli(*flags, "--before-dispatch")[0], rc)
        self.assertEqual(self.confirm(token, expected=4)["status"], "incomplete")
        self.assertEqual(json.loads(self.target.read_bytes()), expected)

    def test_blocked_partial_then_current_review_not_automatic_acceptance(self):
        self.reviewed(candidate=(gate.CLEAR, gate.FORBIDDEN, gate.CLEAR), ci="failure")
        self.fixture.entry["selected_files"] = changes.FILES[:2]
        self.flags = self.fixture.args()
        preview = self.preview(code=3)
        self.assertEqual((preview["manual_acceptance"]["status"], preview["manual_acceptance"]["confirmation_sha256"]),
                         ("blocked", None))
        self.assertEqual(preview["manual_acceptance"]["findings"], [
            {"task": "A", "status": "stop", "reason": "mandatory_check_blocked"},
            {"task": "A", "status": "stop", "reason": "mandatory_ci_failed"},
        ])
        self.assertNotEqual(self.confirm("a"*64, expected=3)["status"], "published")
        self.fixture.change((gate.CLEAR, b"from pkg.domain import second\n", gate.CLEAR))
        self.flags = self.fixture.args()
        incomplete = self.preview(code=4)["manual_acceptance"]
        self.assertEqual(incomplete["status"], "incomplete")
        self.assertEqual(incomplete["findings"], [
            {"task": "A", "status": "recheck", "reason": "mandatory_check_unconfirmed"},
            {"task": "A", "status": "recheck", "reason": "mandatory_ci_unconfirmed"},
        ])
        self.fixture.bind()
        self.fixture.a["review"]["decision"] = "reviewed"
        self.fixture.entry["selected_files"] = changes.FILES[:]
        self.flags = self.fixture.args()
        self.token()

    def test_bad_confirmation_and_other_output_or_source_inode_never_publish(self):
        self.reviewed()
        token = self.token()
        different = self.target.with_name("another.json")
        self.confirm(token, expected=4, target=different)
        self.assertFalse(different.exists())
        self.confirm("0"*64, expected=4)
        replacement = self.source.with_name("replacement.json")
        replacement.write_bytes(self.source.read_bytes())
        replacement.replace(self.source)
        self.assertNotEqual(token, self.token())
        self.assertEqual(self.confirm(token, expected=4)["status"], "incomplete")
        self.assertFalse(self.target.exists())

    def test_fresh_checks_after_temp_write_reject_changed_source_or_evidence(self):
        self.reviewed()
        token = self.token()
        fsync = os.fsync
        for path in (self.source, self.fixture.evidence_dir / "manifest.json",
                     self.fixture.evidence_dir / "ci.json", self.fixture.policy):
            original = path.read_bytes()
            def mutate(fd, path=path, original=original):
                fsync(fd)
                path.write_bytes(original + b" ")
            with self.subTest(path=path.name), patch("project_controller.project_plan_save.os.fsync", side_effect=mutate):
                self.confirm(token, expected=4)
            self.assertFalse(self.target.exists())
            path.write_bytes(original)
            token = self.token()

    def test_one_concurrent_new_publication_never_clobbers(self):
        self.reviewed()
        token = self.token()
        flags = self.confirm_options(token)
        def run():
            return subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, flags)],
                                  capture_output=True, timeout=30, check=False)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(run) for _ in range(2)]
            results = [f.result() for f in outcomes]
        self.assertEqual(sorted(r.returncode for r in results), [0, 4])
        self.assertEqual(json.loads(self.target.read_bytes())["tasks"][0]["review"]["decision"], "accepted")
        data = self.target.read_bytes()
        self.confirm(token, expected=4)
        self.assertEqual(self.target.read_bytes(), data)

    def test_global_ci_diagnostic_or_bad_review_cannot_newly_accept(self):
        self.reviewed()
        original = deepcopy(self.fixture.a["review"])
        for review in (None, {**original, "reviewer": "builder"}, {**original, "decision": "changes_requested"},
                       {**original, "decision": "accepted"}, {**original, "tree": "a"*40}):
            if review is None:
                self.fixture.a.pop("review", None)
            else:
                self.fixture.a["review"] = review
            self.flags = self.fixture.args()
            report = self.preview(code=3 if review and review["decision"] == "changes_requested" else 4)
            self.assertIsNone(report["manual_acceptance"]["confirmation_sha256"])
        self.fixture.a["review"] = original
        self.fixture.ci["tasks"]["outside"] = None
        self.flags = self.fixture.args()
        self.assertEqual(self.preview(code=4)["manual_acceptance"]["status"], "incomplete")

    def test_output_must_be_explicit_new_json_in_same_parent_and_source_not_linked(self):
        self.reviewed()
        token = self.token()
        for destination in (self.source, self.fixture.repo.root / "other.json",
                            self.target.with_name(".git.json"), self.target.with_suffix(".py")):
            result = self.confirm(token, expected=4, target=destination)
            self.assertEqual(result["status"], "incomplete")
        alias = self.source.with_name("alias.json")
        try:
            os.link(self.source, alias)
        except OSError:
            # Unsupported platforms still exercise the same rejection on metadata.
            real = os.lstat
            def linked(path, *args, **kwargs):
                info = real(path, *args, **kwargs)
                if Path(path).name == self.source.name:
                    return type("Metadata", (), {**{field: getattr(info, field) for field in dir(info) if field.startswith("st_")},
                                                   "st_nlink": 2})()
                return info
            with patch("project_controller.project_plan_view.os.lstat", side_effect=linked):
                self.assertEqual(self.preview(code=4)["manual_acceptance"]["status"], "incomplete")
        else:
            self.assertEqual(self.preview(code=4)["manual_acceptance"]["status"], "incomplete")
            alias.unlink()
        self.assertFalse(self.target.exists())

    def test_postpublication_same_bytes_wrong_inode_is_uncertain_and_never_deleted(self):
        self.reviewed()
        token = self.token()
        publish = project_plan_save._publish
        def replaced(temp, target, parent):
            publish(temp, target, parent)
            data = self.target.read_bytes()
            other = self.target.with_name("replacement.json")
            other.write_bytes(data)
            other.replace(self.target)
        with patch("project_controller.project_plan_save._publish", side_effect=replaced):
            result = self.confirm(token, expected=4)
        self.assertEqual(result["status"], "publication_unconfirmed")
        self.assertTrue(self.target.is_file())
        previous = self.target.read_bytes()
        self.confirm(token, expected=4)
        self.assertEqual(self.target.read_bytes(), previous)

    def test_new_candidate_with_no_ci_requirement_and_blocked_ancestor(self):
        f = self.fixture
        for key in ("ci_repository", "ci_branch", "ci_policy"):
            f.a["inputs"].pop(key)
        self.reviewed()
        f.ci = None
        self.flags = f.args()
        self.token()
        # A's accepted-in-plan ancestor still must pass its own current local rule.
        peer = gate.GateLocalTests()
        peer.setUp()
        self.addCleanup(peer.doCleanups)
        peer.fixture(gate.FORBIDDEN)
        task = peer.task
        task["id"] = "E"
        f.plan["tasks"].append(task)
        row = next(r for r in inspect_plan(f.plan)["tasks"] if r["id"] == "E")
        task["result"]["definition_revision"] = row["definition_revision"]
        for binding in (task["result"], task["review"]):
            binding["input_revision"] = row["input_revision"]
        f.a["depends_on"] = ["E"]
        f.manifest["tasks"]["E"] = {"label": gate.FILE, **{
            name: str(peer.paths[name]) for name in ("policy", "original", "candidate")}}
        f.bind()
        f.a["review"]["decision"] = "reviewed"
        f.ci = None
        self.flags = f.args()
        manual = self.preview(code=3)["manual_acceptance"]
        self.assertEqual(manual["status"], "blocked")
        self.assertEqual(manual["findings"], [{"task": "E", "status": "stop", "reason": "mandatory_check_blocked"}])

    def test_confirm_rejects_mixed_or_repeated_flags_before_any_file_read(self):
        self.reviewed()
        token = self.token()
        options = self.confirm_options(token)
        for extra in (("--acceptance-preview",), ("--assess-result", "A"), ("--draft-task", "A"),
                      ("--confirm-acceptance", token), ("--output-plan", self.target),
                      ("--readiness-report",), ("--before-dispatch",)):
            with patch("project_controller.manual_acceptance.read_bound_plan", side_effect=AssertionError):
                self.assertEqual(run_cli(*options, *extra)[0], 2)
        self.assertFalse(self.target.exists())

    def test_redirected_source_and_parent_are_not_followed(self):
        self.reviewed()
        token = self.token()
        if os.name != "nt":
            moved = self.source.with_name("original.json")
            self.source.rename(moved)
            self.source.symlink_to(moved)
            self.confirm(token, expected=4)
            self.source.unlink()
            moved.rename(self.source)
        else:
            # Existing Windows path-handle implementation's metadata guard must
            # reject a redirected leaf even on systems without link permissions.
            actual = os.lstat
            def redirected(path, *args, **kwargs):
                info = actual(path, *args, **kwargs)
                if Path(path).name == self.source.name:
                    return type("Metadata", (), {**{field: getattr(info, field) for field in dir(info) if field.startswith("st_")},
                                                   "st_file_attributes": stat.FILE_ATTRIBUTE_REPARSE_POINT})()
                return info
            with patch("project_controller.project_plan_view.os.lstat", side_effect=redirected):
                self.confirm(token, expected=4)
        self.assertFalse(self.target.exists())

    def test_source_replaced_during_stage_and_replaced_parent_refuse_before_publish(self):
        self.reviewed()
        token = self.token()
        sync = os.fsync
        def replaced(fd):
            sync(fd)
            copy = self.source.with_name("copy.json")
            copy.write_bytes(self.source.read_bytes())
            copy.replace(self.source)
        with patch("project_controller.project_plan_save.os.fsync", side_effect=replaced):
            self.confirm(token, expected=4)
        self.assertFalse(self.target.exists())
        if os.name != "nt":
            token = self.token()
            folder = self.source.parent
            moved = folder.with_name(folder.name + "-moved")
            # Replace a synthetic parent with copies of the unchanged source and pins.
            # Restore test fixture afterwards, regardless of the verification result.
            originals = {p.name: p.read_bytes() for p in folder.iterdir()}
            folder.rename(moved)
            folder.mkdir()
            try:
                for name, data in originals.items():
                    (folder / name).write_bytes(data)
                self.confirm(token, expected=4)
                self.assertFalse(self.target.exists())
            finally:
                for name in originals:
                    (folder / name).unlink()
                folder.rmdir()
                moved.rename(folder)

    def test_prospective_plan_byte_limit_is_not_weakened_by_json_reencoding(self):
        self.reviewed()
        for i in range(26):
            extra = task(f"large{i}")
            extra["goal"], extra["criteria"] = "я"*512, ["я"*512]*3
            self.fixture.plan["tasks"].append(extra)
        self.flags = self.fixture.args()
        self.assertLess(self.source.stat().st_size, MAX_BYTES)
        self.assertGreater(len(json.dumps(self.fixture.plan, ensure_ascii=True).encode("ascii")), MAX_BYTES)
        report = self.preview(code=4)
        self.assertIsNone(report["manual_acceptance"]["confirmation_sha256"])
        self.assertFalse(self.target.exists())

    def test_exact_fresh_candidate_differs_from_old_confirmation_even_at_same_tree(self):
        self.reviewed()
        token = self.token()
        f = self.fixture
        tree = f.a["result"]["tree"]
        f.result = f.repo.git("commit-tree", tree, "-p", f.result, "-m", "fresh result commit")
        f.entry["result_commit"] = f.result
        f.bind()
        f.a["review"]["decision"] = "reviewed"
        self.flags = f.args()
        newer = self.token()
        self.assertNotEqual(token, newer)
        self.confirm(token, expected=4)
        self.assertFalse(self.target.exists())
        for flag, value in (("--accept-result", "B"), ("--input-revision", "c"*64)):
            flags = list(self.confirm_options(newer))
            flags[flags.index(flag) + 1] = value
            rc, out, err = run_cli(*flags)
            self.assertEqual((rc, err), (4, ""))
            self.assertEqual(json.loads(out)["manual_acceptance"]["status"], "incomplete")
        self.assertEqual(self.confirm(newer)["status"], "published")

    def test_required_ci_missing_stale_or_invalid_cannot_produce_a_confirmation(self):
        self.reviewed()
        valid = deepcopy(self.fixture.ci)
        for key in ("commit", "tree", "assignment_id", "input_revision", "policy"):
            self.fixture.ci = deepcopy(valid)
            old = self.fixture.ci["tasks"]["A"][key]
            self.fixture.ci["tasks"]["A"][key] = "d"*len(old) if key != "assignment_id" else "other-job"
            self.flags = self.fixture.args()
            self.assertEqual(self.preview(code=4)["manual_acceptance"]["status"], "incomplete")
        self.fixture.ci = None
        self.flags = self.fixture.args()
        self.assertEqual(self.preview(code=4)["manual_acceptance"]["status"], "incomplete")
        self.fixture.ci = {**valid, "project": "wrong"}
        self.flags = self.fixture.args()
        self.assertEqual(self.preview(code=4)["manual_acceptance"]["status"], "incomplete")

    def test_replaced_temporary_candidate_is_never_published_or_deleted_as_ours(self):
        self.reviewed()
        token = self.token()
        confirm_pins = manual_acceptance._confirm_pins
        replaced = []
        def check(request, checks):
            confirm_pins(request, checks)
            for pending in self.source.parent.glob(".pc-plan-*.tmp"):
                if not replaced:
                    foreign = self.source.parent / "replacement.tmp"
                    foreign.write_bytes(pending.read_bytes())
                    foreign.replace(pending)
                    replaced.append(pending)
        with patch("project_controller.manual_acceptance._confirm_pins", side_effect=check):
            self.confirm(token, expected=4)
        self.assertEqual(len(replaced), 1)
        self.assertTrue(replaced[0].is_file())
        self.assertFalse(self.target.exists())

    def _bind_ancestor(self, name, candidate, ci):
        f = self.fixture
        peer = gate.GateLocalTests()
        peer.setUp()
        self.addCleanup(peer.doCleanups)
        peer.fixture(candidate)
        item = peer.task
        item["id"] = name
        item["inputs"].update(ci_repository=changes.REPO, ci_branch="main", ci_policy=changes.CI_POLICY)
        f.repo.put(gate.FILE, candidate)
        # A's result stays pinned to its earlier, exact three-file change.
        f.repo.put("fixture-ancestor.txt", str(len(f.repo.git("rev-list", "HEAD").splitlines())).encode())
        commit = f.repo.commit()
        tree = f.repo.git("rev-parse", commit + "^{tree}")
        item["result"]["reference"] = f"https://github.com/{changes.REPO}/commit/{commit}"
        f.plan["tasks"] = [old for old in f.plan["tasks"] if old["id"] != name] + [item]
        row = next(r for r in inspect_plan(f.plan)["tasks"] if r["id"] == name)
        item["result"]["definition_revision"] = row["definition_revision"]
        for binding in (item["result"], item["review"]):
            binding.update(input_revision=row["input_revision"], tree=tree)
        f.a["depends_on"] = [name]
        f.manifest["tasks"][name] = {"label": gate.FILE, **{
            key: str(peer.paths[key]) for key in ("policy", "original", "candidate")}}
        f.bind()
        f.a["review"]["decision"] = "reviewed"
        f.ci["tasks"][name] = {
            "repository": changes.REPO, "branch": "main", "commit": commit, "tree": tree,
            "policy": changes.CI_POLICY, "input_revision": row["input_revision"],
            "assignment_id": item["assignment_id"], "artifact_sha256": sha(candidate),
            "checks": {"tests": ci},
        }

    def test_manual_diagnostics_retain_all_ancestor_and_selected_ci_facts_without_changing_ordinary_view(self):
        self.reviewed()
        self._bind_ancestor("E", gate.FORBIDDEN, "failure")
        f = self.fixture
        for outcome, selected_ci, expected in (
                ("failure", "success", [
                    {"task": "E", "status": "stop", "reason": "mandatory_check_blocked"},
                    {"task": "E", "status": "stop", "reason": "mandatory_ci_failed"}]),
                ("pending", "pending", [
                    {"task": "A", "status": "recheck", "reason": "mandatory_ci_unconfirmed"},
                    {"task": "E", "status": "stop", "reason": "mandatory_check_blocked"},
                    {"task": "E", "status": "recheck", "reason": "mandatory_ci_unconfirmed"}]),
        ):
            with self.subTest(outcome=outcome, selected=selected_ci):
                f.ci["tasks"]["E"]["checks"]["tests"] = outcome
                f.ci["tasks"]["A"]["checks"]["tests"] = selected_ci
                self.flags = f.args()
                code, out, err = run_cli(*self.flags)
                self.assertEqual((code, err), (4, ""))
                ordinary = json.loads(out)
                with (patch("project_controller.admission.evaluate_file_gate", wraps=evaluate_file_gate) as ancestor,
                      patch("project_controller.admission.observe_change_set", wraps=observe_change_set) as selected):
                    report = self.preview(code=3)
                details = report.pop("manual_acceptance")
                self.assertEqual(report, ordinary)
                self.assertEqual((details["status"], details["findings"], details["confirmation_sha256"]),
                                 ("blocked", expected, None))
                self.assertEqual((ancestor.call_count, selected.call_count), (1, 1))
                self.assertEqual(self.confirm("a"*64, expected=3)["findings"], expected)
        self._bind_ancestor("E", gate.CLEAR, "unknown")
        self.flags = f.args()
        manual = self.preview(code=4)["manual_acceptance"]
        self.assertEqual((manual["status"], manual["findings"]),
                         ("incomplete", [{"task": "E", "status": "recheck", "reason": "mandatory_ci_unconfirmed"}]))
        f.ci["tasks"]["E"]["checks"]["tests"] = "success"
        self.flags = f.args()
        self.token()

    def test_manual_diagnostics_mask_sensitive_ancestor_identity(self):
        self.reviewed()
        name = "ghp_fixture_marker"
        self._bind_ancestor(name, gate.FORBIDDEN, "pending")
        self.flags = self.fixture.args()
        report = self.preview(code=3)
        self.assertNotIn(name, json.dumps(report))
        self.assertEqual(report["manual_acceptance"]["findings"], [
            {"task": None, "status": "stop", "reason": "mandatory_check_blocked"},
            {"task": None, "status": "recheck", "reason": "mandatory_ci_unconfirmed"},
        ])
