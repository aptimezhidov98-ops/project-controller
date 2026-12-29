"""Revisions of explicitly declared repair attempts; no automatic retry."""

import hashlib
import json
import subprocess
import sys
import unittest
from copy import deepcopy
from unittest.mock import patch

import test_change_set_result as changes
import test_gate_local as gate
from test_quality_python import raw, run_cli, sha

from project_controller import project_plan_save
from project_controller.task_plan import inspect_plan


def repair_id(document, task):
    result = task["result"]
    fields = ["manual-repair-assignment-v1", document["project"], task["id"],
              result["assignment_id"], result["input_revision"], result["artifact_sha256"], result["tree"]]
    return "repair-" + hashlib.sha256(json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()[:56]


@unittest.skipUnless(changes.git_fixture.GIT, "Git is required for exact local change evidence")
class ManualRepairTests(unittest.TestCase):
    def setUp(self):
        f = changes.ChangeSetResultTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        f.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        f.bind(verdict="failure")
        f.a["review"]["decision"] = "changes_requested"
        f.entry["selected_files"] = changes.FILES[:2]
        self.source = f.evidence_dir / "plan.json"
        self.output = f.evidence_dir / "repair.json"
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--declare-repair"

    def preview(self, code=0):
        rc, out, err = run_cli(*self.flags, "--repair-preview", "--output-plan", self.output)
        self.assertEqual((rc, err), (code, ""))
        self.assertFalse(self.output.exists())
        report = json.loads(out)
        self.assertEqual(report["authorization"], "not_evaluated")
        self.assertEqual(report["acceptance"], "not_evaluated")
        self.assertIsNone(report["handoff"])
        return report

    def confirm(self, token, code=0):
        rc, out, err = run_cli(*self.flags, "--confirm-repair", token, "--output-plan", self.output)
        self.assertEqual((rc, err), (code, ""))
        return json.loads(out)

    def options(self, source, mode, task="A", *, ci=True):
        flags = list(self.flags)
        index = flags.index("--declare-repair")
        flags[index:index+2] = [mode, task]
        flags[flags.index("--file")+1] = source
        flags[flags.index("--reviewed-plan-sha256")+1] = sha(source.read_bytes())
        row = next(r for r in inspect_plan(json.loads(source.read_bytes()))["tasks"] if r["id"] == task)
        flags[flags.index("--input-revision")+1] = row["input_revision"] or "0"*64
        if not ci:
            for name in ("--reviewed-ci", "--reviewed-ci-sha256", "--ci-repository"):
                if name in flags:
                    pos = flags.index(name)
                    del flags[pos:pos+2]
        return flags

    def declare(self):
        preview = self.preview()
        return self.confirm(preview["manual_repair"]["confirmation_sha256"])

    def result_flags(self, source, output, *, ordinary=False):
        return [*self.options(source, "--record-result" if ordinary else "--record-repaired-result", ci=False),
                "--result-author", "builder", "--output-plan", output]

    def test_known_bad_original_blocks_ordinary_repair_even_with_confirmed_old_negative(self):
        f = self.f
        label = changes.FILES[1]
        f.pin_originals({changes.FILES[0]: gate.ORIGINAL,
                        label: b"x=1\n" * 341 + b"pass\npass\n",
                        changes.FILES[2]: gate.ORIGINAL})
        f.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        f.bind(verdict="failure")
        f.a["review"]["decision"] = "changes_requested"
        f.entry["selected_files"] = changes.FILES[:]
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--declare-repair"
        before = self.source.read_bytes()
        rc, out, error = run_cli(*self.flags, "--repair-preview", "--output-plan", self.output)
        self.assertEqual(error, "")
        report = json.loads(out)
        self.assertEqual(report["previous_result"]["files"][1]["issues"], ["original:source_too_complex"])
        self.assertEqual(report["previous_result"]["files"][1]["verdict"], "rejected")
        self.assertEqual((rc, report["preparation"]["status"], report["manual_repair"]["confirmation_sha256"]),
                         (4, "recheck", None))
        self.assertEqual(report["manual_repair"]["reason"], "repair_prerequisites_unconfirmed")
        self.assertEqual(report["preparation"]["original_issues"],
                         [{"file": label, "side": "original", "code": "source_too_complex"}])
        self.assertIsNone(report["handoff"])
        self.assertFalse(self.output.exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_exact_old_negative_facts_and_restartable_new_revision(self):
        original = self.source.read_bytes()
        prior = deepcopy(self.f.plan)
        report = self.declare()
        draft = report["handoff"]["draft"]
        new = json.loads(self.output.read_bytes())
        expected = deepcopy(prior)
        expected["tasks"][0]["assignment_id"] = repair_id(prior, prior["tasks"][0])
        self.assertEqual(new, expected)
        self.assertEqual(self.source.read_bytes(), original)
        row = next(r for r in inspect_plan(new)["tasks"] if r["id"] == "A")
        self.assertEqual((row["stage"], row["result_status"]), ("assigned", "stale"))
        self.assertEqual(draft["assignment_id"], expected["tasks"][0]["assignment_id"])
        self.assertEqual(draft["input_revision"], row["input_revision"])
        self.assertNotEqual(draft["input_revision"], prior["tasks"][0]["result"]["input_revision"])
        context = draft["repair_context"]
        self.assertEqual(set(context), {"assignment_id", "input_revision", "artifact_sha256", "tree", "base_commit",
                                        "result_commit", "policy_sha256", "reasons", "files", "requires_new_tree", "review_comments"})
        self.assertEqual(set(context["reasons"]), {"mandatory_quality_rejected", "mandatory_ci_failed", "review_changes_requested"})
        self.assertEqual(context["files"], [{"file": changes.FILES[1], "lines": [1], "omitted": 0}])
        flags = self.options(self.output, "--repair-handoff")
        fresh = subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, flags)],
                               capture_output=True, timeout=30, check=False)
        self.assertEqual(fresh.returncode, 0)
        self.assertEqual(json.loads(fresh.stdout)["handoff"], report["handoff"])
        received = self.output.with_name("received.json")
        for ordinary in (True, False):
            flags = self.result_flags(self.output, received, ordinary=ordinary)
            result = subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, flags), "--result-preview"],
                                    capture_output=True, timeout=30, check=False)
            self.assertEqual(result.returncode, 4)
        same_tree = self.f.repo.git("commit-tree", prior["tasks"][0]["result"]["tree"], "-p", self.f.result, "-m", "same")
        self.f.entry["result_commit"] = same_tree
        manifest = self.f.evidence_dir / "manifest.json"
        manifest.write_bytes(raw(self.f.manifest))
        self.flags[self.flags.index("--required-quality-sha256")+1] = sha(manifest.read_bytes())
        flags = self.result_flags(self.output, received)
        result = subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, flags), "--result-preview"],
                                capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 4)
        self.assertEqual(json.loads(result.stdout)["manual_result"]["reason"], "repair_requires_new_tree")
        # A new tree that fully reverts a declared file is a different scope,
        # not a reason to synthesize a replacement change.
        self.f.change((gate.ORIGINAL, gate.CLEAR, gate.CLEAR))
        manifest.write_bytes(raw(self.f.manifest))
        self.flags[self.flags.index("--required-quality-sha256")+1] = sha(manifest.read_bytes())
        rc, out, err = run_cli(*self.result_flags(self.output, received), "--result-preview")
        self.assertEqual((rc, err), (4, ""))
        self.assertEqual(json.loads(out)["manual_result"]["reason"], "result_identity_unconfirmed")
        self.assertFalse(received.exists())
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(json.loads(self.output.read_bytes()), new)

    def test_new_repair_receipt_replaces_only_stale_result_and_review_and_second_id_differs(self):
        self.declare()
        first_snapshot = json.loads(self.output.read_bytes())
        first_id = first_snapshot["tasks"][0]["assignment_id"]
        old_result = first_snapshot["tasks"][0]["result"]
        # Real new result, still rejected by a different ordinary local file.
        f = self.f
        f.change((gate.FORBIDDEN, gate.CLEAR, gate.CLEAR))
        f.plan = deepcopy(first_snapshot)
        f.a = f.plan["tasks"][0]
        f.bind(verdict="failure")
        new_result = deepcopy(f.a["result"])
        self.assertNotEqual(new_result["tree"], old_result["tree"])
        f.entry["selected_files"] = changes.FILES[:]
        manifest = f.evidence_dir / "manifest.json"
        manifest.write_bytes(raw(f.manifest))
        self.flags[self.flags.index("--required-quality-sha256")+1] = sha(manifest.read_bytes())
        received = self.output.with_name("received.json")
        flags = self.result_flags(self.output, received)
        rc, out, err = run_cli(*flags, "--result-preview")
        self.assertEqual((rc, err), (0, ""))
        token = json.loads(out)["manual_result"]["confirmation_sha256"]
        self.assertEqual(run_cli(*flags, "--confirm-result", token)[0], 0)
        new = json.loads(received.read_bytes())
        expected = deepcopy(first_snapshot)
        expected["tasks"][0]["result"] = new_result
        expected["tasks"][0].pop("review")
        self.assertEqual(new, expected)
        self.assertEqual(json.loads(self.output.read_bytes()), first_snapshot)
        # Old CI proof remains on disk; a new local rule stop suffices, but the
        # stale proof cannot validate the new attempt.
        self.flags = self.options(received, "--declare-repair", ci=False)
        self.output = received.with_name("repair-2.json")
        second = self.declare()
        second_plan = json.loads(self.output.read_bytes())
        second_id = second_plan["tasks"][0]["assignment_id"]
        self.assertEqual(second_id, repair_id(new, new["tasks"][0]))
        self.assertNotEqual(second_id, first_id)
        self.assertEqual(second["handoff"]["draft"]["repair_context"]["assignment_id"], first_id)

    def test_only_confirmed_negative_result_qualifies_and_never_accepted(self):
        f = self.f
        f.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        f.entry["selected_files"] = changes.FILES[:]
        for decision, ci, code in (("reviewed", "success", 4), ("accepted", "failure", 4),
                                   ("reviewed", "failure", 0), ("changes_requested", "success", 0)):
            with self.subTest(decision=decision, ci=ci):
                f.bind(verdict=ci)
                f.a["review"]["decision"] = decision
                self.flags = list(f.args())
                self.flags[self.flags.index("--assess-result")] = "--declare-repair"
                self.preview(code)
        f.ci = None
        f.a.pop("review")
        f.entry["selected_files"] = changes.FILES[:1]
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--declare-repair"
        self.preview(4)

    def test_predecessor_failures_are_not_bypassed_by_old_selected_failure(self):
        f = self.f
        peer = gate.GateLocalTests()
        peer.setUp()
        self.addCleanup(peer.doCleanups)
        peer.fixture(gate.FORBIDDEN)
        item = peer.task
        item["id"] = "E"
        item["inputs"].update(ci_repository=changes.REPO, ci_branch="main", ci_policy=changes.CI_POLICY)
        f.repo.put(gate.FILE, gate.FORBIDDEN)
        commit = f.repo.commit()
        tree = f.repo.git("rev-parse", commit + "^{tree}")
        item["result"]["reference"] = f"https://github.com/{changes.REPO}/commit/{commit}"
        f.plan["tasks"].append(item)
        row = next(r for r in inspect_plan(f.plan)["tasks"] if r["id"] == "E")
        item["result"]["definition_revision"] = row["definition_revision"]
        for binding in (item["result"], item["review"]):
            binding.update(input_revision=row["input_revision"], tree=tree)
        f.a["depends_on"] = ["E"]
        f.manifest["tasks"]["E"] = {"label": gate.FILE, **{
            key: str(peer.paths[key]) for key in ("policy", "original", "candidate")}}
        f.bind(verdict="failure")
        f.a["review"]["decision"] = "changes_requested"
        f.ci["tasks"]["E"] = {
            "repository": changes.REPO, "branch": "main", "commit": commit, "tree": tree,
            "policy": changes.CI_POLICY, "input_revision": row["input_revision"],
            "assignment_id": item["assignment_id"], "artifact_sha256": sha(gate.FORBIDDEN),
            "checks": {"tests": "failure"},
        }
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--declare-repair"
        report = self.preview(4)
        self.assertEqual(report["manual_repair"]["reason"], "repair_prerequisites_unconfirmed")
        self.assertEqual({(finding["task"], finding["reason"]) for finding in report["preparation"]["findings"]},
                         {("E", "mandatory_check_blocked"), ("E", "mandatory_ci_failed")})
        self.assertIsNone(report["manual_repair"]["confirmation_sha256"])

        # Supply actual corrected ancestor bytes and a separately bound CI proof.
        # The old A result still refers to its original exact Git comparison.
        peer.paths["candidate"].write_bytes(gate.CLEAR)
        f.repo.put(gate.FILE, gate.CLEAR)
        commit = f.repo.commit()
        tree = f.repo.git("rev-parse", commit + "^{tree}")
        for binding in (item["result"], item["review"]):
            binding.update(artifact_sha256=sha(gate.CLEAR), tree=tree)
        item["result"]["reference"] = f"https://github.com/{changes.REPO}/commit/{commit}"
        proof = {**f.ci["tasks"]["E"], "artifact_sha256": sha(gate.CLEAR), "tree": tree,
                 "commit": commit, "checks": {"tests": "success"}}
        f.bind(verdict="failure")
        f.a["review"]["decision"] = "changes_requested"
        f.ci["tasks"]["E"] = proof
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--declare-repair"
        self.declare()
        declared = json.loads(self.output.read_bytes())
        e = next(task for task in declared["tasks"] if task["id"] == "E")
        e["result"]["artifact_sha256"] = e["review"]["artifact_sha256"] = "a"*64
        self.output.write_bytes(raw(declared))
        self.assertEqual(run_cli(*self.options(self.output, "--repair-handoff"))[0], 4)
        self.assertEqual(run_cli(*self.result_flags(self.output, self.output.with_name("changed-dependency.json")),
                                 "--result-preview")[0], 4)

    def test_collision_invalid_scope_wrong_old_pin_and_repository_refuse_declaration(self):
        f = self.f
        f.plan["tasks"][-1]["assignment_id"] = repair_id(f.plan, f.a)
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--declare-repair"
        self.preview(4)
        f.plan["tasks"][-1].pop("assignment_id")
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--declare-repair"
        good = list(self.flags)
        for flag, replacement in (("--change-repository", f.repo.root / "pkg"),
                                  ("--reviewed-plan-sha256", "0"*64),
                                  ("--required-quality-sha256", "0"*64)):
            self.flags = list(good)
            self.flags[self.flags.index(flag)+1] = replacement
            self.preview(4)
        self.flags = good
        # A changed scope is a new definition, not repair of the old revision.
        f.a["scope"] = changes.FILES[:2]
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--declare-repair"
        self.preview(4)

    def test_stamps_token_collision_and_reopened_context_must_remain_exact(self):
        token = self.preview()["manual_repair"]["confirmation_sha256"]
        for path in (self.source, self.f.policy, self.f.evidence_dir / "manifest.json", self.f.evidence_dir / "ci.json"):
            replacement = path.with_name("replacement.json")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
            self.confirm(token, 4)
            self.assertFalse(self.output.exists())
            token = self.preview()["manual_repair"]["confirmation_sha256"]
        self.output.write_bytes(b"existing")
        self.confirm(token, 4)
        self.assertEqual(self.output.read_bytes(), b"existing")
        self.output.unlink()
        self.declare()
        data = json.loads(self.output.read_bytes())
        for alter in (lambda task: task.update(goal="changed"),
                      lambda task: task.update(assignment_id="repair-forged"),
                      lambda task: task["inputs"].update(quality_base_commit="0"*40)):
            bad = deepcopy(data)
            alter(bad["tasks"][0])
            self.output.write_bytes(raw(bad))
            self.assertEqual(run_cli(*self.options(self.output, "--repair-handoff"))[0], 4)
            self.assertEqual(run_cli(*self.result_flags(self.output, self.output.with_name("bad-result.json")), "--result-preview")[0], 4)

    def test_publication_uncertainty_and_mixed_modes(self):
        token = self.preview()["manual_repair"]["confirmation_sha256"]
        for flags in (("--repair-preview", "--confirm-repair", token), ("--repair-preview", "--record-result", "A"),
                      ("--repair-preview", "--record-review", "A"), ("--repair-preview", "--accept-result", "A"),
                      ("--repair-preview", "--repair-handoff", "A")):
            rc, out, _ = run_cli(*self.flags, "--output-plan", self.output, *flags)
            self.assertEqual((rc, out), (2, ""))
        publish = project_plan_save._publish

        def replaced(temp, target, parent):
            publish(temp, target, parent)
            replacement = self.output.with_name("replacement.json")
            replacement.write_bytes(self.output.read_bytes())
            replacement.replace(self.output)

        with patch.object(project_plan_save, "_publish", side_effect=replaced):
            result = self.confirm(token, 4)
        self.assertEqual(result["manual_repair"]["status"], "publication_unconfirmed")
        self.assertIsNone(result["handoff"])
        self.assertTrue(self.output.exists())
