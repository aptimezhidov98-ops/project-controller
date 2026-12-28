"""Explicit criterion declarations before manual acceptance; no inferred proof."""

import hashlib
import json
import unittest
from copy import deepcopy

import test_change_set_result as changes
import test_gate_local as gate
from test_manual_review import received_response
from test_plan_local import run_cli, task
from test_quality_python import raw, sha

from project_controller.task_plan import PlanError, inspect_plan

_MODE = "manual_criteria_review_v1"


def row(document):
    return next(item for item in inspect_plan(document)["tasks"] if item["id"] == "A")


def marks(criteria, statuses):
    return [{"index": i, "criterion_sha256": hashlib.sha256(json.dumps(criterion, ensure_ascii=True,
             separators=(",", ":")).encode("ascii")).hexdigest(), "status": status,
             "evidence_note": None if status in (None, "unknown") else f"PRIVATE-proof-{i}"}
            for i, (criterion, status) in enumerate(zip(criteria, statuses), 1)]


def summary(status, statuses):
    return {"status": status, "total": len(statuses), "met": statuses.count("met"),
            "not_met": statuses.count("not_met"), "unknown": statuses.count("unknown"),
            "checks": [{"index": i, "status": value} for i, value in enumerate(statuses, 1)],
            "evidence": "reviewer_declared_not_verified"}


class CriteriaSchemaTests(unittest.TestCase):
    def plan(self, *, mode="all", quality=True):
        selected = task("A")
        selected.update(assignment_id="job-A", criteria=["First condition", "Second condition"])
        if quality:
            selected["inputs"]["quality_mode"] = changes.MODE
        selected["inputs"][_MODE] = mode
        document = {"schema_version": 1, "project": "demo", "tasks": [selected, task("B", "A")]}
        return document

    def reviewed(self, *, decision="reviewed", statuses=("met", "met")):
        document = self.plan()
        selected = document["tasks"][0]
        pins = row(document)
        binding = {"assignment_id": "job-A", "input_revision": pins["input_revision"], "tree": "b" * 40,
                   "artifact_sha256": "a" * 64}
        selected["result"] = {**binding, "definition_revision": pins["definition_revision"], "author": "builder"}
        selected["review"] = {**binding, "reviewer": "reviewer", "decision": decision,
                              "criteria_checks": marks(selected["criteria"], statuses), "criteria_response_sha256": "c" * 64}
        return document

    def test_reserved_mode_requires_exact_all_and_change_set_task(self):
        self.assertEqual(row(self.plan())["stage"], "assigned")
        for value in (None, "ALL", "some", "", " all", 1, True):
            with self.subTest(value=value), self.assertRaises(PlanError):
                inspect_plan(self.plan(mode=value))
        with self.assertRaises(PlanError):
            inspect_plan(self.plan(quality=False))

    def test_exact_persisted_review_shape_and_decision_matrix(self):
        for decision, statuses in (("reviewed", ("met", "met")), ("accepted", ("met", "met")),
                                   ("changes_requested", ("met", "unknown")), ("changes_requested", ("met", "not_met"))):
            with self.subTest(decision=decision, statuses=statuses):
                try:
                    stage = row(self.reviewed(decision=decision, statuses=statuses))["stage"]
                except PlanError:
                    self.fail("Valid explicit criterion review must be inspectable")
                self.assertEqual(stage, decision)
        for decision in ("reviewed", "accepted"):
            for statuses in (("met", "unknown"), ("met", "not_met")):
                with self.assertRaises(PlanError):
                    inspect_plan(self.reviewed(decision=decision, statuses=statuses))
        for edit in (lambda t: t["review"].pop("criteria_checks"), lambda t: t["review"].pop("criteria_response_sha256"),
                     lambda t: t["review"].update(criteria_response_sha256="bad"),
                     lambda t: t["review"]["criteria_checks"].reverse(),
                     lambda t: t["review"]["criteria_checks"][0].update(index=True),
                     lambda t: t["review"]["criteria_checks"][0].update(criterion_sha256="d" * 64),
                     lambda t: t["review"]["criteria_checks"][0].update(evidence_note=None),
                     lambda t: t["inputs"].pop(_MODE)):
            edited = self.reviewed()
            edit(edited["tasks"][0])
            with self.assertRaises(PlanError):
                inspect_plan(edited)


