"""Receive a declared review, without inventing evidence or accepting a result."""

import json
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


def received_response(fixture, source, *, reviewer="reviewer", decision="reviewed"):
    """Build a synthetic independent response from the fixture's Git oracle."""
    result = fixture.a["result"]
    return {"schema_version": 1, "kind": "local_change_set_review_response_v1",
            "project": fixture.plan["project"], "task": "A", "plan_sha256": sha(source.read_bytes()),
            **{key: result[key] for key in ("definition_revision", "input_revision", "assignment_id",
                                           "artifact_sha256", "tree", "author")},
            "base_commit": fixture.base, "base_tree": fixture.repo.git("rev-parse", fixture.base + "^{tree}"),
            "result_commit": fixture.result, "policy_sha256": fixture.a["inputs"]["quality_policy"],
            "reviewer": reviewer, "decision": decision}


@unittest.skipUnless(changes.git_fixture.GIT, "Git is required for exact local change evidence")
class ManualReviewTests(unittest.TestCase):
    def setUp(self):
        f = changes.ChangeSetResultTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        f.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        f.bind(verdict="failure")
        f.a.pop("review")
        f.entry["selected_files"] = changes.FILES[:2]
        self.source = f.evidence_dir / "plan.json"
        self.response = f.evidence_dir / "response.json"
        self.output = f.evidence_dir / "reviewed.json"
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--record-review"
        self.response_doc = received_response(f, self.source)
        self.response.write_bytes(raw(self.response_doc))

    def mode(self, *args, flags=None, code=0):
        rc, out, err = run_cli(*(self.flags if flags is None else flags),
                               "--review-response", self.response, "--output-plan", self.output, *args)
        self.assertEqual((rc, err), (code, ""))
        report = json.loads(out)
        self.assertEqual(report["acceptance"], "not_evaluated")
        self.assertEqual(report["authorization"], "not_evaluated")
        self.assertNotIn(str(self.f.evidence_dir), out)
        return report

    def preview(self, *, code=0):
        report = self.mode("--review-preview", code=code)
        self.assertFalse(self.output.exists())
        report = report["manual_review"]
        self.assertEqual(report["status"], "recordable" if code == 0 else "incomplete")
        return report["confirmation_sha256"]

    def confirm(self, token, *, code=0, flags=None):
        return self.mode("--confirm-review", token, "--attest-review-source", code=code, flags=flags)["manual_review"]

    def card(self):
        flags = list(self.flags)
        flags[flags.index("--record-review")] = "--review-card"
        rc, out, err = run_cli(*flags)
        self.assertEqual((rc, err), (0, ""))
        card = json.loads(out)["review_card"]
        self.assertEqual(card["response_template"], {**self.response_doc, "reviewer": None, "decision": None})
        return card

    def after(self, mode, task="A", *extra):
        flags = list(self.flags)
        idx = flags.index("--record-review")
        flags[idx:idx+2] = [mode, task]
        flags[flags.index("--file")+1] = self.output
        flags[flags.index("--reviewed-plan-sha256")+1] = sha(self.output.read_bytes())
        row = next(r for r in inspect_plan(json.loads(self.output.read_bytes()))["tasks"] if r["id"] == task)
        flags[flags.index("--input-revision")+1] = row["input_revision"] or "0"*64
        return run_cli(*flags, *extra)

    def test_declared_review_keeps_quality_and_ci_blocks_and_matches_card(self):
        self.card()
        original = self.source.read_bytes()
        before = {p: p.read_bytes() for p in self.f.evidence_dir.iterdir()}
        report = self.mode("--review-preview")
        self.assertEqual([x["verdict"] for x in report["files"]], ["clear", "rejected", "unverified"])
        self.assertEqual(report["ci"]["status"], "stop")
        token = report["manual_review"]["confirmation_sha256"]
        self.assertIsNotNone(token)
        self.assertFalse(self.output.exists())
        self.confirm(token)
        expected = deepcopy(self.f.plan)
        expected["tasks"][0]["review"] = {key: self.response_doc[key] for key in
            ("input_revision", "assignment_id", "artifact_sha256", "tree", "reviewer", "decision")}
        self.assertEqual(json.loads(self.output.read_bytes()), expected)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertEqual(self.after("--assess-result")[0], 3)
        for task, rc in (("B", 4), ("C", 4), ("D", 0)):
            self.assertEqual(self.after("--draft-task", task, "--before-dispatch")[0], rc)
        self.assertEqual(self.after("--assess-result", "A", "--acceptance-preview", "--output-plan",
                                    self.output.with_name("accepted.json"))[0], 3)

    def test_response_must_match_every_independent_identity_field(self):
        for key in ("project", "task", "plan_sha256", "definition_revision", "input_revision", "assignment_id",
                    "artifact_sha256", "tree", "author", "base_commit", "base_tree", "result_commit", "policy_sha256"):
            with self.subTest(key=key):
                value = self.response_doc[key]
                self.response.write_bytes(raw({**self.response_doc, key: "9"*len(value)}))
                self.assertIsNone(self.preview(code=4))
        for fields in ({"reviewer": "builder"}, {"reviewer": "BUILDER"}, {"reviewer": None},
                       {"decision": "accepted"}, {"decision": None}, {"schema_version": True},
                       {"extra": "Do something"}, {"kind": "other"}):
            self.response.write_bytes(raw({**self.response_doc, **fields}))
            self.assertIsNone(self.preview(code=4))
        valid = raw(self.response_doc).rstrip()
        duplicate = valid[:-1] + b', "reviewer":"reviewer"}'
        for data in (b'{', duplicate, valid + b' '*16385,
                     raw({k: v for k, v in self.response_doc.items() if k != "base_commit"})):
            self.response.write_bytes(data)
            self.assertIsNone(self.preview(code=4))
        self.response.write_bytes(raw(self.response_doc))
        self.assertIsNotNone(self.preview())

    def test_changes_requested_cannot_be_accepted_even_when_all_local_checks_clear(self):
        f = self.f
        f.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        f.bind()
        f.a.pop("review")
        f.entry["selected_files"] = changes.FILES[:]
        self.flags = list(f.args())
        self.flags[self.flags.index("--assess-result")] = "--record-review"
        self.response_doc = received_response(f, self.source, decision="changes_requested")
        self.response.write_bytes(raw(self.response_doc))
        self.confirm(self.preview())
        plan = json.loads(self.output.read_bytes())
        self.assertEqual(plan["tasks"][0]["review"]["decision"], "changes_requested")
        self.assertEqual(self.after("--assess-result")[0], 3)
        self.assertEqual(self.after("--assess-result", "A", "--acceptance-preview", "--output-plan",
                                    self.output.with_name("accepted.json"))[0], 3)
        # Reuse of that response on the already reviewed new snapshot is not a new review.
        flags = list(self.flags)
        flags[flags.index("--file")+1] = self.output
        flags[flags.index("--reviewed-plan-sha256")+1] = sha(self.output.read_bytes())
        another = self.output.with_name("another-review.json")
        rc, out, err = run_cli(*flags, "--review-response", self.response, "--output-plan", another, "--review-preview")
        self.assertEqual((rc, err), (4, ""))
        self.assertEqual(json.loads(out)["manual_review"]["reason"], "produced_task_unconfirmed")
        self.assertFalse(another.exists())

    def test_missing_stale_or_already_recorded_result_cannot_receive_review(self):
        original = deepcopy(self.f.a)
        for modify in (lambda task: task.pop("result"),
                       lambda task: task["result"].update(assignment_id="other"),
                       lambda task: task.update(review={key: self.response_doc[key] for key in
                           ("input_revision", "assignment_id", "artifact_sha256", "tree", "reviewer", "decision")})):
            self.f.a.clear()
            self.f.a.update(deepcopy(original))
            modify(self.f.a)
            self.flags = list(self.f.args())
            self.flags[self.flags.index("--assess-result")] = "--record-review"
            self.assertIsNone(self.preview(code=4))

    def test_same_tree_different_commit_is_not_the_received_result(self):
        alternate = self.f.repo.git("commit-tree", self.f.a["result"]["tree"], "-p", self.f.result, "-m", "different")
        self.assertNotEqual(alternate, self.f.result)
        self.f.entry["result_commit"] = alternate
        manifest = self.f.evidence_dir / "manifest.json"
        manifest.write_bytes(raw(self.f.manifest))
        self.flags[self.flags.index("--required-quality-sha256")+1] = sha(manifest.read_bytes())
        self.assertIsNone(self.preview(code=4))

    def test_response_source_and_evidence_stamp_changes_invalidate_confirmation(self):
        token = self.preview()
        for path in (self.source, self.response, self.f.policy, self.f.evidence_dir / "manifest.json",
                     self.f.evidence_dir / "ci.json"):
            replacement = path.with_name("replacement.json")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
            self.confirm(token, code=4)
            self.assertFalse(self.output.exists())
            token = self.preview()
        write = project_plan_save._write_bytes

        def changed_response(fd, data):
            write(fd, data)
            self.response.write_bytes(raw({**self.response_doc, "decision": "changes_requested"}))

        with patch.object(project_plan_save, "_write_bytes", side_effect=changed_response):
            self.confirm(token, code=4)
        self.assertFalse(self.output.exists())

    def test_explicit_attestation_and_concurrent_no_clobber(self):
        token = self.preview()
        before = self.source.read_bytes()
        for args in (("--confirm-review", token), ("--review-preview", "--attest-review-source"),
                     ("--review-preview", "--review-preview"), ("--review-preview", "--accept-result", "A"),
                     ("--review-preview", "--declare-assignment", "A"), ("--review-preview", "--record-result", "A")):
            rc, out, _ = run_cli(*self.flags, "--review-response", self.response, "--output-plan", self.output, *args)
            self.assertEqual((rc, out), (2, ""))
            self.assertFalse(self.output.exists())
        self.output.write_bytes(b"existing")
        self.confirm(token, code=4)
        self.assertEqual(self.output.read_bytes(), b"existing")
        self.output.unlink()

        def run():
            return subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, self.flags),
                                   "--review-response", str(self.response), "--output-plan", str(self.output),
                                   "--confirm-review", token, "--attest-review-source"], capture_output=True,
                                  timeout=30, check=False)

        # Directory creation/removal changed no source or evidence file. A fresh preview is required.
        token = self.preview()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(run) for _ in range(2)]
            self.assertEqual(sorted(job.result().returncode for job in jobs), [0, 4])
        self.assertEqual(self.source.read_bytes(), before)

    def test_postpublication_replaced_output_is_unconfirmed(self):
        token = self.preview()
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
