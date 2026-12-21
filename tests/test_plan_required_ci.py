"""Public strict-draft checks for a mandatory, independently pinned CI snapshot."""

import json
import unittest

import test_diff_coverage as git_fixture
import test_plan_before_dispatch as existing
from test_gate_local import CLEAR, FILE, TASK
from test_plan_local import run_cli
from test_quality_python import raw, sha

from project_controller.task_plan import inspect_plan

REPO = "example/demo"
POLICY = sha(raw(["tests"]))


@unittest.skipUnless(git_fixture.GIT, "Git is required for exact CI result binding")
class RequiredCITests(unittest.TestCase):
    def setUp(self):
        suite = existing.PlanBeforeDispatchTests()
        suite.setUp()
        self.addCleanup(suite.doCleanups)
        suite.accept_a()
        self.suite = suite
        repo = git_fixture.DiffCoverageTests()
        repo.setUp()
        self.addCleanup(repo.doCleanups)
        self.repo = repo
        repo.put(FILE, CLEAR)
        self.commit = repo.commit()
        self.tree = repo.git("rev-parse", self.commit + "^{tree}")
        a = suite.fixture.task
        a["inputs"].update(ci_repository=REPO, ci_branch="main", ci_policy=POLICY)
        a["result"]["reference"] = f"https://github.com/{REPO}/commit/{self.commit}"
        a["result"]["tree"] = a["review"]["tree"] = self.tree
        row = next(row for row in inspect_plan(suite.fixture.plan)["tasks"] if row["id"] == TASK)
        a["result"]["definition_revision"] = row["definition_revision"]
        a["result"]["input_revision"] = a["review"]["input_revision"] = row["input_revision"]
        suite.suite.plan_pin = suite.fixture.write_plan()
        self.evidence = {
            "repository": REPO, "branch": "main", "commit": self.commit, "tree": self.tree,
            "policy": POLICY, "input_revision": row["input_revision"],
            "assignment_id": a["result"]["assignment_id"], "artifact_sha256": a["result"]["artifact_sha256"],
            "checks": {"tests": "success"},
        }

    def invoke(self, name="B", *, evidence=None, pin=None, legacy=False):
        args = self.suite.suite.draft_arguments(name, strict=not legacy)
        if not legacy:
            args += ("--before-dispatch",)
        if evidence is not None:
            snapshot = raw({"schema_version": 1, "project": "demo", "tasks": {TASK: evidence}})
            path = self.suite.fixture.directory / "reviewed-ci.json"
            path.write_bytes(snapshot)
            args += ("--reviewed-ci", path, "--reviewed-ci-sha256", pin or sha(snapshot),
                     "--ci-repository", self.repo.root)
        code, stdout, stderr = run_cli(*args)
        self.assertEqual(stderr, "")
        result = json.loads(stdout)
        self.assertEqual(result["authorization"], "not_evaluated")
        return code, result

    def test_missing_ci_never_prepares_dependents_and_d_stays_ready(self):
        for name in ("B", "C"):
            with self.subTest(name=name):
                code, result = self.invoke(name)
                self.assertEqual((code, result["status"], result["draft"]), (4, "not_prepared", None))
        self.assertEqual(self.invoke("D")[0], 0)
        self.assertEqual(self.invoke(legacy=True)[0], 0)

    def test_only_exact_current_independently_reviewed_snapshot_prepares(self):
        self.assertEqual(self.invoke(evidence=self.evidence)[0], 0)
        for key in ("repository", "branch", "commit", "tree", "policy", "input_revision", "assignment_id", "artifact_sha256"):
            with self.subTest(key=key):
                self.assertEqual(self.invoke(evidence={**self.evidence, key: "wrong"})[0], 4)
        self.assertEqual(self.invoke(evidence=self.evidence, pin="2" * 64)[0], 4)

    def test_failure_is_stop_and_empty_or_pending_is_recheck(self):
        for checks, expected in (({"tests": "failure"}, "stop"), ({}, "recheck"),
                                 ({"other": "success"}, "recheck"),
                                 ({"tests": "pending"}, "recheck")):
            with self.subTest(checks=checks):
                code, result = self.invoke(evidence={**self.evidence, "checks": checks})
                self.assertEqual((code, result["admission"]["status"]), (4, expected))
        self.assertEqual(self.invoke("D", evidence={**self.evidence, "checks": {"tests": "failure"}})[0], 0)

    def test_attestation_checks_do_not_substitute_for_exact_git_bytes(self):
        self.repo.put(FILE, b"marker = 1\n")
        other = self.repo.commit()
        other_tree = self.repo.git("rev-parse", other + "^{tree}")
        a = self.suite.fixture.task
        a["result"]["reference"] = f"https://github.com/{REPO}/commit/{other}"
        a["result"]["tree"] = a["review"]["tree"] = other_tree
        self.suite.suite.plan_pin = self.suite.fixture.write_plan()
        self.assertEqual(self.invoke(evidence={**self.evidence, "commit": other, "tree": other_tree})[0], 4)
