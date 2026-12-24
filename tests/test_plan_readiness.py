"""Plan-wide observation through the public CLI; no draft text or dispatch advice."""

import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_plan_before_dispatch as before
import test_plan_local as plans
import test_plan_required_ci as ci_fixture
from test_gate_local import CLEAR, FORBIDDEN, TASK
from test_plan_local import run_cli, task
from test_quality_python import raw, sha

from project_controller.admission import read_quality_manifest
from project_controller.ci_admission import ReviewedCI
from project_controller.gate import evaluate_file_gate
from project_controller.local_file import LocalFileError, read_local_bytes
from project_controller.task_plan import MAX_BYTES, MAX_TASKS, inspect_plan


class PlanReadinessTests(unittest.TestCase):
    def setUp(self):
        self.prep = before.PlanBeforeDispatchTests()
        self.prep.setUp()
        self.addCleanup(self.prep.doCleanups)
        self.suite = self.prep.suite
        self.fixture = self.prep.fixture

    def flags(self):
        payload = raw(self.suite.manifest)
        self.suite.manifest_path.write_bytes(payload)
        return ("plan", "--file", self.fixture.paths["plan"], "--readiness-report",
                "--required-quality", self.suite.manifest_path, "--required-quality-sha256", sha(payload),
                "--reviewed-plan-sha256", self.suite.plan_pin)

    def observe(self, args=None, code=0):
        rc, stdout, err = run_cli(*(args or self.flags()))
        self.assertEqual((rc, err), (code, ""))
        for private in ("PRIVATE", "pkg/worker.py", str(self.fixture.directory), "review_and_copy",
                        '"goal":', '"draft":', '"next_action":', '"selected_task":', "Acceptance check"):
            self.assertNotIn(private, stdout)
        out = json.loads(stdout)
        self.assertEqual((out["authorization"], out["execution"], out["transmission"]),
                         ("not_evaluated", "not_performed", "not_performed"))
        self.assertEqual(sum(out["counts"].values()), len(out["tasks"]))
        return out

    def rows(self, *args, **kwargs):
        return {r["id"]: r for r in self.observe(*args, **kwargs)["tasks"]}

    def save(self):
        self.suite.plan_pin = self.fixture.write_plan()

    def test_strict_separate_from_plan_and_no_implicit_action_or_state_writes(self):
        args = self.flags()
        files = list(self.fixture.directory.iterdir())
        state = [(p.read_bytes(), p.stat().st_mtime_ns) for p in files]
        with (patch("subprocess.Popen", side_effect=AssertionError("execution")),
              patch("socket.socket.connect", side_effect=AssertionError("network"))):
            report = self.observe(args)
        self.assertEqual(state, [(p.read_bytes(), p.stat().st_mtime_ns) for p in files])
        self.assertEqual(set(files), set(self.fixture.directory.iterdir()))
        self.assertEqual(report["status"], "observed")
        self.assertEqual([r["id"] for r in report["tasks"]], sorted([TASK, "B", "C", "D"]))
        rows = {r["id"]: r for r in report["tasks"]}
        self.assertEqual((rows[TASK]["plan_stage"], rows[TASK]["preparation"], rows[TASK]["admission"]),
                         ("accepted", "not_prepared_in_plan", "not_evaluated"))
        self.assertEqual((rows["C"]["plan_reason"], rows["C"]["preparation"], rows["C"]["admission"]),
                         ("dependency_unaccepted", "not_prepared_in_plan", "not_evaluated"))
        self.assertEqual((rows["B"]["plan_reason"], rows["B"]["preparation"], rows["B"]["reason"]),
                         ("planning_only", "stopped", "mandatory_check_blocked"))
        self.assertEqual((rows["D"]["preparation"], rows["D"]["admission"]), ("ready_for_manual_draft", "no_local_veto"))
        self.fixture.plan["tasks"].reverse()
        self.save()
        self.assertEqual(self.observe()["tasks"], report["tasks"])

    def test_stale_review_and_missing_component_do_not_make_independent_d_unknown(self):
        self.prep.accept_a()
        self.assertEqual(self.rows()["B"]["preparation"], "ready_for_manual_draft")
        del self.suite.manifest["tasks"][TASK]
        rows = self.rows(code=4)
        self.assertEqual((rows["B"]["preparation"], rows["D"]["preparation"]), ("requires_recheck", "ready_for_manual_draft"))
        self.fixture.task["review"]["tree"] = "f"*40
        self.save()
        rows = self.rows()
        self.assertEqual((rows["B"]["plan_reason"], rows["B"]["admission"]), ("dependency_unaccepted", "not_evaluated"))

    def test_invalid_global_pins_manifest_members_and_invalid_plan_are_not_confirmed(self):
        for flag, reason in (("--required-quality-sha256", "quality_manifest_unconfirmed"),
                             ("--reviewed-plan-sha256", "reviewed_plan_unconfirmed")):
            args = list(self.flags())
            args[args.index(flag)+1] = "0"*64
            report = self.observe(args, code=4)
            self.assertEqual(report["reason"], reason)
            self.assertFalse(any(row["preparation"] == "ready_for_manual_draft" for row in report["tasks"]))
        self.suite.manifest["tasks"]["unknown"] = None
        self.assertEqual(self.observe(code=4)["reason"], "quality_manifest_unconfirmed")

    def test_ordinary_prepare_can_be_too_large_only_after_deferred_rule(self):
        self.prep.accept_a()
        self.prep.b["constraints"] = ["x"*490]*15
        # Find a boundary reproducibly for this exact task, without assuming SHA text lengths.
        for n in range(5, 490, 10):
            self.prep.b["constraints"][-1] = "x"*n
            self.prep.b["criteria"] = ["c"*480]
            self.save()
            args = self.suite.draft_arguments("B")
            _, out, _ = run_cli(*args, "--before-dispatch")
            ordinary = run_cli(*self.suite.draft_arguments("B", strict=False))
            if ordinary[0] == 0 and json.loads(out)["reason"] == "draft_too_large":
                break
        else:
            self.fail("fixture must distinguish ordinary from final strict size")
        row = self.rows()["B"]
        self.assertEqual((row["admission"], row["preparation"], row["reason"]),
                         ("no_local_veto", "not_prepared", "draft_too_large"))

    def test_no_sensitive_task_id_or_untrusted_metadata_is_serialized(self):
        d = self.fixture.plan["tasks"][-1]
        d["id"] = "ghp_fixture_marker"
        self.suite.manifest["tasks"][d["id"]] = self.suite.manifest["tasks"].pop("D")
        self.fixture.plan["tasks"].append(task("D"))
        self.suite.manifest["tasks"]["D"] = None
        self.save()
        report = self.observe()
        self.assertNotIn("ghp_fixture", json.dumps(report))
        self.assertEqual(sum(row["id"] is None for row in report["tasks"]), 1)

    def test_malformed_and_mixed_modes_reject_before_reading_any_snapshot(self):
        args = self.flags()
        bad = (args[:4], (*args, "--readiness-report"), (*args, "--coordination"), (*args, "--before-dispatch"),
               (*args, "--input-revision", "a"*64), (*args, "--draft-task", "D"), (*args, "--context-repository", "."),
               (*args, "--reviewed-ci", "file"), (*args, "--required-quality", "again"))
        with patch("project_controller.plan.read_snapshot", side_effect=AssertionError("snapshot")):
            for flags in bad:
                with self.subTest(flags=flags):
                    code, stdout, _ = run_cli(*flags)
                    self.assertEqual((code, stdout), (2, ""))

    def test_one_shared_observation_and_exact_total_visit_limit(self):
        plan = self.fixture.plan
        parents = [task("P0"), task("P1")]
        for item in parents:
            item["assignment_id"] = "parent-assignment"
        plan["tasks"] = [self.fixture.task, *parents]
        for item in parents:
            row = next(r for r in inspect_plan(plan)["tasks"] if r["id"] == item["id"])
            plans.PlanLocalTests().pin_result(plan, item["id"], row)
            self.suite.manifest["tasks"][item["id"]] = None
        for key in ("B", "C", "D"):
            self.suite.manifest["tasks"].pop(key)
        for i in range(65):
            child = task(f"T{i:02}", TASK, "P0", "P1")
            plan["tasks"].append(child)
            self.suite.manifest["tasks"][child["id"]] = None
        self.save()
        with (patch("project_controller.admission.read_quality_manifest", wraps=read_quality_manifest) as manifest,
              patch("project_controller.admission.evaluate_file_gate", wraps=evaluate_file_gate) as gate):
            report = self.observe(code=4)
        self.assertEqual((manifest.call_count, gate.call_count), (1, 1))
        self.assertEqual((report["member_visits"], report["member_visit_limit"]), (256, 256))
        self.assertEqual(report["counts"], {"not_prepared_in_plan": 3, "stopped": 64, "not_evaluated": 1})
        last = next(row for row in report["tasks"] if row["id"] == "T64")
        self.assertEqual((last["admission"], last["reason"]),
                         ("not_evaluated", "observation_budget_exhausted"))
        self.fixture.paths["candidate"].unlink()
        self.assertEqual(self.observe(code=4)["counts"]["requires_recheck"], 64)

    def test_ready_rows_agree_with_exact_single_task_cli_and_no_review_reuse_after_change(self):
        for corrected in (False, True):
            if corrected:
                self.prep.accept_a()
            rows = self.rows()
            for name in ("B", "D"):
                code, text, _ = run_cli(*self.suite.draft_arguments(name), "--before-dispatch")
                canonical = json.loads(text)
                self.assertEqual((rows[name]["admission"], rows[name]["preparation"] == "ready_for_manual_draft"),
                                 (canonical["admission"]["status"], canonical["status"] == "prepared"))
                self.assertEqual(code == 0, canonical["status"] == "prepared")

    def test_empty_plan_is_not_complete_and_not_authority(self):
        args = list(self.flags())
        self.fixture.plan["tasks"].clear()
        self.suite.manifest["tasks"].clear()
        args[-1] = self.fixture.write_plan()
        data = raw(self.suite.manifest)
        self.suite.manifest_path.write_bytes(data)
        args[args.index("--required-quality-sha256")+1] = sha(data)
        self.assertEqual(self.observe(args, code=4)["reason"], "empty_plan")

    def _check_ci_scopes(self, options, expected_b, *, document_issue=None, quality_block=False):
        # P1: a root document warning does not discard independently observed row facts.
        codes = {"no_local_veto": 0, "stop": 4, "recheck": 4}
        preparations = {"no_local_veto": "ready_for_manual_draft", "stop": "stopped", "recheck": "requires_recheck"}
        reasons = {"recheck": "mandatory_ci_unconfirmed", "stop": "mandatory_ci_failed"}
        expected = "stop" if quality_block else expected_b
        incomplete = document_issue is not None or expected == "recheck"
        report = self.observe((*self.flags(), *options), code=4 if incomplete else 0)
        self.assertEqual(report["status"], "incomplete" if incomplete else "observed")
        self.assertEqual(report["reason"], "reviewed_ci_unconfirmed" if document_issue else
                         "incomplete_observation" if incomplete else "plan_observed")
        rows = {r["id"]: r for r in report["tasks"]}
        self.assertEqual((rows["C"]["preparation"], rows["C"]["admission"]), ("not_prepared_in_plan", "not_evaluated"))
        for name, status in (("B", expected), ("D", "no_local_veto")):
            row = rows[name]
            self.assertEqual((row["admission"], row["preparation"]), (status, preparations[status]))
            findings = []
            if name == "B":
                if quality_block:
                    findings.append({"task": TASK, "status": "stop", "reason": "mandatory_check_blocked"})
                if expected_b in reasons:
                    findings.append({"task": TASK, "status": expected_b, "reason": reasons[expected_b]})
            if findings:
                self.assertEqual(row["reason"], next(f["reason"] for f in findings if f["status"] == status))
            rc, out, err = run_cli(*self.suite.draft_arguments(name), "--before-dispatch", *options)
            self.assertEqual((rc, err), (codes[status], ""))
            self.assertNotIn("ghp_fixture_marker", out)
            self.assertNotIn(str(self.fixture.directory), out)
            single = json.loads(out)
            admission = {"status": status, "findings": findings}
            if document_issue:
                admission["ci_document_issue"] = document_issue
            self.assertEqual((single["admission"], single["authorization"]), (admission, "not_evaluated"))
            if status == "no_local_veto":
                self.assertEqual((single["status"], single["draft"]["id"]), ("prepared", name))
            else:
                self.assertEqual((single["status"], single["draft"]), ("not_prepared", None))
                preview = run_cli(*self.suite.draft_arguments(name), "--before-dispatch", *options,
                                  "--preview-context-file", "pkg/worker.py", "--context-repository", ".")
                self.assertEqual(preview, (rc, out, err))
        self.assertEqual(report.get("ci_document_issue"), document_issue)
        if document_issue is None:
            self.assertNotIn("ci_document_issue", report)
        return report

    def make_ci_fixture(self):
        suite = ci_fixture.RequiredCITests()
        suite.setUp()
        self.addCleanup(suite.doCleanups)
        self.prep, self.fixture, self.suite = suite.suite, suite.suite.fixture, suite.suite.suite
        return suite

    def ci_options(self, suite, data, *, name="ci-proof.json", pin=None):
        path = self.fixture.directory / name
        if data is not None:
            path.write_bytes(data)
        return ("--reviewed-ci", path, "--reviewed-ci-sha256", pin or sha(data or b"missing"),
                "--ci-repository", suite.repo.root)

    @unittest.skipUnless(ci_fixture.git_fixture.GIT, "Git is required for exact CI result binding")
    def test_report_and_selected_draft_distinguish_omitted_invalid_and_irrelevant_ci_proof(self):
        suite = self.make_ci_fixture()
        self._check_ci_scopes((), "recheck")
        passed = suite.evidence
        failed = {**passed, "checks": {"tests": "failure"}}
        unknown = {**passed, "checks": {"tests": "unknown"}}
        # Even a plausible successful surplus row cannot substitute for a known task.
        cases = (
            ("missing-file", {TASK: passed}, "recheck", "unavailable"),
            ("wrong-pin", {TASK: passed}, "recheck", "pin_mismatch"),
            ("surplus", {"outside": passed, TASK: passed}, "no_local_veto", "surplus_task_ids"),
            ("surplus-and-failure", {"outside": passed, TASK: failed}, "stop", "surplus_task_ids"),
            ("surplus-and-unknown", {"outside": failed, TASK: unknown}, "recheck", "surplus_task_ids"),
            ("only-foreign", {"outside": passed}, "recheck", "surplus_task_ids"),
            ("success", {TASK: passed}, "no_local_veto", None),
            ("failure", {TASK: failed}, "stop", None),
            ("unknown", {TASK: unknown}, "recheck", None),
            ("malformed-known", {TASK: {"unexpected": True}}, "recheck", None),
            ("empty", {}, "recheck", None),
            ("stale-revision", {"outside": passed, TASK: {**passed, "input_revision": "a"*64}}, "recheck", "surplus_task_ids"),
            ("stale-tree", {"outside": passed, TASK: {**passed, "tree": "a"*40}}, "recheck", "surplus_task_ids"),
            ("other-assignment", {"outside": passed, TASK: {**passed, "assignment_id": "different"}}, "recheck", "surplus_task_ids"),
            ("surplus-private", {"ghp_fixture_marker": {"ignored": "PRIVATE"}, TASK: passed}, "no_local_veto", "surplus_task_ids"),
        )
        for name, records, expected_b, issue in cases:
            with self.subTest(case=name):
                data = raw({"schema_version": 1, "project": "demo", "tasks": records})
                options = self.ci_options(suite, None if name == "missing-file" else data,
                                          name=name, pin="0"*64 if name == "wrong-pin" else None)
                report = self._check_ci_scopes(options, expected_b, document_issue=issue)
                self.assertNotIn("ghp_fixture_marker", json.dumps(report))

    @unittest.skipUnless(ci_fixture.git_fixture.GIT, "Git is required for exact CI result binding")
    def test_invalid_outer_ci_document_never_uses_its_records_but_keeps_quality_stop(self):
        suite = self.make_ci_fixture()
        blocked = suite.replace_result(FORBIDDEN)
        blocked["checks"] = {"tests": "failure"}
        good = {"schema_version": 1, "project": "demo", "tasks": {TASK: blocked}}
        variants = [
            (b"not-json", "invalid_document"),
            (raw({**good, "project": "other"}), "invalid_document"),
            (raw({**good, "tasks": {TASK: blocked, "not a valid id": blocked}}), "invalid_document"),
            (raw(good).replace(b'"tasks": {', b'"tasks": {"' + TASK.encode() + b'": {}, ', 1), "invalid_document"),
            (raw({**good, "tasks": {TASK: blocked, **{f"outside-{n}": None for n in range(MAX_TASKS)}}}), "invalid_document"),
            (b" " * (MAX_BYTES + 1), "invalid_document"),
            (None, "unavailable"),
        ]
        for n, (data, issue) in enumerate(variants):
            with self.subTest(case=n), patch("project_controller.ci_admission.LocalGit", side_effect=AssertionError("untrusted CI lookup")):
                options = self.ci_options(suite, data, name=f"invalid-{n}")
                self._check_ci_scopes(options, "recheck", document_issue=issue, quality_block=True)
        for flag, issue in (("pin", "pin_mismatch"), ("directory", "unavailable"), ("changed", "unavailable")):
            options = self.ci_options(suite, raw(good), name=flag, pin="0"*64 if flag == "pin" else None)
            if flag == "directory":
                options[1].unlink()
                options[1].mkdir()
            read = LocalFileError("changed") if flag == "changed" else read_local_bytes
            with (self.subTest(flag=flag), patch("project_controller.ci_admission.read_local_bytes", side_effect=read),
                  patch("project_controller.ci_admission.LocalGit", side_effect=AssertionError("untrusted CI lookup"))):
                self._check_ci_scopes(options, "recheck", document_issue=issue, quality_block=True)

        # The same two current failures survive a valid map containing a spare ID.
        surplus = {**good, "tasks": {"outside": None, TASK: blocked}}
        options = self.ci_options(suite, raw(surplus))
        self._check_ci_scopes(options, "stop", document_issue="surplus_task_ids", quality_block=True)

    @unittest.skipUnless(ci_fixture.git_fixture.GIT, "Git is required for exact CI result binding")
    def test_scoped_report_remains_transitive_and_independent_d_still_needs_its_own_inputs(self):
        suite = self.make_ci_fixture()
        # B is accepted in the plan even though the mandatory CI observation for A failed.
        self.prep.b["assignment_id"] = "B-reviewed"
        self.save()
        row = next(r for r in inspect_plan(self.fixture.plan)["tasks"] if r["id"] == "B")
        plans.PlanLocalTests().pin_result(self.fixture.plan, "B", row)
        self.prep.candidate.write_bytes(CLEAR)
        for data in (self.prep.b["result"], self.prep.b["review"]):
            data["artifact_sha256"] = sha(CLEAR)
        d = next(t for t in self.fixture.plan["tasks"] if t["id"] == "D")
        d["inputs"].update(quality_policy="a"*64)
        self.save()
        for outcome, severity, issue in (("failure", "stop", "surplus_task_ids"), ("unknown", "recheck", "invalid_document")):
            evidence = {**suite.evidence, "checks": {"tests": outcome}}
            doc = {"schema_version": 1, "project": "demo" if issue == "surplus_task_ids" else "wrong",
                   "tasks": {"outside": None, TASK: evidence}}
            options = self.ci_options(suite, raw(doc))
            flags = (*self.flags(), *options)
            before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.fixture.directory.iterdir()}
            with (patch("project_controller.ci_admission.read_local_bytes", wraps=read_local_bytes) as read,
                  patch.object(ReviewedCI, "evaluate", autospec=True, side_effect=ReviewedCI.evaluate) as ci):
                result = self.observe(flags, code=4)
                self.assertEqual(read.call_count, 1)
                self.assertEqual(ci.call_count, int(issue == "surplus_task_ids"))
            rows = {r["id"]: r for r in result["tasks"]}
            self.assertEqual(rows["B"]["preparation"], "not_prepared_in_plan")
            self.assertEqual((rows["C"]["admission"], rows["D"]["admission"]), (severity, "recheck"))
            for _ in range(2):
                run = subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, flags)],
                                     capture_output=True, timeout=15, check=False)
                self.assertEqual((run.returncode, run.stderr, json.loads(run.stdout)), (4, b"", result))
            self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.fixture.directory.iterdir()}, before)
            for name in ("C", "D"):
                _, out, _ = run_cli(*self.suite.draft_arguments(name), "--before-dispatch", *options)
                self.assertEqual(json.loads(out)["admission"]["status"], rows[name]["admission"])
            self.fixture.plan["tasks"].reverse()
            self.suite.manifest["tasks"] = dict(reversed(list(self.suite.manifest["tasks"].items())))
            self.save()
            doc["tasks"] = dict(reversed(list(doc["tasks"].items())))
            reordered = self.ci_options(suite, raw(doc))
            self.assertEqual(self.observe((*self.flags(), *reordered), code=4), result)

    @unittest.skipUnless(ci_fixture.git_fixture.GIT, "Git is required for exact CI result binding")
    def test_bad_plan_or_quality_pin_still_prevents_all_observation_with_explicit_ci(self):
        suite = self.make_ci_fixture()
        options = self.ci_options(suite, raw({"schema_version": 1, "project": "demo", "tasks": {TASK: suite.evidence}}))
        for flag, reason in (("--reviewed-plan-sha256", "reviewed_plan_unconfirmed"),
                             ("--required-quality-sha256", "quality_manifest_unconfirmed")):
            args = list((*self.flags(), *options))
            args[args.index(flag) + 1] = "0"*64
            with (self.subTest(flag=flag), patch("project_controller.ci_admission.read_local_bytes",
                                                side_effect=AssertionError("CI read before trusted plan/manifest"))):
                report = self.observe(args, code=4)
                self.assertEqual(report["reason"], reason)
                self.assertEqual(report["member_visits"], 0)
                self.assertNotIn("ci_document_issue", report)
                self.assertFalse(any(row["preparation"] == "ready_for_manual_draft" for row in report["tasks"]))

    @unittest.skipUnless(ci_fixture.git_fixture.GIT, "Git is required for exact CI result binding")
    def test_surplus_map_does_not_weaken_exact_file_binding(self):
        suite = self.make_ci_fixture()
        options = self.ci_options(suite, raw({"schema_version": 1, "project": "demo",
                                             "tasks": {"outside": suite.evidence, TASK: suite.evidence}}))
        self._check_ci_scopes(options, "no_local_veto", document_issue="surplus_task_ids")
        self.suite.manifest["tasks"][TASK]["label"] = "pkg/unreviewed.py"
        report = self.observe((*self.flags(), *options), code=4)
        b = next(row for row in report["tasks"] if row["id"] == "B")
        self.assertEqual((b["admission"], b["preparation"], b["reason"]),
                         ("recheck", "requires_recheck", "quality_evidence_unconfirmed"))
        code, out, err = run_cli(*self.suite.draft_arguments("B"), "--before-dispatch", *options)
        self.assertEqual((code, err), (4, ""))
        self.assertEqual(json.loads(out)["admission"], {
            "status": "recheck", "ci_document_issue": "surplus_task_ids", "findings": [
                {"task": TASK, "status": "recheck", "reason": "quality_evidence_unconfirmed"},
                {"task": TASK, "status": "recheck", "reason": "mandatory_ci_unconfirmed"},
            ]})
