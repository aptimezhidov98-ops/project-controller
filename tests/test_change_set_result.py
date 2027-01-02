"""One task owns the exact changed scope, one result and one current review."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_diff_coverage as git_fixture
import test_gate_local as gate
from test_plan_local import run_cli, task
from test_quality_python import POLICY, raw, sha

from project_controller.git_change_inventory import LocalGit
from project_controller.task_plan import inspect_plan

MODE = "python_regular_change_set_v1"
FILES = ["pkg/alpha.py", "pkg/beta.py", "pkg/gamma.py"]
REPO = "example/demo"
CI_POLICY = sha(raw(["tests"]))


@unittest.skipUnless(git_fixture.GIT, "Git is required for exact local change evidence")
class ChangeSetResultTests(unittest.TestCase):
    def setUp(self):
        repo = git_fixture.new_diff_repository(self)
        self.repo = repo
        for label in FILES:
            repo.put(label, gate.ORIGINAL)
        self.base = repo.commit()
        evidence = tempfile.TemporaryDirectory()
        self.addCleanup(evidence.cleanup)
        self.evidence_dir = Path(evidence.name)
        self.policy = self.evidence_dir / "policy.json"
        self.policy.write_bytes(raw(POLICY))
        self.a = task("A")
        self.a.update(scope=FILES[:], assignment_id="job-A", inputs={
            "quality_mode": MODE, "quality_base_commit": self.base, "quality_policy": sha(raw(POLICY)),
            "ci_repository": REPO, "ci_branch": "main", "ci_policy": CI_POLICY,
        })
        self.plan = {"schema_version": 1, "project": "demo", "tasks": [
            self.a, task("B", "A"), task("C", "B"), task("D")
        ]}
        self.entry = {"kind": MODE, "policy": str(self.policy), "result_commit": None, "selected_files": FILES[:]}
        self.manifest = {"schema_version": 2, "project": "demo", "tasks": {
            "A": self.entry, "B": None, "C": None, "D": None
        }}
        self.ci = None
        self.result = None

    def pin_originals(self, sources):
        for label, content in sources.items():
            self.repo.put(label, content)
        self.base = self.repo.commit()
        self.a["inputs"]["quality_base_commit"] = self.base

    def change(self, sources):
        for label, content in zip(FILES, sources):
            self.repo.put(label, content)
        self.result = self.repo.commit()
        self.entry["result_commit"] = self.result
        return self.result

    def bind(self, *, verdict="success", reviewer="reviewer"):
        # Independent oracle: reconstruct the canonical tuple from actual Git plumbing.
        queries = (self.result + "^{tree}", self.base + "^{tree}",
                   *(f"{oid}:{label}" for label in FILES for oid in (self.base, self.result)))
        oids = self.repo.git("rev-parse", *queries).splitlines()
        self.assertEqual(len(oids), len(queries))
        for oid in oids:
            self.assertRegex(oid, r"\A[0-9a-f]{40}\Z")
        tree, base_tree, *file_oids = oids
        entries = [[label, "modified", "100644", "100644", *file_oids[2 * i:2 * i + 2]]
                   for i, label in enumerate(FILES)]
        digest = hashlib.sha256(json.dumps(["pc-change-set-v1", self.base, self.result, base_tree, tree, entries],
                                           ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
        row = next(r for r in inspect_plan(self.plan)["tasks"] if r["id"] == "A")
        bind = {"artifact_sha256": digest, "tree": tree, "input_revision": row["input_revision"],
                "assignment_id": self.a["assignment_id"]}
        self.a["result"] = {**bind, "definition_revision": row["definition_revision"], "author": "builder",
                            "reference": f"https://github.com/{REPO}/commit/{self.result}"}
        self.a["review"] = {**bind, "reviewer": reviewer, "decision": "accepted"}
        self.ci = {"schema_version": 1, "project": "demo", "tasks": {"A": {
            **bind, "repository": REPO, "branch": "main", "commit": self.result,
            "policy": CI_POLICY, "checks": {"tests": verdict}
        }}}
        return digest

    def args(self, mode="assess", name="A", *, legacy=False):
        root = self.evidence_dir
        plan = raw(self.plan)
        manifest = raw(self.manifest)
        for file, data in (("plan.json", plan), ("manifest.json", manifest)):
            (root / file).write_bytes(data)
        flags = ("plan", "--file", root / "plan.json", "--reviewed-plan-sha256", sha(plan),
                 "--required-quality", root / "manifest.json", "--required-quality-sha256", sha(manifest))
        if not legacy:
            flags += ("--change-repository", self.repo.root)
        if self.ci is not None:
            data = raw(self.ci)
            (root / "ci.json").write_bytes(data)
            flags += ("--reviewed-ci", root / "ci.json", "--reviewed-ci-sha256", sha(data), "--ci-repository", self.repo.root)
        if mode == "readiness":
            return (*flags, "--readiness-report")
        row = next(r for r in inspect_plan(self.plan)["tasks"] if r["id"] == name)
        selected = ("--assess-result",) if mode == "assess" else ("--draft-task",)
        return (*flags, *selected, name, "--input-revision", row["input_revision"] or "0"*64,
                *(("--before-dispatch",) if mode == "draft" else ()))

    def report(self, mode="assess", name="A", *, code=None, legacy=False):
        rc, out, err = run_cli(*self.args(mode, name, legacy=legacy))
        self.assertEqual(err, "")
        if code is not None:
            self.assertEqual(rc, code)
        result = json.loads(out)
        self.assertEqual(result["authorization"], "not_evaluated")
        self.assertNotIn(str(self.repo.root), out)
        self.assertNotIn(str(self.evidence_dir), out)
        return result

    def test_uncheckable_pinned_original_is_known_before_issuing_valid_tiny_candidate(self):
        # 341 assignments × 3 significant tokens, then two pass statements:
        # exactly 1025, well inside the independent 64 KiB source byte cap.
        complex_original = b"x=1\n" * 341 + b"pass\npass\n"
        self.assertLess(len(complex_original), 64 * 1024)
        self.pin_originals({FILES[1]: complex_original})
        self.a.pop("assignment_id")
        with patch.object(LocalGit, "changes", side_effect=AssertionError("future result read")):
            code, out, error = run_cli(*self.args("draft", "A"))
        self.assertEqual(error, "")
        prepared = json.loads(out)
        self.assertEqual(prepared["authorization"], "not_evaluated")
        self.assertNotIn("x=1", out)
        # Reproduce the separate post-result quality outcome first. The
        # originally complex file is the only issue even with a tiny valid
        # candidate, exact scope, declared review and confirming CI.
        self.a["assignment_id"] = "job-A"
        self.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        self.bind()
        result = self.report(code=4)
        self.assertEqual([item["verdict"] for item in result["files"]], ["clear", "unverified", "clear"])
        self.assertEqual(result["files"][1]["issues"], ["original:source_too_complex"])
        self.assertEqual(result["review_status"], "accepted")
        self.assertIsNone(result["repair_draft"])
        self.assertEqual((code, prepared["status"], prepared["next_action"], prepared["admission"]["status"],
                          prepared["draft"] is None, result["files"][1]["issues"]),
                         (4, "not_prepared", "recheck", "recheck", True, ["original:source_too_complex"]))
        self.assertEqual(prepared["admission"]["findings"],
                         [{"task": "A", "status": "recheck", "reason": "original_applicability_unconfirmed"}])
        self.assertEqual(prepared["admission"]["original_issues"],
                         [{"file": FILES[1], "side": "original", "code": "source_too_complex"}])

    def test_future_candidate_complexity_remains_a_post_result_issue(self):
        self.a.pop("assignment_id")
        with patch.object(LocalGit, "changes", side_effect=AssertionError("future result read")):
            before = self.report("draft", "A", code=0)
        self.assertNotIn("original_issues", before["admission"])
        self.a["assignment_id"] = "job-A"
        self.change((gate.CLEAR, b"x=1\n" * 341 + b"pass\npass\n", gate.CLEAR))
        self.bind()
        result = self.report(code=4)
        self.assertEqual(result["files"][1]["issues"], ["candidate:source_too_complex"])
        self.assertEqual(result["files"][1]["verdict"], "unverified")

    def test_existing_single_file_composition_cannot_assign_three_files_to_one_task(self):
        result = self.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        # Explicit old manifest with null is incomplete for the multi-file task.
        root = self.evidence_dir
        plan, manifest = raw(self.plan), raw({"schema_version": 1, "project": "demo", "tasks": {"A": None}})
        (root / "plan.json").write_bytes(plan)
        (root / "manifest.json").write_bytes(manifest)
        run = self.repo.call(self.base, result, "--assess-change", "--reviewed-plan", root / "plan.json",
                             "--reviewed-plan-sha256", sha(plan), "--required-quality", root / "manifest.json",
                             "--required-quality-sha256", sha(manifest))
        self.assertEqual((run.returncode, run.stderr), (4, b""))
        document = json.loads(run.stdout)
        self.assertEqual(document["assessment"]["status"], "recheck")
        self.assertEqual([row["reason"] for row in document["changes"]], ["missing_file_evidence"]*3)
        self.assertIsNone(document["assessment"]["repair_draft"])

    def test_one_complete_identity_retains_a_violation_missing_file_and_ci_failure(self):
        self.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        digest = self.bind(verdict="failure")
        self.entry["selected_files"] = FILES[:2]
        result = self.report(code=3)
        self.assertEqual(result["artifact_sha256"], digest)
        self.assertEqual(result["verdict"], "blocked")
        self.assertEqual([r["verdict"] for r in result["files"]], ["clear", "rejected", "unverified"])
        self.assertEqual(result["ci"]["status"], "stop")
        self.assertEqual(result["review_status"], "accepted")
        self.assertEqual(result["repair_draft"]["files"], [{"file": FILES[1], "lines": [1], "omitted": 0}])
        b = self.report("draft", "B", code=4)
        self.assertEqual(b["admission"]["status"], "stop")
        self.assertEqual([f["reason"] for f in b["admission"]["findings"]],
                         ["mandatory_check_blocked", "mandatory_ci_failed"])
        self.report("draft", "C", code=4)
        self.report("draft", "D", code=0)
        rows = {r["id"]: r for r in self.report("readiness", code=0)["tasks"]}
        self.assertEqual((rows["B"]["preparation"], rows["D"]["preparation"]), ("stopped", "ready_for_manual_draft"))

    def test_a_repaired_subset_and_an_old_review_never_confirm_whole_scope(self):
        self.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        old = self.bind()
        self.change((gate.CLEAR, b"from pkg.domain import second\n", gate.CLEAR))
        self.entry["selected_files"] = FILES[:2]
        report = self.report(code=4)
        self.assertNotEqual(report["artifact_sha256"], old)
        self.assertEqual([r["verdict"] for r in report["files"]], ["clear", "clear", "unverified"])
        self.assertEqual(report["review_status"], "unverified")
        self.assertEqual(report["ci"]["status"], "recheck")
        self.report("draft", "B", code=4)
        self.entry["selected_files"] = FILES[:]
        self.assertEqual(self.report(code=4)["review_status"], "unverified")
        self.bind()
        self.assertEqual(self.report(code=0)["verdict"], "verified_for_scope")
        self.report("draft", "B", code=0)
        self.report("draft", "C", code=4)
        self.assertEqual(self.report("draft", "B", legacy=True, code=4)["admission"]["status"], "recheck")

    def test_before_result_does_not_read_future_commit_or_future_file_bytes(self):
        self.a.pop("assignment_id")
        # No result commit chosen; pre-work only reads the base tree and pinned policy.
        with patch.object(LocalGit, "changes", side_effect=AssertionError("future result read")):
            result = self.report("draft", "A", code=0)
        self.assertEqual(result["draft"]["quality_after_result"]["files"], FILES)
        self.assertEqual(result["draft"]["quality_after_result"]["base_commit"], self.base)
        self.assertIsNone(self.report(code=4)["artifact_sha256"])


    def test_exact_commit_and_review_binding_are_not_replaced_by_same_tree_or_old_pins(self):
        self.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        old = self.bind()
        tree = self.a["result"]["tree"]
        alternate = self.repo.git("commit-tree", tree, "-p", self.result, "-m", "different commit")
        self.assertNotEqual(alternate, self.result)
        self.entry["result_commit"] = alternate
        report = self.report(code=4)
        self.assertNotEqual(report["artifact_sha256"], old)
        self.assertEqual((report["tree"], report["review_status"], report["ci"]["status"]), (tree, "unverified", "recheck"))
        self.entry["result_commit"] = self.result
        for field in ("artifact_sha256", "input_revision", "assignment_id", "tree"):
            with self.subTest(field=field):
                previous = dict(self.a["review"])
                self.a["review"][field] = ("different" if field == "assignment_id" else "0" * len(previous[field]))
                self.report(code=4)
                self.a["review"] = previous
        self.a["review"]["reviewer"] = self.a["result"]["author"]
        self.report(code=4)
        self.a["review"]["reviewer"] = "reviewer"
        self.report(code=0)
        # Replacing policy bytes cannot substitute a different rule.
        self.policy.write_bytes(raw({**POLICY, "rule": {**POLICY["rule"], "module": "pkg.other"}}))
        self.report(code=4)

    def test_bad_scope_manifest_or_unknown_mode_fails_closed_before_git_lookup(self):
        self.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        self.bind()
        scope, entry = self.a["scope"][:], dict(self.entry)
        for changed in ([], [FILES[0]], [FILES[0], FILES[0]], [FILES[0], FILES[0].upper()],
                        [FILES[0], "../other.py"], [FILES[0], "secrets/test_private.py"],
                        [f"pkg/file_{n}.py" for n in range(9)]):
            with self.subTest(scope=changed):
                self.a["scope"] = changed
                with patch.object(LocalGit, "changes", side_effect=AssertionError("invalid scope")):
                    self.assertIsNone(self.report(code=4)["artifact_sha256"])
        self.a["scope"] = scope
        for invalid in ({**entry, "selected_files": [FILES[0], FILES[0]]},
                        {**entry, "selected_files": ["pkg/unselected.py"]},
                        {**entry, "result_commit": "HEAD"}, {**entry, "kind": "unknown"},
                        {k: v for k, v in entry.items() if k != "selected_files"}):
            self.manifest["tasks"]["A"] = invalid
            with patch.object(LocalGit, "changes", side_effect=AssertionError("invalid manifest")):
                self.assertIsNone(self.report(code=4)["artifact_sha256"])
        self.manifest["tasks"]["A"] = entry
        self.a["inputs"]["quality_original"] = sha(gate.ORIGINAL)
        with patch.object(LocalGit, "changes", side_effect=AssertionError("legacy conflict")):
            self.report(code=4)

    def test_one_lookup_per_tree_and_one_bounded_batch_per_observation(self):
        self.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        digest = self.bind()
        with (patch.object(LocalGit, "_read", autospec=True, side_effect=LocalGit._read) as reads,
              patch.object(LocalGit, "blobs", autospec=True, side_effect=LocalGit.blobs) as batches):
            result = self.report(code=0)
        self.assertEqual(result["artifact_sha256"], digest)
        self.assertEqual([item["verdict"] for item in result["files"]], ["clear"] * 3)
        self.assertEqual(sum(call.args[1][0] == "ls-tree" for call in reads.call_args_list), 2)
        self.assertEqual(batches.call_count, 1)
        self.assertEqual(len(batches.call_args.args[1]), 2)

    def test_wrong_mode_in_one_tree_cannot_hide_a_different_rejection(self):
        self.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        self.bind()
        read = LocalGit._read
        def changed(repo, args, *rest, **kwargs):
            raw = read(repo, args, *rest, **kwargs)
            if args[0] == "ls-tree" and b"pkg/alpha.py" in raw:
                return raw.replace(b"100644 blob", b"100755 blob", 1)
            return raw
        with patch.object(LocalGit, "_read", changed):
            result = self.report(code=3)
        self.assertIsNone(result["artifact_sha256"])
        self.assertEqual([r["verdict"] for r in result["files"]], ["unverified", "rejected", "clear"])

    def test_only_selected_objects_read_and_corruption_is_local_to_their_users(self):
        self.change((gate.CLEAR, gate.FORBIDDEN, b"unused = 1\n"))
        digest = self.bind()
        self.entry["selected_files"] = FILES[:2]
        batch = LocalGit.blobs
        def damaged(repo, oids, *args, **kwargs):
            self.assertEqual(len(oids), 3)
            values = batch(repo, oids, *args, **kwargs)
            self.assertNotIn(b"unused = 1\n", values.values())
            for oid, data in values.items():
                if data == gate.CLEAR:
                    values[oid] = b"wrong"
            return values
        with patch.object(LocalGit, "blobs", damaged):
            result = self.report(code=3)
        self.assertEqual(result["artifact_sha256"], digest)
        self.assertEqual([r["verdict"] for r in result["files"]], ["unverified", "rejected", "unverified"])
        self.assertEqual(result["files"][2]["reason"], "not_selected")

    def test_broken_batch_preserves_independent_veto_but_cannot_clear_scope(self):
        self.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        self.bind()
        read = LocalGit._read
        for failure in ("ls-tree", "cat-file"):
            def interrupted(repo, args, *rest, failure=failure, **kwargs):
                data = read(repo, args, *rest, **kwargs)
                multi_path = {":(literal)pkg/beta.py", ":(literal)pkg/alpha.py"} <= set(args)
                if args[0] == failure and ("--batch" in args or multi_path):
                    return data[:-1]
                return data
            with self.subTest(failure=failure), patch.object(LocalGit, "_read", interrupted):
                result = self.report(code=3)
                self.assertEqual([r["verdict"] for r in result["files"]], ["unverified", "rejected", "unverified"])
                self.assertEqual(result["verdict"], "blocked")
        self.change((gate.CLEAR, b"x = 1\n", gate.CLEAR))
        self.bind()
        with patch.object(LocalGit, "blobs", side_effect=OSError):
            result = self.report(code=4)
        self.assertEqual([r["verdict"] for r in result["files"]], ["unverified"] * 3)

    def test_inventory_mismatch_and_unsupported_change_never_allow_full_scope(self):
        self.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        self.bind()
        # A separate new path is not a selected member and must never be shown/read.
        self.repo.put("pkg/PRIVATE_extra.py", b"default = 1\n")
        self.result = self.repo.commit()
        self.entry["result_commit"] = self.result
        checked = LocalGit.regular_entries_at
        def regular(repo, tree, paths):
            self.assertEqual(set(paths), set(FILES))
            return checked(repo, tree, paths)
        with patch.object(LocalGit, "regular_entries_at", autospec=True, side_effect=regular) as reads:
            result = self.report(code=3)
        self.assertEqual(reads.call_count, 2)
        self.assertIsNone(result["artifact_sha256"])
        self.assertNotIn("PRIVATE_extra", json.dumps(result))
        self.assertIsNone(result["repair_draft"])
        self.assertEqual(result["ci"]["status"], "recheck")

        # A selected file that is deleted or becomes a symlink is not a supported modification.
        (self.repo.root / FILES[2]).unlink()
        deleted = self.repo.commit()
        self.entry["result_commit"] = deleted
        self.assertEqual(self.report(code=3)["files"][2]["verdict"], "unverified")
        self.repo.put(FILES[2], b"alpha.py")
        self.repo.git("add", FILES[2])
        oid = self.repo.git("hash-object", FILES[2])
        self.repo.git("update-index", "--cacheinfo", f"120000,{oid},{FILES[2]}")
        self.repo.git("commit", "--no-gpg-sign", "-qm", "type change")
        self.entry["result_commit"] = self.repo.git("rev-parse", "HEAD")
        self.assertEqual(self.report(code=3)["files"][2]["verdict"], "unverified")

    def test_byte_caps_corrupt_blob_and_missing_selection_leave_the_whole_review_unverified(self):
        self.change((gate.CLEAR, gate.CLEAR, b"#" + b"x"*65536))
        self.bind()
        result = self.report(code=4)
        self.assertEqual(result["files"][2]["verdict"], "unverified")
        self.assertIsNotNone(result["artifact_sha256"])  # Identity is not proof of readable content.
        self.entry["selected_files"] = []
        with (patch.object(LocalGit, "blob", side_effect=AssertionError("nothing selected")),
              patch.object(LocalGit, "blobs", side_effect=AssertionError("nothing selected"))):
            report = self.report(code=4)
        self.assertEqual([x["reason"] for x in report["files"]], ["not_selected"]*3)
        self.entry["selected_files"] = FILES[:]
        with patch.object(LocalGit, "blobs", side_effect=lambda oids, limit: dict.fromkeys(oids, b"other bytes")):
            self.assertEqual([x["verdict"] for x in self.report(code=4)["files"]], ["unverified"]*3)

    def test_working_tree_and_manifest_order_do_not_substitute_evidence_or_modify_files(self):
        self.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        self.bind()
        original = self.report(code=0)
        self.entry["selected_files"].reverse()
        self.manifest["tasks"] = dict(reversed(list(self.manifest["tasks"].items())))
        self.repo.put(FILES[0], gate.FORBIDDEN)
        before = self.repo.git("status", "--porcelain")
        actual = self.report(code=0)
        self.assertEqual(actual, original)
        self.assertEqual(self.repo.git("status", "--porcelain"), before)
        options = self.args()
        state = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.evidence_dir.iterdir()}
        first, second = run_cli(*options), run_cli(*options)
        self.assertEqual(first, second)
        for code, out, err in (first, second):
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertEqual(json.loads(out), original)
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.evidence_dir.iterdir()}, state)
        for extra in (("--change-repository", self.repo.root), ("--assess-result", "A"),
                      ("--draft-task", "B"), ("--readiness-report",), ("--before-dispatch",)):
            with patch.object(LocalGit, "__init__", side_effect=AssertionError("invalid CLI")):
                self.assertEqual(run_cli(*options, *extra)[0], 2)

    def test_pre_review_observation_and_mixed_manifest_keep_one_shared_observation(self):
        self.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        observed = self.report(code=4)
        self.assertIsNotNone(observed["artifact_sha256"])
        self.assertEqual(observed["review_status"], "unverified")
        self.bind()
        # A separate, ordinary legacy check stays in the same manifest without redefining A.
        legacy = gate.GateLocalTests()
        legacy.setUp()
        self.addCleanup(legacy.doCleanups)
        legacy.fixture(gate.CLEAR)
        peer = legacy.task
        peer["id"] = "E"
        self.plan["tasks"].append(peer)
        row = next(r for r in inspect_plan(self.plan)["tasks"] if r["id"] == "E")
        peer["result"]["definition_revision"] = row["definition_revision"]
        for binding in (peer["result"], peer["review"]):
            binding["input_revision"] = row["input_revision"]
        self.manifest["tasks"]["E"] = {"label": gate.FILE, **{key: str(legacy.paths[key])
                                      for key in ("policy", "original", "candidate")}}
        self.plan["tasks"][1]["depends_on"].append("E")
        self.plan["tasks"].append(task("F", "A"))
        self.manifest["tasks"]["F"] = None
        from project_controller.git_change_inventory import LocalChangeSet
        with patch.object(LocalChangeSet, "read", wraps=LocalChangeSet.read) as observe:
            rows = {r["id"]: r for r in self.report("readiness", code=0)["tasks"]}
        self.assertEqual(observe.call_count, 1)
        self.assertEqual((rows["B"]["preparation"], rows["F"]["preparation"]),
                         ("ready_for_manual_draft", "ready_for_manual_draft"))
        self.report("draft", "B", code=0)
