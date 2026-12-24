"""Declare an assigned plan snapshot without dispatching or claiming anything."""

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


@unittest.skipUnless(changes.git_fixture.GIT, "Git is required for exact local change evidence")
class ManualAssignmentTests(unittest.TestCase):
    def setUp(self):
        fixture = changes.ChangeSetResultTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        fixture.a.pop("assignment_id")
        self.source = fixture.evidence_dir / "plan.json"
        self.manifest = fixture.evidence_dir / "manifest.json"
        self.output = fixture.evidence_dir / "assigned.json"
        self.flags = self.options()

    def options(self):
        args = list(self.fixture.args())
        args[args.index("--assess-result")] = "--declare-assignment"
        return [*args, "--output-plan", self.output, "--assignment-id", "declared-A"]

    def invoke(self, *mode, code=0, flags=None):
        rc, out, err = run_cli(*(self.flags if flags is None else flags), *mode)
        self.assertEqual((rc, err), (code, ""))
        result = json.loads(out)
        self.assertEqual(result["authorization"], "not_evaluated")
        self.assertEqual(result["dispatch"], "not_observed")
        self.assertEqual(result["acceptance"], "not_evaluated")
        self.assertNotIn(str(self.fixture.evidence_dir), out)
        self.assertNotIn(str(self.fixture.repo.root), out)
        return result

    def preview(self, *, code=0, flags=None):
        report = self.invoke("--assignment-preview", code=code, flags=flags)
        self.assertFalse(self.output.exists())
        self.assertIsNone(report["handoff"])
        return report

    def token(self):
        entry = self.preview()["manual_assignment"]
        self.assertEqual(entry["status"], "declarable")
        self.assertRegex(entry["confirmation_sha256"], r"^[0-9a-f]{64}$")
        return entry["confirmation_sha256"]

    def confirm(self, token, *, code=0, flags=None):
        return self.invoke("--confirm-assignment", token, code=code, flags=flags)

    def strict(self, name, revision, *, source=None, manifest=None, code=0):
        args = list(self.flags[:-4])
        args[args.index("--declare-assignment")] = "--draft-task"
        args[args.index("--draft-task")+1] = name
        args[args.index("--input-revision")+1] = revision
        if source is not None:
            args[args.index("--file")+1] = source
            args[args.index("--reviewed-plan-sha256")+1] = sha(source.read_bytes())
        if manifest is not None:
            args[args.index("--required-quality")+1] = manifest
            args[args.index("--required-quality-sha256")+1] = sha(manifest.read_bytes())
        rc, out, err = run_cli(*args, "--before-dispatch")
        self.assertEqual((rc, err), (code, ""))
        return json.loads(out)

    def test_declaration_rebinds_new_revision_and_existing_receipt_lifecycle(self):
        f = self.fixture
        old = next(r for r in inspect_plan(f.plan)["tasks"] if r["id"] == "A")
        baseline = self.strict("A", old["input_revision"])
        self.assertEqual(baseline["status"], "prepared")
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in f.evidence_dir.iterdir()}
        git = f.repo.git("status", "--porcelain")
        preview = self.preview()["manual_assignment"]
        self.assertEqual(preview["old_input_revision"], old["input_revision"])
        expected = deepcopy(f.plan)
        expected["tasks"][0]["assignment_id"] = "declared-A"
        rows = {r["id"]: r for r in inspect_plan(expected)["tasks"]}
        new = rows["A"]
        self.assertEqual((new["stage"], new["result_status"]), ("assigned", "none"))
        self.assertNotEqual(new["input_revision"], old["input_revision"])
        self.assertNotEqual(new["definition_revision"], old["definition_revision"])
        self.assertEqual(preview["new_input_revision"], new["input_revision"])
        self.assertEqual(preview["new_definition_revision"], new["definition_revision"])
        self.assertEqual(preview["confirmation_sha256"], self.token())
        published = self.confirm(preview["confirmation_sha256"])
        self.assertEqual(published["manual_assignment"]["status"], "published")
        self.assertEqual(json.loads(self.output.read_bytes()), expected)
        self.assertEqual(published["manual_assignment"]["output_sha256"], sha(self.output.read_bytes()))
        self.assertEqual(preview["prospective_sha256"], sha(self.output.read_bytes()))
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}, before)
        self.assertEqual(git, f.repo.git("status", "--porcelain"))
        packet = published["handoff"]
        self.assertEqual(packet["kind"], "manual_declared_assignment_v1")
        self.assertEqual(packet["authorization"], "not_evaluated")
        self.assertEqual(packet["dispatch"], "not_observed")
        self.assertEqual(packet["draft"], {**baseline["draft"], "input_revision": new["input_revision"],
                                            "assignment_id": "declared-A"})
        self.assertEqual(self.strict("A", new["input_revision"], source=self.output, code=4)["reason"], "dispatch_unconfirmed")
        for name, code in (("B", 4), ("C", 4), ("D", 0)):
            self.strict(name, rows[name]["input_revision"] or "0"*64, source=self.output, code=code)
        self.confirm(preview["confirmation_sha256"], code=4)

        # The produced result comes later in a separate actual local Git commit.
        f.plan = deepcopy(expected)
        f.a = f.plan["tasks"][0]
        f.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        f.bind()
        result = f.a.pop("result")
        f.a.pop("review")
        self.assertEqual(result["input_revision"], new["input_revision"])
        f.entry["selected_files"] = changes.FILES[:2]
        reviewed_manifest = f.evidence_dir / "result-manifest.json"
        reviewed_manifest.write_bytes(raw(f.manifest))
        received = f.evidence_dir / "received.json"
        flags = ["plan", "--file", self.output, "--record-result", "A", "--result-author", "builder",
                 "--input-revision", new["input_revision"], "--required-quality", reviewed_manifest,
                 "--required-quality-sha256", sha(reviewed_manifest.read_bytes()),
                 "--reviewed-plan-sha256", sha(self.output.read_bytes()), "--change-repository", f.repo.root,
                 "--output-plan", received]
        rc, out, err = run_cli(*flags, "--result-preview")
        self.assertEqual((rc, err), (0, ""))
        observed = json.loads(out)
        self.assertEqual(observed["verdict"], "blocked")
        rc, out, err = run_cli(*flags, "--confirm-result", observed["manual_result"]["confirmation_sha256"])
        self.assertEqual((rc, err), (0, ""))
        expected["tasks"][0]["result"] = result
        self.assertEqual(json.loads(received.read_bytes()), expected)
        for name, code in (("B", 4), ("C", 4), ("D", 0)):
            self.strict(name, rows[name]["input_revision"] or "0"*64, source=received, manifest=reviewed_manifest, code=code)

    def test_unready_duplicate_or_future_result_cannot_declare(self):
        f = self.fixture
        original = deepcopy(f.plan)
        controls = [
            lambda: f.a.update(assignment_id="another"),
            lambda: f.a["depends_on"].append("D"),
            lambda: f.a["inputs"].update(unknown=None),
            lambda: f.plan["tasks"][-1].update(assignment_id="declared-A"),
            lambda: f.a.update(result={"assignment_id": "old-job", "tree": "a"*40, "artifact_sha256": "b"*64,
                                       "definition_revision": "c"*64, "input_revision": "d"*64, "author": "builder"}),
        ]
        for change in controls:
            f.plan = deepcopy(original)
            f.a = f.plan["tasks"][0]
            change()
            self.flags = self.options()
            self.assertIsNone(self.preview(code=4)["manual_assignment"]["confirmation_sha256"])
        f.plan = original
        f.a = f.plan["tasks"][0]
        f.entry["result_commit"] = f.base
        self.flags = self.options()
        self.assertIsNone(self.preview(code=4)["manual_assignment"]["confirmation_sha256"])
        f.entry["result_commit"] = None
        self.flags = self.options()
        self.token()

    def test_exact_pins_policy_and_old_revision_are_required(self):
        f = self.fixture
        for flag in ("--reviewed-plan-sha256", "--required-quality-sha256", "--input-revision"):
            args = list(self.flags)
            args[args.index(flag)+1] = "0"*64
            self.assertIsNone(self.preview(code=4, flags=args)["manual_assignment"]["confirmation_sha256"])
        initial = f.policy.read_bytes()
        f.policy.write_bytes(initial + b" ")
        self.assertIsNone(self.preview(code=4)["manual_assignment"]["confirmation_sha256"])
        f.policy.write_bytes(initial)
        f.a["scope"] = changes.FILES[:1]
        self.flags = self.options()
        self.assertIsNone(self.preview(code=4)["manual_assignment"]["confirmation_sha256"])

    def ancestor(self, *, forbidden=False, ci="success"):
        """Real Git evidence for E, used by A's actual canonical preparation."""
        f = self.fixture
        original = deepcopy(f.a)
        f.a["assignment_id"] = "job-E"
        f.change((gate.CLEAR, gate.FORBIDDEN if forbidden else gate.CLEAR, gate.CLEAR))
        f.bind(verdict=ci)
        e = f.a
        e["id"] = "E"
        a = deepcopy(original)
        a["depends_on"] = ["E"]
        a["inputs"]["quality_base_commit"] = f.result
        f.plan["tasks"][0] = a
        f.plan["tasks"].append(e)
        f.a = a
        row = next(r for r in inspect_plan(f.plan)["tasks"] if r["id"] == "E")
        e["result"]["definition_revision"] = row["definition_revision"]
        e["result"]["input_revision"] = row["input_revision"]
        e["review"]["input_revision"] = row["input_revision"]
        proof = f.ci["tasks"].pop("A")
        proof["input_revision"] = row["input_revision"]
        f.ci["tasks"]["E"] = proof
        f.manifest["tasks"]["E"] = deepcopy(f.entry)
        f.entry = {**f.entry, "result_commit": None}
        f.manifest["tasks"]["A"] = f.entry
        self.flags = self.options()

    def test_ancestor_quality_and_ci_failures_are_not_erased(self):
        self.ancestor(forbidden=True, ci="failure")
        preview = self.preview(code=3)
        findings = preview["preparation"]["admission"]["findings"]
        self.assertEqual({item["reason"] for item in findings}, {"mandatory_check_blocked", "mandatory_ci_failed"})
        self.assertIsNone(preview["manual_assignment"]["confirmation_sha256"])
        self.assertIsNone(self.confirm("a"*64, code=3)["handoff"])

    def test_ancestor_ci_pin_and_physical_evidence_rechecked(self):
        self.ancestor()
        f = self.fixture
        path = f.evidence_dir / "ci.json"
        token = self.token()
        replacement = path.with_name("replacement.json")
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
        self.confirm(token, code=4)
        token = self.token()
        write = project_plan_save._write_bytes

        def mutate(fd, data):
            write(fd, data)
            path.write_bytes(path.read_bytes() + b" ")

        with patch.object(project_plan_save, "_write_bytes", side_effect=mutate):
            self.confirm(token, code=4)
        self.assertFalse(self.output.exists())
        f.ci["tasks"]["E"]["checks"]["tests"] = "failure"
        self.flags = self.options()
        self.assertIsNone(self.preview(code=3)["handoff"])

    def test_new_packet_size_limit_cannot_be_bypassed_by_old_preparation(self):
        from project_controller.manual_draft import DRAFT_MAX_BYTES, compact_json
        f = self.fixture
        revision = next(row["input_revision"] for row in inspect_plan(f.plan)["tasks"] if row["id"] == "A")
        baseline = self.strict("A", revision)["draft"]
        baseline["criteria"] = []
        target = DRAFT_MAX_BYTES - 1
        while len(compact_json(baseline).encode("utf-8")) < target:
            gap = target - len(compact_json(baseline).encode("utf-8")) - (3 if baseline["criteria"] else 2)
            self.assertGreater(gap, 0)
            baseline["criteria"].append("x" * min(512, gap))
        f.a["criteria"] = baseline["criteria"]
        self.flags = self.options()
        revision = next(row["input_revision"] for row in inspect_plan(f.plan)["tasks"] if row["id"] == "A")
        strict = self.strict("A", revision)
        self.assertEqual(len(compact_json(strict["draft"]).encode("utf-8")), target)
        report = self.preview(code=4)
        self.assertIsNone(report["manual_assignment"]["confirmation_sha256"])

    def test_global_ci_document_issue_or_missing_required_ci_not_declarable(self):
        self.ancestor()
        f = self.fixture
        f.ci["tasks"]["unknown"] = None
        self.flags = self.options()
        report = self.preview(code=4)
        self.assertEqual(report["preparation"]["admission"]["ci_document_issue"], "surplus_task_ids")
        self.assertIsNone(report["manual_assignment"]["confirmation_sha256"])
        f.ci = None
        self.flags = self.options()
        report = self.preview(code=4)
        self.assertIn({"task": "E", "status": "recheck", "reason": "mandatory_ci_unconfirmed"},
                      report["preparation"]["admission"]["findings"])

    def test_confirmation_binds_id_output_source_manifest_policy_and_new_revision(self):
        token = self.token()
        new = self.preview()["manual_assignment"]["new_input_revision"]
        for flag, item in (("--assignment-id", "other"), ("--output-plan", self.output.with_name("other.json")),
                           ("--input-revision", new)):
            flags = list(self.flags)
            flags[flags.index(flag)+1] = item
            self.confirm(token, code=4, flags=flags)
        self.assertFalse(self.output.with_name("other.json").exists())
        for path in (self.source, self.manifest, self.fixture.policy):
            replacement = path.with_name("replacement.json")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
            self.confirm(token, code=4)
            self.assertFalse(self.output.exists())
            token = self.token()
        write = project_plan_save._write_bytes

        def mutate(fd, data):
            write(fd, data)
            self.fixture.policy.write_bytes(self.fixture.policy.read_bytes() + b" ")

        with patch.object(project_plan_save, "_write_bytes", side_effect=mutate):
            self.confirm(token, code=4)
        self.assertFalse(self.output.exists())

    def test_concurrent_publication_and_uncertain_reopen_never_clobber(self):
        token = self.token()
        self.output.write_bytes(b"untouched")
        self.confirm(token, code=4)
        self.assertEqual(self.output.read_bytes(), b"untouched")
        self.output.unlink()

        def run():
            return subprocess.run([sys.executable, "-B", "-m", "project_controller",
                                   *map(str, self.flags), "--confirm-assignment", token],
                                  capture_output=True, timeout=30, check=False)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(run) for _ in range(2)]
            completed = [item.result() for item in outcomes]
        self.assertEqual(sorted(item.returncode for item in completed), [0, 4])
        data = self.output.read_bytes()
        self.confirm(token, code=4)
        self.assertEqual(self.output.read_bytes(), data)
        self.output.unlink()
        token = self.token()
        publish = project_plan_save._publish

        def replace(temp, target, parent):
            publish(temp, target, parent)
            other = self.output.with_name("replacement.json")
            other.write_bytes(self.output.read_bytes())
            other.replace(self.output)

        with patch.object(project_plan_save, "_publish", side_effect=replace):
            report = self.confirm(token, code=4)
        self.assertEqual(report["manual_assignment"]["status"], "publication_unconfirmed")
        self.assertIsNone(report["handoff"])
        self.assertEqual(self.output.read_bytes(), data)

    def test_modes_and_destination_are_exclusive(self):
        token = self.token()
        for destination in (self.source, self.manifest, self.fixture.repo.root / "other.json",
                            self.output.with_name(".git.json"), self.output.with_suffix(".py")):
            flags = list(self.flags)
            flags[flags.index("--output-plan")+1] = destination
            self.confirm(token, code=4, flags=flags)
        for mode in ((), ("--assignment-preview", "--assignment-preview"),
                     ("--assignment-preview", "--confirm-assignment", token),
                     ("--assignment-preview", "--assignment-id", "declared-A"),
                     ("--assignment-preview", "--declare-assignment", "A"),
                     ("--assignment-preview", "--record-result", "A"),
                     ("--assignment-preview", "--accept-result", "A"),
                     ("--assignment-preview", "--acceptance-preview"),
                     ("--assignment-preview", "--assess-result", "A"),
                     ("--assignment-preview", "--draft-task", "A"),
                     ("--assignment-preview", "--before-dispatch"),
                     ("--assignment-preview", "--readiness-report"),
                     ("--assignment-preview", "--coordination")):
            with self.subTest(mode=mode):
                rc, out, _ = run_cli(*self.flags, *mode)
                self.assertEqual((rc, out), (2, ""))
                self.assertFalse(self.output.exists())