@unittest.skipUnless(changes.git_fixture.GIT, "Git is required for exact local review criteria")
class CriteriaReviewCLITests(unittest.TestCase):
    def setUp(self):
        self.f = changes.ChangeSetResultTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.a["inputs"][_MODE] = "all"
        self.f.a["criteria"] = ["Проверить точный результат ", "Second condition"]
        self.source = self.f.evidence_dir / "plan.json"
        self.response = self.f.evidence_dir / "response.json"
        self.output = self.f.evidence_dir / "reviewed.json"
        self.configure((gate.CLEAR, gate.CLEAR, gate.CLEAR))

    def configure(self, sources, *, verdict="success"):
        self.f.change(sources)
        self.f.bind(verdict=verdict)
        self.f.a.pop("review")
        self.f.entry["selected_files"] = changes.FILES[:]
        self.flags = list(self.f.args())

    def options(self, source, mode):
        flags = list(self.flags)
        flags[flags.index("--assess-result")] = mode
        flags[flags.index("--file") + 1] = source
        flags[flags.index("--reviewed-plan-sha256") + 1] = sha(source.read_bytes())
        flags[flags.index("--input-revision") + 1] = row(json.loads(source.read_bytes()))["input_revision"] or "0" * 64
        return flags

    def call(self, *flags, code=0):
        rc, out, err = run_cli(*flags)
        self.assertEqual((rc, err), (code, ""), out)
        result = json.loads(out)
        self.assertEqual(result["authorization"], "not_evaluated")
        self.assertNotIn("PRIVATE-proof", out)
        self.assertNotIn(str(self.f.evidence_dir), out)
        self.assertNotIn(str(self.f.repo.root), out)
        return result

    def document(self, statuses, *, decision="reviewed"):
        return {**received_response(self.f, self.source, decision=decision),
                "criteria_checks": marks(self.f.a["criteria"], statuses)}

    def review(self, *extra, code=0):
        return self.call(*self.options(self.source, "--record-review"), "--review-response", self.response,
                         "--output-plan", self.output, *extra, code=code)

    def record(self, response):
        self.response.write_bytes(raw(response))
        original = self.source.read_bytes()
        preview = self.review("--review-preview")
        self.assertFalse(self.output.exists())
        statuses = [item["status"] for item in response["criteria_checks"]]
        self.assertEqual(preview["criteria_review"], summary("response_observed", statuses))
        token = preview["manual_review"]["confirmation_sha256"]
        confirmed = self.review("--confirm-review", token, "--attest-review-source")
        self.assertEqual(confirmed["manual_review"]["response_sha256"], sha(self.response.read_bytes()))
        expected = json.loads(original)
        expected["tasks"][0]["review"] = {key: response[key] for key in ("input_revision", "assignment_id", "artifact_sha256",
                                                                             "tree", "reviewer", "decision", "criteria_checks")}
        expected["tasks"][0]["review"]["criteria_response_sha256"] = sha(self.response.read_bytes())
        self.assertEqual(json.loads(self.output.read_bytes()), expected)
        self.assertEqual(self.source.read_bytes(), original)
        return expected

    def declare_from(self, source, output):
        before = source.read_bytes()
        flags = self.options(source, "--declare-repair")
        preview = self.call(*flags, "--repair-preview", "--output-plan", output)
        self.assertIsNone(preview["handoff"])
        self.assertFalse(output.exists())
        report = self.call(*flags, "--confirm-repair", preview["manual_repair"]["confirmation_sha256"],
                           "--output-plan", output)
        self.assertEqual(source.read_bytes(), before)
        return report

    def test_repair_handoff_includes_only_ordered_remaining_declared_indices_and_reopens(self):
        self.f.a["criteria"] = ["First", "Second", "Third", "Fourth", "Fifth"]
        self.f.bind()
        self.f.a.pop("review")
        self.flags = list(self.f.args())
        statuses = ("unknown", "not_met", "met", "not_met", "unknown")
        self.record(self.document(statuses, decision="changes_requested"))
        output = self.f.evidence_dir / "repair.json"
        report = self.declare_from(self.output, output)
        self.assertEqual(report["previous_result"]["criteria_review"], summary("declared", list(statuses)))
        context = report["handoff"]["draft"]["repair_context"]
        self.assertEqual(context["reasons"], ["review_changes_requested"])
        self.assertEqual(context.get("criteria_remaining"), {
            "evidence": "reviewer_declared_not_verified", "not_met": [2, 4], "unknown": [1, 5],
        })
        reopened = self.call(*self.options(output, "--repair-handoff"))
        self.assertEqual(reopened["manual_repair"]["status"], "observed")
        self.assertEqual(reopened["handoff"], report["handoff"])

    def test_all_met_explicit_reviewer_veto_preserves_empty_remaining_arrays(self):
        self.record(self.document(("met", "met"), decision="changes_requested"))
        report = self.declare_from(self.output, self.f.evidence_dir / "repair.json")
        context = report["handoff"]["draft"]["repair_context"]
        self.assertEqual(context["reasons"], ["review_changes_requested"])
        self.assertEqual(context.get("criteria_remaining"), {
            "evidence": "reviewer_declared_not_verified", "not_met": [], "unknown": [],
        })

    def test_not_received_marks_do_not_create_negative_or_appear_in_other_negative_handoff(self):
        output = self.f.evidence_dir / "repair.json"
        preview = self.call(*self.options(self.source, "--declare-repair"), "--repair-preview", "--output-plan", output, code=4)
        self.assertEqual(preview["manual_repair"]["reason"], "confirmed_old_failure_required")
        self.assertEqual(preview["previous_result"]["criteria_review"], summary("not_received", ["unknown", "unknown"]))
        self.assertIsNone(preview["handoff"])
        self.assertFalse(output.exists())
        self.f.ci["tasks"]["A"]["checks"]["tests"] = "failure"
        self.flags = list(self.f.args())
        report = self.declare_from(self.source, output)
        context = report["handoff"]["draft"]["repair_context"]
        self.assertEqual(context["reasons"], ["mandatory_ci_failed"])
        self.assertNotIn("criteria_remaining", context)
        self.assertEqual(report["previous_result"]["criteria_review"], summary("not_received", ["unknown", "unknown"]))

    def test_declared_remaining_marks_do_not_change_exhausted_repair_cap(self):
        self.f.a["inputs"]["manual_repair_limit_v1"] = "0"
        self.f.bind()
        self.f.a.pop("review")
        self.flags = list(self.f.args())
        self.record(self.document(("not_met", "unknown"), decision="changes_requested"))
        output = self.f.evidence_dir / "forbidden-repair.json"
        flags = self.options(self.output, "--declare-repair")
        for extra in (("--repair-preview",), ("--confirm-repair", "0" * 64)):
            report = self.call(*flags, *extra, "--output-plan", output, code=4)
            self.assertEqual(report["manual_repair"]["reason"], "repair_limit_exhausted")
            self.assertEqual(report["manual_repair"]["status"], "blocked")
            self.assertEqual(report["repair_budget"]["remaining"], 0)
            self.assertEqual(report["previous_result"]["criteria_review"], summary("declared", ["not_met", "unknown"]))
            self.assertEqual(report["repair_checkpoint"]["reasons"], ["review_changes_requested"])
            self.assertNotIn("criteria_remaining", report["repair_checkpoint"])
            self.assertIsNone(report["handoff"])
            self.assertIsNone(report["manual_repair"]["confirmation_sha256"])
            self.assertFalse(output.exists())

    def test_exact_two_criteria_template_and_complete_declared_review_separate_acceptance(self):
        report = self.call(*self.options(self.source, "--review-card"))
        template = report["review_card"]["response_template"]
        expected = self.document((None, None))
        expected.update(reviewer=None, decision=None)
        self.assertEqual(template, expected)
        self.assertEqual(report["review_card"]["requirements"]["criteria"], self.f.a["criteria"])
        self.assertEqual(report["criteria_review"], summary("not_received", ["unknown", "unknown"]))
        reviewed = self.record(self.document(("met", "met")))
        result = self.call(*self.options(self.output, "--assess-result"), code=4)
        self.assertEqual(result["criteria_review"], summary("declared", ["met", "met"]))
        self.assertEqual(row(reviewed)["stage"], "reviewed")
        accepted = self.f.evidence_dir / "accepted.json"
        preview = self.call(*self.options(self.output, "--assess-result"), "--output-plan", accepted, "--acceptance-preview")
        self.call(*self.options(self.output, "--accept-result"), "--output-plan", accepted, "--confirm-acceptance",
                  preview["manual_acceptance"]["confirmation_sha256"])
        reviewed["tasks"][0]["review"]["decision"] = "accepted"
        self.assertEqual(json.loads(accepted.read_bytes()), reviewed)
        result = self.call(*self.options(accepted, "--assess-result"))
        self.assertEqual(result["criteria_review"], summary("declared", ["met", "met"]))
        self.assertEqual(result["verdict"], "verified_for_scope")

    def test_duplicate_criteria_ordered_by_ordinal_and_incomplete_positive_review_can_be_completed(self):
        self.f.a["criteria"] = ["Same criterion", "Same criterion"]
        self.f.bind()
        self.f.a.pop("review")
        self.flags = list(self.f.args())
        template = self.call(*self.options(self.source, "--review-card"))["review_card"]["response_template"]["criteria_checks"]
        self.assertEqual([item["index"] for item in template], [1, 2])
        self.assertEqual(template[0]["criterion_sha256"], template[1]["criterion_sha256"])
        before = self.source.read_bytes()
        for statuses in (("met", "unknown"), ("met", "not_met")):
            self.response.write_bytes(raw(self.document(statuses)))
            result = self.review("--review-preview", code=4)
            self.assertEqual(result["manual_review"]["reason"], "criteria_review_incomplete")
            self.assertEqual(result["criteria_review"], summary("response_observed", list(statuses)))
            self.assertIsNone(result["manual_review"]["confirmation_sha256"])
            self.assertFalse(self.output.exists())
            self.assertEqual(self.source.read_bytes(), before)
        self.review("--confirm-review", "0" * 64, "--attest-review-source", code=4)
        self.call(*self.options(self.source, "--declare-repair"), "--repair-preview", "--output-plan",
                  self.f.evidence_dir / "unused-repair.json", code=4)
        self.record(self.document(("met", "met")))

    def test_explicit_reviewer_veto_even_when_all_met_or_other_mark_unknown(self):
        for index, statuses in enumerate((("met", "met"), ("met", "unknown"), ("met", "not_met"))):
            with self.subTest(statuses=statuses):
                self.output = self.f.evidence_dir / f"rejected-{index}.json"
                response = self.document(statuses, decision="changes_requested")
                response["criteria_checks"][0]["evidence_note"] = "я" * 120  # exactly 240 UTF-8 bytes
                self.record(response)
                result = self.call(*self.options(self.output, "--assess-result"), code=3)
                self.assertEqual(result["criteria_review"], summary("declared", list(statuses)))
                self.call(*self.options(self.output, "--assess-result"), "--acceptance-preview", "--output-plan",
                          self.f.evidence_dir / f"accepted-{index}.json", code=3)

    def test_invalid_ordinary_response_rows_and_utf8_note_validation_no_receipt(self):
        valid = self.document(("met", "met"))
        cases = (lambda r: r.pop("criteria_checks"), lambda r: r.update(criteria_checks=[]),
                 lambda r: r["criteria_checks"].pop(), lambda r: r["criteria_checks"].reverse(),
                 lambda r: r["criteria_checks"][0].update(index=True),
                 lambda r: r["criteria_checks"][0].update(criterion_sha256="d" * 64),
                 lambda r: r["criteria_checks"][0].update(status=None),
                 lambda r: r["criteria_checks"][0].update(status="done"),
                 lambda r: r["criteria_checks"][0].update(evidence_note=""),
                 lambda r: r["criteria_checks"][0].update(evidence_note="   "),
                 lambda r: r["criteria_checks"][0].update(evidence_note="a\n"),
                 lambda r: r["criteria_checks"][0].update(evidence_note="я" * 121),
                 lambda r: r["criteria_checks"][0].update(evidence_note=None),
                 lambda r: r["criteria_checks"][0].update(extra=True),
                 lambda r: r["criteria_checks"][0].pop("status"))
        for edit in cases:
            response = deepcopy(valid)
            edit(response)
            self.response.write_bytes(raw(response))
            result = self.review("--review-preview", code=4)
            self.assertEqual(result["manual_review"]["reason"], "response_unconfirmed")
            self.assertIsNone(result["manual_review"]["confirmation_sha256"])
            self.assertFalse(self.output.exists())

    def test_all_met_declarations_do_not_replace_quality_or_ci(self):
        self.configure((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR), verdict="failure")
        self.record(self.document(("met", "met")))
        report = self.call(*self.options(self.output, "--assess-result"), code=3)
        self.assertEqual(report["criteria_review"], summary("declared", ["met", "met"]))
        self.assertEqual(report["ci"]["status"], "stop")
        self.assertIn("rejected", [item["verdict"] for item in report["files"]])
        self.call(*self.options(self.output, "--assess-result"), "--acceptance-preview", "--output-plan",
                  self.f.evidence_dir / "forbidden-accept.json", code=3)
        repair = self.declare_from(self.output, self.f.evidence_dir / "repair.json")
        context = repair["handoff"]["draft"]["repair_context"]
        self.assertEqual(context["reasons"], ["mandatory_quality_rejected", "mandatory_ci_failed"])
        self.assertEqual(context.get("criteria_remaining"), {
            "evidence": "reviewer_declared_not_verified", "not_met": [], "unknown": [],
        })

    def test_new_repaired_result_clears_old_marks_and_restarts_checklist(self):
        self.record(self.document(("met", "not_met"), decision="changes_requested"))
        declared = self.f.evidence_dir / "repair.json"
        flags = self.options(self.output, "--declare-repair")
        preview = self.call(*flags, "--repair-preview", "--output-plan", declared)
        self.call(*flags, "--confirm-repair", preview["manual_repair"]["confirmation_sha256"], "--output-plan", declared)
        self.f.plan = json.loads(declared.read_bytes())
        self.f.a = self.f.plan["tasks"][0]
        self.assertIn("criteria_checks", self.f.a["review"])
        self.f.change((b"from pkg.domain import second\n", gate.CLEAR, gate.CLEAR))
        self.f.bind()
        self.f.entry["selected_files"] = changes.FILES[:]
        manifest, ci = self.f.evidence_dir / "manifest.json", self.f.evidence_dir / "ci.json"
        manifest.write_bytes(raw(self.f.manifest))
        ci.write_bytes(raw(self.f.ci))
        self.flags[self.flags.index("--required-quality-sha256") + 1] = sha(manifest.read_bytes())
        self.flags[self.flags.index("--reviewed-ci-sha256") + 1] = sha(ci.read_bytes())
        received = self.f.evidence_dir / "received.json"
        flags = self.options(declared, "--record-repaired-result") + ["--result-author", "builder"]
        for name in ("--reviewed-ci", "--reviewed-ci-sha256", "--ci-repository"):
            pos = flags.index(name)
            del flags[pos:pos + 2]
        preview = self.call(*flags, "--output-plan", received, "--result-preview")
        self.assertEqual(preview["criteria_review"], summary("not_received", ["unknown", "unknown"]))
        self.call(*flags, "--output-plan", received, "--confirm-result", preview["manual_result"]["confirmation_sha256"])
        plan = json.loads(received.read_bytes())
        self.assertNotIn("review", plan["tasks"][0])
        self.assertEqual(row(plan)["stage"], "produced")
        report = self.call(*self.options(received, "--review-card"))
        self.assertEqual(report["criteria_review"], summary("not_received", ["unknown", "unknown"]))
        self.assertEqual(report["review_card"]["response_template"]["criteria_checks"], marks(self.f.a["criteria"], (None, None)))
        # A new current result with a confirmed negative CI report has no current
        # review; the old declaration must not appear in its next repair handoff.
        self.f.ci["tasks"]["A"]["checks"]["tests"] = "failure"
        ci.write_bytes(raw(self.f.ci))
        self.flags[self.flags.index("--reviewed-ci-sha256") + 1] = sha(ci.read_bytes())
        repair = self.declare_from(received, self.f.evidence_dir / "repair-2.json")
        self.assertEqual(repair["previous_result"]["criteria_review"], summary("not_received", ["unknown", "unknown"]))
        context = repair["handoff"]["draft"]["repair_context"]
        self.assertEqual(context["reasons"], ["mandatory_ci_failed"])
        self.assertNotIn("criteria_remaining", context)

    def test_unflagged_legacy_template_report_and_receipt_stay_exact(self):
        self.f.a["inputs"].pop(_MODE)
        self.f.bind()
        self.f.a.pop("review")
        self.flags = list(self.f.args())
        response = received_response(self.f, self.source)
        report = self.call(*self.options(self.source, "--review-card"))
        self.assertNotIn("criteria_review", report)
        self.assertEqual(report["review_card"]["response_template"], {**response, "reviewer": None, "decision": None})
        self.response.write_bytes(raw(response))
        preview = self.review("--review-preview")
        self.assertNotIn("criteria_review", preview)
        self.review("--confirm-review", preview["manual_review"]["confirmation_sha256"], "--attest-review-source")
        expected = deepcopy(self.f.plan)
        expected["tasks"][0]["review"] = {key: response[key] for key in ("input_revision", "assignment_id", "artifact_sha256",
                                                                            "tree", "reviewer", "decision")}
        self.assertEqual(json.loads(self.output.read_bytes()), expected)
