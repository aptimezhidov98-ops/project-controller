"""Public strict-draft checks for a mandatory, independently pinned CI snapshot."""

import json
import subprocess
import sys
import unittest
from copy import deepcopy
from unittest.mock import patch

import test_diff_coverage as git_fixture
import test_plan_before_dispatch as existing
import test_plan_local as plans
from test_gate_local import CLEAR, FILE, FORBIDDEN, TASK
from test_plan_local import run_cli, task
from test_quality_python import raw, sha

from project_controller.ci_admission import ReviewedCI
from project_controller.gate import evaluate_file_gate
from project_controller.task_plan import inspect_plan

REPO = "example/demo"
POLICY = sha(raw(["tests"]))


class CIPolicyDigestTests(unittest.TestCase):
    def test_digest_matches_existing_compact_ascii_contract_without_normalizing_ids(self):
        from project_controller.ci_admission import ci_policy_digest

        ids = ("тест", "é", "workflow / build", "a", "A")
        canonical = b'["A","a","workflow / build","\\u00e9","\\u0442\\u0435\\u0441\\u0442"]'
        expected = sha(canonical)
        self.assertEqual(ci_policy_digest(ids), expected)
        self.assertEqual(ci_policy_digest(list(reversed(ids))), expected)
        self.assertEqual(ci_policy_digest(("tests",)), POLICY)
        self.assertNotEqual(ci_policy_digest(("A",)), ci_policy_digest(("a",)))
        self.assertNotEqual(ci_policy_digest(("é",)), ci_policy_digest(("e\u0301",)))
        self.assertEqual(ci_policy_digest(("x"*128,)), sha(raw(["x"*128])))
        boundary = tuple(f"id-{i:02}" for i in range(64))
        compact = ("[" + ",".join('"' + key + '"' for key in boundary) + "]").encode("ascii")
        self.assertEqual(ci_policy_digest(boundary), sha(compact))

    def test_digest_rejects_empty_duplicate_blank_nonprintable_and_oversize_ids(self):
        from project_controller.ci_admission import ci_policy_digest

        for ids in ((), ("",), (" ",), ("x", "x"), (" x",), ("x ",), ("x\n",), ("x\t",),
                    ("x"*129,), tuple(str(i) for i in range(65)), ("x", 1), "tests", {"tests": "success"}, None):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                ci_policy_digest(ids)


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

    def arguments(self, name="B", *, evidence=None, records=None, pin=None, legacy=False):
        args = self.suite.suite.draft_arguments(name, strict=not legacy)
        if not legacy:
            args += ("--before-dispatch",)
        if evidence is not None or records is not None:
            snapshot = raw({"schema_version": 1, "project": "demo", "tasks": {TASK: evidence} if records is None else records})
            path = self.suite.fixture.directory / "reviewed-ci.json"
            path.write_bytes(snapshot)
            args += ("--reviewed-ci", path, "--reviewed-ci-sha256", pin or sha(snapshot),
                     "--ci-repository", self.repo.root)
        return args

    def invoke(self, name="B", *, extra=(), **options):
        code, stdout, stderr = run_cli(*self.arguments(name, **options), *extra)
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

    def test_exact_unicode_and_case_sensitive_policy_requires_every_declared_check(self):
        ids = ("tests", "Build", "build", "тест")
        expected_policy = sha(b'["Build","build","tests","\\u0442\\u0435\\u0441\\u0442"]')
        fixture = self.suite.fixture
        member = fixture.task
        member["inputs"]["ci_policy"] = expected_policy
        row = next(row for row in inspect_plan(fixture.plan)["tasks"] if row["id"] == TASK)
        member["result"]["definition_revision"] = row["definition_revision"]
        member["result"]["input_revision"] = member["review"]["input_revision"] = row["input_revision"]
        self.suite.suite.plan_pin = fixture.write_plan()
        evidence = {**self.evidence, "policy": expected_policy, "input_revision": row["input_revision"],
                    "checks": dict.fromkeys(ids, "success")}
        self.assertEqual(self.invoke(evidence=evidence)[0], 0)
        for checks in ({"tests": "success"}, {**evidence["checks"], "other": "success"},
                       {"BUILD": "success", **{key: "success" for key in ids if key != "Build"}}):
            with self.subTest(checks=checks):
                self.assertEqual(self.invoke(evidence={**evidence, "checks": checks})[0], 4)
        self.assertEqual(self.invoke("D", evidence={**evidence, "checks": {"tests": "success"}})[0], 0)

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

    def replace_result(self, candidate, name=TASK):
        """Create a real new committed result and pin its independently reviewed bytes."""
        fixture = self.suite.fixture
        member = next(item for item in fixture.plan["tasks"] if item["id"] == name)
        files = self.suite.suite.manifest["tasks"][name]
        label = files["label"]
        if name == TASK:
            fixture.paths["candidate"].write_bytes(candidate)
        else:
            (fixture.directory / f"candidate-{name}").write_bytes(candidate)
        self.repo.put(label, candidate)
        self.repo.put("fixture-marker.txt", str(len(self.repo.git("rev-list", "HEAD").splitlines())).encode())
        commit = self.repo.commit()
        tree = self.repo.git("rev-parse", commit + "^{tree}")
        row = next(r for r in inspect_plan(fixture.plan)["tasks"] if r["id"] == name)
        binding = {"input_revision": row["input_revision"], "tree": tree,
                   "assignment_id": member["assignment_id"], "artifact_sha256": sha(candidate)}
        member["result"] = {**binding, "definition_revision": row["definition_revision"],
                            "author": "builder", "reference": f"https://github.com/{REPO}/commit/{commit}"}
        member["review"] = {**binding, "reviewer": "independent-reviewer", "decision": "accepted"}
        self.suite.suite.plan_pin = fixture.write_plan()
        return {**binding, "repository": REPO, "branch": "main", "commit": commit,
                "policy": POLICY, "checks": {"tests": "success"}}

    def assert_admission(self, expected, reasons, observed):
        code, result = observed
        self.assertEqual(code, 0 if expected == "no_local_veto" else 4)
        findings = [{"task": name, "status": status, "reason": reason} for name, status, reason in reasons]
        self.assertEqual(result["admission"], {"status": expected, "findings": findings})
        if expected != "no_local_veto":
            self.assertIsNone(result["draft"])
            self.assertEqual(result["next_action"], "resolve_quality_block" if expected == "stop" else "recheck")

    def readiness(self, evidence):
        args = self.arguments(evidence=evidence)
        required = ("--required-quality", "--required-quality-sha256", "--reviewed-plan-sha256",
                    "--reviewed-ci", "--reviewed-ci-sha256", "--ci-repository")
        options = ("plan", "--file", self.suite.fixture.paths["plan"], "--readiness-report",
                   *(part for flag in required for part in (flag, args[args.index(flag) + 1])))
        code, out, err = run_cli(*options)
        self.assertEqual(err, "")
        self.assertIn(code, (0, 4))
        return {r["id"]: r for r in json.loads(out)["tasks"]}

    def test_quality_and_ci_cartesian_matrix_preserves_all_nonpassing_facts(self):
        # Independent oracle: each row lists its expected API summary and both causes.
        qs = (TASK, "stop", "mandatory_check_blocked")
        qu = (TASK, "recheck", "mandatory_check_unconfirmed")
        cs = (TASK, "stop", "mandatory_ci_failed")
        cu = (TASK, "recheck", "mandatory_ci_unconfirmed")
        cases = (
            (FORBIDDEN, "failure", "stop", [qs, cs]),
            (FORBIDDEN, "pending", "stop", [qs, cu]),
            (FORBIDDEN, "success", "stop", [qs]),
            (b"from pkg import *\n", "failure", "stop", [qu, cs]),
            (b"from pkg import *\n", "unknown", "recheck", [qu, cu]),
            (b"from pkg import *\n", "success", "recheck", [qu]),
            (CLEAR, "failure", "stop", [cs]),
            (CLEAR, "pending", "recheck", [cu]),
            (CLEAR, "success", "no_local_veto", []),
        )
        for candidate, ci, status, reasons in cases:
            with self.subTest(candidate=candidate, ci=ci):
                evidence = self.replace_result(candidate)
                evidence["checks"]["tests"] = ci
                self.assert_admission(status, reasons, self.invoke(evidence=evidence))
                row = self.readiness(evidence)["B"]
                self.assertEqual(row["admission"], status)
                if reasons:
                    self.assertEqual(row["reason"], next(reason for _, severity, reason in reasons if severity == status))
                    self.assertEqual(self.invoke(evidence=evidence, extra=("--preview-context-file", "pkg/worker.py",
                                                                          "--context-repository", self.repo.root))[1]["admission"],
                                     self.invoke(evidence=evidence)[1]["admission"])
                else:
                    self.assertEqual(row["preparation"], "ready_for_manual_draft")
                self.assert_admission("no_local_veto", [], self.invoke("D", evidence=evidence))
                self.assertEqual(self.invoke(legacy=True)[0], 0)

    def test_repairing_one_source_does_not_clear_the_other_or_reuse_stale_proof(self):
        failed = self.replace_result(FORBIDDEN)
        failed["checks"]["tests"] = "failure"
        qs = (TASK, "stop", "mandatory_check_blocked")
        cs = (TASK, "stop", "mandatory_ci_failed")
        cu = (TASK, "recheck", "mandatory_ci_unconfirmed")
        self.assert_admission("stop", [qs, cs], self.invoke(evidence=failed))
        self.assert_admission("stop", [qs], self.invoke(evidence={**failed, "checks": {"tests": "success"}}))
        # Change the definition as well as result. New quality review is genuinely
        # current, but the prior CI remains tied to the older revision and commit.
        self.suite.fixture.task["goal"] = "Corrected acceptance requirement"
        self.suite.suite.plan_pin = self.suite.fixture.write_plan()
        corrected = self.replace_result(CLEAR)
        self.assertNotEqual(corrected["input_revision"], failed["input_revision"])
        self.assert_admission("recheck", [cu], self.invoke(evidence=failed))
        self.assert_admission("stop", [cs], self.invoke(evidence={**corrected, "checks": {"tests": "failure"}}))
        self.assert_admission("no_local_veto", [], self.invoke(evidence=corrected))

    def test_missing_quality_manifest_entry_keeps_ci_observation_and_future_ci_is_not_checked(self):
        failed = {**self.evidence, "checks": {"tests": "failure"}}
        manifest = self.suite.suite.manifest["tasks"]
        original = manifest.pop(TASK)
        self.assert_admission("stop", [(TASK, "recheck", "mandatory_quality_unknown"),
                                       (TASK, "stop", "mandatory_ci_failed")], self.invoke(evidence=failed))
        manifest[TASK] = original
        self.suite.b["inputs"].update(ci_repository=REPO, ci_branch="main", ci_policy=POLICY)
        self.suite.suite.plan_pin = self.suite.fixture.write_plan()
        # B's own future CI has no proof yet; A's exact current proof suffices.
        self.assert_admission("no_local_veto", [], self.invoke(evidence=self.evidence))
        # C is waiting on B; B now contributes BOTH a missing current result and CI.
        self.assert_admission("recheck", [("B", "recheck", "current_result_unconfirmed"),
                                          ("B", "recheck", "mandatory_ci_unconfirmed")],
                              self.invoke("C", evidence=self.evidence))

    def test_several_predecessors_share_one_observation_and_order_is_canonical(self):
        fixture = self.suite.fixture
        plan = fixture.plan
        a = fixture.task
        failed = self.replace_result(FORBIDDEN)
        failed["checks"]["tests"] = "failure"
        peer = deepcopy(a)
        peer["id"], peer["scope"], peer["assignment_id"] = "E", ["pkg/peer.py"], "peer-job"
        plan["tasks"].append(peer)
        manifest = self.suite.suite.manifest["tasks"]
        manifest["E"] = {**manifest[TASK], "label": "pkg/peer.py", "candidate": str(fixture.directory / "candidate-E")}
        e = self.replace_result(b"from pkg import *\n", name="E")
        e["checks"]["tests"] = "pending"
        bridge = task("X", TASK)
        bridge["assignment_id"] = "bridge-job"
        plan["tasks"].append(bridge)
        plans.PlanLocalTests().pin_result(plan, "X", next(row for row in inspect_plan(plan)["tasks"] if row["id"] == "X"))
        manifest["X"] = None
        self.suite.b["depends_on"].extend(["X", "E"])
        self.suite.suite.plan_pin = fixture.write_plan()
        records = {TASK: failed, "E": e}
        expected = [
            ("E", "recheck", "mandatory_check_unconfirmed"),
            ("E", "recheck", "mandatory_ci_unconfirmed"),
            (TASK, "stop", "mandatory_check_blocked"),
            (TASK, "stop", "mandatory_ci_failed"),
        ]
        with (patch("project_controller.admission.evaluate_file_gate", wraps=evaluate_file_gate) as gate,
              patch.object(ReviewedCI, "evaluate", autospec=True, side_effect=ReviewedCI.evaluate) as ci):
            first = self.invoke(records=records)
            self.assert_admission("stop", expected, first)
            self.assertEqual([call.args[0]["id"] for call in gate.call_args_list], ["E", TASK])
            self.assertEqual([call.args[1]["id"] for call in ci.call_args_list], ["E", TASK])
        self.assert_admission("no_local_veto", [], self.invoke("D", records=records))
        _, c = self.invoke("C", records=records)
        self.assertIsNone(c["draft"])
        self.assertEqual(c["admission"]["status"], "stop")
        self.assertEqual(c["admission"]["findings"][1:], first[1]["admission"]["findings"])
        self.assertEqual(c["admission"]["findings"][0], {"task": "B", "status": "recheck", "reason": "current_result_unconfirmed"})
        # All three documents and dependencies may arrive in another order.
        plan["tasks"].reverse()
        self.suite.b["depends_on"].reverse()
        self.suite.suite.manifest["tasks"] = dict(reversed(list(manifest.items())))
        self.suite.suite.plan_pin = fixture.write_plan()
        self.assertEqual(self.invoke(records=dict(reversed(list(records.items())))), first)
        args = self.arguments(records=records)
        inputs = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in fixture.directory.iterdir()}
        for _ in range(2):
            p = subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, args)],
                               capture_output=True, timeout=15, check=False)
            self.assertEqual((p.returncode, p.stderr, json.loads(p.stdout)), (4, b"", first[1]))
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in fixture.directory.iterdir()}, inputs)
