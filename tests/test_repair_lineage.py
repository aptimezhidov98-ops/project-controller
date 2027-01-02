"""Opt-in bounded manual repair lineage; source pins, not global execution counts."""

import hashlib
import json
import subprocess
import sys
import unittest
from copy import deepcopy
from unittest.mock import patch

import test_change_set_result as changes
import test_gate_local as gate
import test_manual_repair as manual
from test_manual_review import received_response
from test_plan_local import run_cli, task
from test_quality_python import raw, sha

from project_controller import manual_repair
from project_controller.repair_state import declare_repair, reconstruct_repair
from project_controller.task_plan import PlanError, inspect_plan

_LIMIT = "manual_repair_limit_v1"


def row(document, name="A"):
    return next(item for item in inspect_plan(document)["tasks"] if item["id"] == name)


def budget(limit, used):
    return {"limit": limit, "used": used, "remaining": limit - used,
            "scope": "selected_plan_lineage_only", "global_attempts": "not_evaluated"}


def history_entry(document):
    selected = document["tasks"][0]
    result = selected["result"]
    return {"from_assignment_id": result["assignment_id"], "from_definition_revision": result["definition_revision"],
            "from_input_revision": result["input_revision"], "from_artifact_sha256": result["artifact_sha256"],
            "from_tree": result["tree"], "next_assignment_id": manual.repair_id(document, selected)}


def expected_declaration(document):
    current = deepcopy(document)
    selected = current["tasks"][0]
    entry = history_entry(document)
    selected["assignment_id"] = entry["next_assignment_id"]
    selected.setdefault("repair_history", []).append(entry)
    return current


def synthetic_result(document, *, accepted=False):
    selected = document["tasks"][0]
    pins = row(document)
    selected["result"] = {"definition_revision": pins["definition_revision"], "input_revision": pins["input_revision"],
                          "assignment_id": selected["assignment_id"], "artifact_sha256": "a" * 64,
                          "tree": "b" * 40, "author": "builder"}
    selected.pop("review", None)
    if accepted:
        selected["review"] = {key: selected["result"][key] for key in ("input_revision", "assignment_id", "artifact_sha256", "tree")}
        selected["review"].update(reviewer="reviewer", decision="accepted")
    return document


class RepairLineageSchemaTests(unittest.TestCase):
    def root(self, limit=None):
        selected = task("A")
        selected["inputs"]["quality_mode"] = changes.MODE
        if limit is not None:
            selected["inputs"][_LIMIT] = limit
        selected["assignment_id"] = "job-A"
        return {"schema_version": 1, "project": "demo", "tasks": [selected, task("B", "A")]}

    def assert_valid(self, document):
        try:
            return row(document)
        except PlanError:
            self.fail("Valid bounded lineage should be inspectable")

    def test_opt_in_initial_hash_exact_and_unflagged_legacy_hash_unchanged(self):
        for limit in (None, "0", "1", "8"):
            document = self.root(limit)
            selected = document["tasks"][0]
            fields = {key: selected[key] for key in ("id", "goal", "criteria", "role", "inputs", "scope", "constraints")}
            fields.update(depends_on={}, assignment_id="job-A")
            if limit is not None:
                fields["repair_history"] = []
            expected = hashlib.sha256(json.dumps(["plan-definition-v1", "demo", fields], sort_keys=True,
                                                  ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
            self.assertEqual(self.assert_valid(document)["definition_revision"], expected)
            self.assertNotIn("repair_history", selected)

    def test_reserved_limit_and_history_shapes_fail_closed(self):
        for value in (None, "", "00", "01", "9", "-1", " 1", "1 ", 1, True):
            document = self.root()
            document["tasks"][0].pop("assignment_id")
            document["tasks"][0]["inputs"][_LIMIT] = value
            with self.subTest(value=value), self.assertRaises(PlanError):
                inspect_plan(document)
        source = synthetic_result(self.root("2"))
        first = expected_declaration(source)
        self.assertEqual(self.assert_valid(first)["stage"], "assigned")
        second = expected_declaration(synthetic_result(first))
        self.assert_valid(second)
        for change in (lambda t: t["inputs"].pop(_LIMIT), lambda t: t.update(repair_history=[]),
                       lambda t: t.update(repair_history={}), lambda t: t["inputs"].update({_LIMIT: "1"}),
                       lambda t: t.pop("result"), lambda t: t.pop("assignment_id"),
                       lambda t: t["repair_history"][0].update(extra=True),
                       lambda t: t["repair_history"][0].pop("from_tree"),
                       lambda t: t["repair_history"][0].update(from_input_revision="bad"),
                       lambda t: t["repair_history"][0].update(from_assignment_id="bad id"),
                       lambda t: t["repair_history"][0].update(from_artifact_sha256="1" * 64),
                       lambda t: t["repair_history"].reverse(),
                       lambda t: t.update(repair_history=[t["repair_history"][0]] * 2),
                       lambda t: t.update(assignment_id="wrong-last")):
            altered = deepcopy(second)
            change(altered["tasks"][0])
            with self.assertRaises(PlanError):
                inspect_plan(altered)
        # Individually deterministic second link, but disconnected from the first.
        disconnected = deepcopy(second)
        selected = disconnected["tasks"][0]
        last = selected["repair_history"][-1]
        last["from_assignment_id"] = "different-root"
        fake = {"id": "A", "result": {"assignment_id": last["from_assignment_id"],
                "input_revision": last["from_input_revision"], "artifact_sha256": last["from_artifact_sha256"], "tree": last["from_tree"]}}
        last["next_assignment_id"] = selected["assignment_id"] = manual.repair_id(disconnected, fake)
        with self.assertRaises(PlanError):
            inspect_plan(disconnected)

    def test_cap_and_historical_pin_changes_invalidate_result_and_dependent_definition(self):
        source = synthetic_result(self.root("2"))
        first = expected_declaration(source)
        self.assert_valid(first)
        current = synthetic_result(first, accepted=True)
        before_a, before_b = row(current), row(current, "B")
        self.assertEqual((before_a["stage"], before_b["stage"]), ("accepted", "ready"))
        for change in (lambda t: t["inputs"].update({_LIMIT: "3"}),
                       lambda t: t["repair_history"][0].update(from_definition_revision="1" * 64)):
            altered = deepcopy(current)
            change(altered["tasks"][0])
            self.assertEqual(row(altered)["result_status"], "stale")
            self.assertNotEqual(row(altered)["definition_revision"], before_a["definition_revision"])
            self.assertNotEqual(row(altered, "B")["definition_revision"], before_b["definition_revision"])
            self.assertIsNone(row(altered, "B")["input_revision"])

    def test_only_declared_attempt_increments_and_last_old_pins_reconstruct_exactly(self):
        source = synthetic_result(self.root("1"))
        revision = row(source)["input_revision"]
        context = declare_repair(source, "A", revision)
        self.assertEqual(context.current, expected_declaration(source))
        self.assertEqual(declare_repair(source, "A", revision), context)  # same old copy, same logical attempt
        self.assertEqual(reconstruct_repair(context.current, "A", context.current_row["input_revision"]), context)
        for change in (lambda t: t.pop("repair_history"),
                       lambda t: t["inputs"].update({_LIMIT: "2"}),
                       lambda t: t["repair_history"][0].update(from_definition_revision="1" * 64)):
            altered = deepcopy(context.current)
            change(altered["tasks"][0])
            with self.assertRaises(ValueError):
                reconstruct_repair(altered, "A", row(altered)["input_revision"])
        received = synthetic_result(deepcopy(context.current))
        with self.assertRaises(ValueError):
            declare_repair(received, "A", row(received)["input_revision"])
        zero = synthetic_result(self.root("0"))
        with self.assertRaises(ValueError):
            declare_repair(zero, "A", row(zero)["input_revision"])
        first_source = synthetic_result(self.root("2"))
        first = declare_repair(first_source, "A", row(first_source)["input_revision"])
        second_source = synthetic_result(deepcopy(first.current))
        second = declare_repair(second_source, "A", row(second_source)["input_revision"])
        self.assertEqual(second.current, expected_declaration(second_source))
        self.assertEqual(reconstruct_repair(second.current, "A", second.current_row["input_revision"]), second)


@unittest.skipUnless(changes.git_fixture.GIT, "Git is required for exact local repair lineage")
class RepairLineageCLITests(unittest.TestCase):
    def setUp(self):
        fixture = manual.ManualRepairTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.m, self.f = fixture, fixture.f

    def limit(self, value):
        self.f.a["inputs"][_LIMIT] = str(value)
        self.f.bind(verdict="failure")
        self.f.a["review"]["decision"] = "changes_requested"
        self.refresh()

    def refresh(self):
        self.m.flags = list(self.f.args())
        self.m.flags[self.m.flags.index("--assess-result")] = "--declare-repair"

    def call(self, *flags, code=0):
        rc, out, err = run_cli(*flags)
        self.assertEqual((rc, err), (code, ""), out)
        result = json.loads(out)
        self.assertEqual(result["authorization"], "not_evaluated")
        self.assertNotIn(str(self.f.evidence_dir), out)
        self.assertNotIn(str(self.f.repo.root), out)
        return result

    def checkpoint(self, report, source, reasons, used, limit):
        self.assertEqual(report["repair_budget"], budget(limit, used))
        current = json.loads(source.read_bytes())["tasks"][0]
        pins = current["result"]
        self.assertEqual(report["repair_checkpoint"], {"source_plan_sha256": sha(source.read_bytes()), "task": "A",
                         "definition_revision": pins["definition_revision"], "input_revision": pins["input_revision"],
                         "assignment_id": pins["assignment_id"], "artifact_sha256": pins["artifact_sha256"], "tree": pins["tree"],
                         "base_commit": self.f.base, "result_commit": self.f.result,
                         "policy_sha256": current["inputs"]["quality_policy"], "reasons": reasons})
        declaration = report["manual_repair"]
        self.assertEqual((declaration["status"], declaration["reason"], declaration["source_pin"]),
                         ("blocked", "repair_limit_exhausted", sha(source.read_bytes())))
        for field in ("assignment_id", "new_input_revision", "confirmation_sha256", "prospective_sha256", "output_sha256"):
            self.assertIsNone(declaration[field])
        self.assertIsNone(report["handoff"])
        self.assertFalse(self.m.output.exists())

    def test_limit_zero_final_negative_checkpoint_no_new_context_or_write(self):
        self.limit(0)
        before = self.m.source.read_bytes()
        reasons = ["mandatory_quality_rejected", "mandatory_ci_failed", "review_changes_requested"]
        self.checkpoint(self.m.preview(4), self.m.source, reasons, 0, 0)
        with (patch.object(manual_repair, "declare_repair", side_effect=AssertionError("new declaration at cap")),
              patch.object(manual_repair, "_project_handoff", side_effect=AssertionError("new handoff at cap")),
              patch.object(manual_repair, "publish_plan_bytes", side_effect=AssertionError("publication at cap"))):
            self.checkpoint(self.m.confirm("0" * 64, 4), self.m.source, reasons, 0, 0)
        self.assertEqual(self.m.source.read_bytes(), before)
        observed = self.call(*self.m.options(self.m.source, "--assess-result"), code=3)
        self.assertEqual(observed["repair_budget"], budget(0, 0))

    def test_exhaustion_not_claimed_on_unknown_evidence_bad_prerequisites_or_final_source_change(self):
        self.limit(0)
        self.f.ci["extra"] = "invalid"
        self.refresh()
        report = self.m.preview(4)
        self.assertEqual(report["manual_repair"]["reason"], "repair_prerequisites_unconfirmed")
        self.assertNotIn("repair_checkpoint", report)
        self.f.ci.pop("extra")
        self.refresh()
        original = manual_repair._negative

        def changed(checks, task_id, previous):
            value = original(checks, task_id, previous)
            replacement = self.m.source.with_name("replacement.json")
            replacement.write_bytes(self.m.source.read_bytes())
            replacement.replace(self.m.source)
            return value

        with patch.object(manual_repair, "_negative", side_effect=changed):
            report = self.m.preview(4)
        self.assertEqual(report["manual_repair"]["reason"], "repair_context_unconfirmed")
        self.assertNotIn("repair_checkpoint", report)
        self.f.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        self.f.bind()
        self.f.a.pop("review")
        self.f.ci = None
        self.f.entry["selected_files"] = changes.FILES[:1]
        self.refresh()
        report = self.m.preview(4)
        self.assertEqual(report["manual_repair"]["reason"], "confirmed_old_failure_required")
        self.assertNotIn("repair_checkpoint", report)
        self.assertEqual(report["repair_budget"], budget(0, 0))

    def declare_last(self):
        self.limit(1)
        old = json.loads(self.m.source.read_bytes())
        before = self.m.source.read_bytes()
        preview = self.m.preview()
        token = preview["manual_repair"]["confirmation_sha256"]
        self.assertEqual(preview["repair_budget"], budget(1, 0))
        self.assertEqual(self.m.preview()["manual_repair"]["confirmation_sha256"], token)
        self.m.confirm("0" * 64, 4)
        self.assertFalse(self.m.output.exists())
        declaration = self.m.confirm(token)
        self.assertEqual(declaration["repair_budget"], budget(1, 0))
        expected = expected_declaration(old)
        self.assertEqual(json.loads(self.m.output.read_bytes()), expected)
        self.assertEqual(self.m.source.read_bytes(), before)
        actual = subprocess.run([sys.executable, "-B", "-m", "project_controller",
                                 *map(str, self.m.options(self.m.output, "--repair-handoff"))],
                                capture_output=True, timeout=30, check=False)
        self.assertEqual((actual.returncode, actual.stderr), (0, b""))
        observed = json.loads(actual.stdout)
        self.assertEqual(observed["repair_budget"], budget(1, 1))
        self.assertEqual(observed["handoff"], declaration["handoff"])
        # Reopening an old source is not a new increment or a global limit.
        original_output = self.m.output
        self.m.output = self.f.evidence_dir / "alternate.json"
        again = self.m.preview()
        self.assertEqual(again["manual_repair"]["prospective_sha256"], declaration["manual_repair"]["prospective_sha256"])
        self.assertEqual(again["repair_budget"], budget(1, 0))
        self.m.output = original_output
        return expected

    def receive(self, declared, sources, *, verdict, name="received.json"):
        self.f.change(sources)
        self.f.plan = deepcopy(declared)
        self.f.a = self.f.plan["tasks"][0]
        self.f.bind(verdict=verdict)
        result = deepcopy(self.f.a["result"])
        self.f.entry["selected_files"] = changes.FILES[:]
        manifest, ci = self.f.evidence_dir / "manifest.json", self.f.evidence_dir / "ci.json"
        manifest.write_bytes(raw(self.f.manifest))
        ci.write_bytes(raw(self.f.ci))
        self.m.flags[self.m.flags.index("--required-quality-sha256") + 1] = sha(manifest.read_bytes())
        self.m.flags[self.m.flags.index("--reviewed-ci-sha256") + 1] = sha(ci.read_bytes())
        received = self.f.evidence_dir / name
        flags = self.m.result_flags(self.m.output, received)
        preview = self.call(*flags, "--result-preview")
        self.call(*flags, "--confirm-result", preview["manual_result"]["confirmation_sha256"])
        expected = deepcopy(declared)
        expected["tasks"][0]["result"] = result
        expected["tasks"][0].pop("review", None)
        self.assertEqual(json.loads(received.read_bytes()), expected)
        self.assertEqual(json.loads(self.m.output.read_bytes()), declared)
        return received

    def test_last_allowed_repair_can_receive_review_and_accept_without_increment(self):
        declared = self.declare_last()
        received = self.receive(declared, (gate.CLEAR, gate.CLEAR, gate.CLEAR), verdict="success")
        response, reviewed = self.f.evidence_dir / "response.json", self.f.evidence_dir / "reviewed.json"
        response.write_bytes(raw(received_response(self.f, received)))
        flags = [*self.m.options(received, "--record-review"), "--review-response", response, "--output-plan", reviewed]
        preview = self.call(*flags, "--review-preview")
        self.call(*flags, "--confirm-review", preview["manual_review"]["confirmation_sha256"], "--attest-review-source")
        after_review = json.loads(reviewed.read_bytes())
        self.assertEqual(after_review["tasks"][0]["repair_history"], declared["tasks"][0]["repair_history"])
        observed = self.call(*self.m.options(reviewed, "--assess-result"), code=4)
        self.assertEqual(observed["repair_budget"], budget(1, 1))
        accepted = self.f.evidence_dir / "accepted.json"
        preview = self.call(*self.m.options(reviewed, "--assess-result"), "--acceptance-preview", "--output-plan", accepted)
        self.call(*self.m.options(reviewed, "--accept-result"), "--confirm-acceptance",
                  preview["manual_acceptance"]["confirmation_sha256"], "--output-plan", accepted)
        result = json.loads(accepted.read_bytes())
        self.assertEqual(result["tasks"][0]["repair_history"], declared["tasks"][0]["repair_history"])
        self.assertEqual(row(result)["stage"], "accepted")
        observed = self.call(*self.m.options(accepted, "--assess-result"))
        self.assertEqual((observed["verdict"], observed["repair_budget"]), ("verified_for_scope", budget(1, 1)))
        self.m.flags = self.m.options(accepted, "--declare-repair")
        self.m.output = self.f.evidence_dir / "repair-after-accept.json"
        self.assertNotEqual(self.m.preview(4)["manual_repair"]["reason"], "repair_limit_exhausted")

    def test_second_negative_at_cap_checkpoint_exact_current_not_prior_pins(self):
        declared = self.declare_last()
        received = self.receive(declared, (gate.FORBIDDEN, gate.CLEAR, gate.CLEAR), verdict="failure")
        self.assertEqual(self.call(*self.m.options(received, "--assess-result"), code=3)["repair_budget"], budget(1, 1))
        self.m.flags = self.m.options(received, "--declare-repair")
        self.m.output = self.f.evidence_dir / "repair-2.json"
        before = received.read_bytes()
        self.checkpoint(self.m.preview(4), received, ["mandatory_quality_rejected", "mandatory_ci_failed"], 1, 1)
        self.assertEqual(received.read_bytes(), before)

    def roundtrip(self, *, limit=2, omitted=False):
        # Two actual manual declarations and receipts, three distinct commits.
        original = (gate.CLEAR, gate.FORBIDDEN * (33 if omitted else 1), gate.CLEAR)
        if omitted:
            self.f.change(original)
        self.f.entry["selected_files"] = changes.FILES[:]
        self.limit(limit)
        first = self.f.a["result"].copy()
        original_source = self.m.source
        self.m.declare()
        declared = json.loads(self.m.output.read_bytes())
        middle = self.receive(declared, (gate.FORBIDDEN, gate.CLEAR, gate.CLEAR), verdict="failure")
        middle_report = self.call(*self.m.options(middle, "--assess-result"), code=3)
        self.m.flags = self.m.options(middle, "--declare-repair")
        self.m.output = self.f.evidence_dir / "repair-2.json"
        self.m.declare()
        declared = json.loads(self.m.output.read_bytes())
        returned = self.receive(declared, original, verdict="failure", name="returned.json")
        last = json.loads(returned.read_bytes())["tasks"][0]["result"]
        self.assertEqual(last["tree"], first["tree"])
        self.assertNotEqual(last["artifact_sha256"], first["artifact_sha256"])
        self.assertNotEqual(last["input_revision"], first["input_revision"])
        self.assertNotEqual(last["assignment_id"], first["assignment_id"])
        self.assertNotEqual(middle_report["tree"], first["tree"])
        self.assertEqual(self.f.repo.git("rev-parse", self.f.result + "^{tree}"), first["tree"])
        self.assertNotEqual(original_source, returned)
        return returned, middle_report

    def assert_recurrence(self, progress):
        self.assertEqual(progress, {
            "status": "declared_tree_recurrence", "current_evidence": "mandatory_quality_rejected",
            "matching_entries": [1], "prior_evidence": "declared_lineage_only",
            "comparable_cause": "not_established", "model_quality": "not_evaluated",
            "progress": "not_established", "advice": "review_cause_before_repeating",
        })

    def test_returned_rejected_tree_is_declared_recurrence_not_proof_of_repeated_cause(self):
        returned, middle_report = self.roundtrip()
        progress = middle_report["repair_progress"]
        self.assertEqual((progress["status"], progress["matching_entries"], progress["progress"]),
                         ("no_matching_declared_tree", [], "not_established"))
        before = {p.name: p.read_bytes() for p in self.f.evidence_dir.iterdir()}
        options = self.m.options(returned, "--assess-result")
        observed = self.call(*options, code=3)
        self.assert_recurrence(observed["repair_progress"])
        self.assertEqual(observed["repair_budget"], budget(2, 2))
        reopened = subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, options)],
                                  capture_output=True, timeout=30, check=False)
        self.assertEqual((reopened.returncode, reopened.stderr), (3, b""))
        self.assertEqual(json.loads(reopened.stdout), observed)
        self.m.flags = self.m.options(returned, "--declare-repair")
        self.m.output = self.f.evidence_dir / "repair-3.json"
        stop = self.m.preview(4)
        self.assert_recurrence(stop["previous_result"]["repair_progress"])
        self.checkpoint(stop, returned, ["mandatory_quality_rejected", "mandatory_ci_failed"], 2, 2)
        self.assertEqual({p.name: p.read_bytes() for p in self.f.evidence_dir.iterdir()}, before)

    def test_recurrence_requires_exact_current_complete_local_negative(self):
        returned, _ = self.roundtrip()
        source = json.loads(returned.read_bytes())
        self.f.plan = deepcopy(source)
        self.f.a = self.f.plan["tasks"][0]
        self.f.a["goal"] = "Reword without changing the saved result"
        stale = self.f.report(code=3)
        self.assertEqual(stale["repair_progress"]["status"], "not_comparable")
        self.assertEqual(stale["repair_progress"]["matching_entries"], [])
        self.f.plan = deepcopy(source)
        self.f.a = self.f.plan["tasks"][0]
        self.f.entry["selected_files"] = changes.FILES[:2]
        partial = self.f.report(code=3)
        self.assertEqual(partial["repair_progress"]["status"], "not_comparable")
        self.assertEqual(partial["repair_progress"]["advice"], "not_evaluated")
        self.f.entry["selected_files"] = changes.FILES[:]
        self.f.entry["result_commit"] = "f" * 40
        missing = self.f.report(code=4)
        self.assertEqual(missing["repair_progress"]["status"], "not_comparable")
        self.f.entry["result_commit"] = self.f.result
        self.f.manifest["project"] = "foreign"
        foreign = self.f.report(code=4)
        self.assertNotIn("repair_progress", foreign)
        self.f.manifest["project"] = "demo"
        self.f.plan["project"] = "foreign"
        # A foreign plan cannot claim the exact same lineage IDs.
        flags = list(self.m.options(returned, "--assess-result"))
        altered = self.f.evidence_dir / "foreign.json"
        altered.write_bytes(raw(self.f.plan))
        flags[flags.index("--file") + 1] = altered
        flags[flags.index("--reviewed-plan-sha256") + 1] = sha(altered.read_bytes())
        self.assertNotIn("repair_progress", self.call(*flags, code=4))
        self.f.plan = deepcopy(source)
        self.f.plan["tasks"][0]["assignment_id"] = "foreign-assignment"
        altered.write_bytes(raw(self.f.plan))
        flags[flags.index("--reviewed-plan-sha256") + 1] = sha(altered.read_bytes())
        self.assertNotIn("repair_progress", self.call(*flags, code=4))

    def test_changed_policy_or_input_never_proves_old_cause_and_ci_only_is_not_code_failure(self):
        returned, _ = self.roundtrip()
        self.f.plan = json.loads(returned.read_bytes())
        self.f.a = self.f.plan["tasks"][0]
        # A new current, applicable result may share tree after a definition change.
        self.f.a["inputs"]["extra_input"] = "new-version"
        changed_policy = deepcopy(changes.POLICY)
        changed_policy["rule"]["id"] = "different-policy"
        content = raw(changed_policy)
        self.f.policy.write_bytes(content)
        self.f.a["inputs"]["quality_policy"] = sha(content)
        self.f.bind(verdict="failure")
        self.f.a.pop("review")
        report = self.f.report(code=3)
        self.assert_recurrence(report["repair_progress"])
        self.assertEqual(report["repair_budget"], budget(2, 2))
        # Same tree, different current rule: no local source violation. CI failure
        # or pending/unavailable CI cannot be classified as a repeated code error.
        changed_policy["rule"]["module"] = "other.module"
        content = raw(changed_policy)
        self.f.policy.write_bytes(content)
        self.f.a["inputs"]["quality_policy"] = sha(content)
        for verdict in ("failure", "pending"):
            with self.subTest(verdict=verdict):
                self.f.bind(verdict=verdict)
                self.f.a.pop("review")
                view = self.f.report(code=3 if verdict == "failure" else 4)
                progress = view["repair_progress"]
                self.assertEqual(progress["status"], "no_proven_current_violation")
                self.assertEqual(progress["matching_entries"], [])
                self.assertEqual(progress["model_quality"], "not_evaluated")
                self.assertEqual(progress["advice"], "not_evaluated")
        self.f.ci = None
        self.assertEqual(self.f.report(code=4)["repair_progress"]["advice"], "not_evaluated")

    def test_final_source_replacement_does_not_report_current_recurrence(self):
        returned, _ = self.roundtrip()
        self.m.flags = self.m.options(returned, "--declare-repair")
        self.m.output = self.f.evidence_dir / "repair-3.json"
        original = manual_repair._negative

        def changed(checks, task_id, previous):
            value = original(checks, task_id, previous)
            replacement = returned.with_name("replacement.json")
            replacement.write_bytes(returned.read_bytes())
            replacement.replace(returned)
            return value

        with patch.object(manual_repair, "_negative", side_effect=changed):
            view = self.m.preview(4)
        self.assertEqual(view["manual_repair"]["reason"], "repair_context_unconfirmed")
        self.assertNotIn("repair_progress", view["previous_result"])
        self.assertNotIn("repair_checkpoint", view)

    def test_recurrence_does_not_change_remaining_manual_declaration_and_reopen(self):
        returned, _ = self.roundtrip(limit=3)
        self.m.flags = self.m.options(returned, "--declare-repair")
        self.m.output = self.f.evidence_dir / "repair-3.json"
        old = returned.read_bytes()
        preview = self.m.preview()
        self.assert_recurrence(preview["previous_result"]["repair_progress"])
        self.assertEqual(preview["repair_budget"], budget(3, 2))
        token = preview["manual_repair"]["confirmation_sha256"]
        result = self.m.confirm(token)
        self.assertEqual(result["dispatch"], "not_observed")
        current = json.loads(self.m.output.read_bytes())
        self.assertEqual(current, expected_declaration(json.loads(old)))
        self.assertEqual(returned.read_bytes(), old)
        reopened = self.call(*self.m.options(self.m.output, "--repair-handoff"))
        self.assert_recurrence(reopened["previous_result"]["repair_progress"])
        self.assertEqual(reopened["previous_context"], "reconstructed")
        self.assertEqual(reopened["repair_budget"], budget(3, 3))
        self.assertEqual(reopened["handoff"], result["handoff"])
        self.assertNotIn("repair_progress", reopened["handoff"]["draft"])

    def test_omitted_findings_and_failed_reads_do_not_establish_recurrence(self):
        returned, _ = self.roundtrip(omitted=True)
        self.f.plan = json.loads(returned.read_bytes())
        self.f.a = self.f.plan["tasks"][0]
        result = self.f.report(code=3)
        self.assertGreater(result["files"][1]["omitted"], 0)
        self.assertEqual(result["repair_progress"]["status"], "not_comparable")
        self.assertEqual(result["repair_progress"]["matching_entries"], [])
        # Missing policy is an actual missing input; access denial is a targeted
        # local boundary simulation. Neither is evidence about an executor.
        policy = self.f.policy.read_bytes()
        self.f.policy.unlink()
        report = self.f.report(code=4)
        self.assertEqual(report["repair_progress"]["advice"], "not_evaluated")
        self.f.policy.write_bytes(policy)
        with (patch.object(changes.LocalGit, "blobs", side_effect=PermissionError("batch denied")) as batch,
              patch.object(changes.LocalGit, "blob", side_effect=PermissionError("single denied")) as single):
            report = self.f.report(code=3)  # independently known CI failure remains
        batch.assert_called_once()
        single.assert_called()
        self.assertTrue(all(item["verdict"] == "unverified" for item in report["files"]))
        self.assertEqual(report["repair_progress"]["status"], "not_comparable")
        self.assertEqual(report["repair_progress"]["model_quality"], "not_evaluated")

    @unittest.skipUnless(sys.implementation.name == "cpython", "Exact compiler is required")
    def test_compiler_mismatch_retains_import_rejection_but_not_recurrence_advice(self):
        from test_compiled_change_set import COMPILED_MODE, OTHER_TARGET, TARGET

        self.f.a["inputs"].update(quality_mode=COMPILED_MODE, quality_python=TARGET)
        returned, _ = self.roundtrip()
        self.f.plan = json.loads(returned.read_bytes())
        self.f.a = self.f.plan["tasks"][0]
        exact = self.f.report(code=3)
        self.assert_recurrence(exact["repair_progress"])
        self.f.a["inputs"]["quality_python"] = OTHER_TARGET
        self.f.bind(verdict="failure")
        self.f.a.pop("review")
        mismatch = self.f.report(code=3)
        self.assertEqual(mismatch["files"][1]["import_verdict"], "rejected")
        self.assertEqual(mismatch["files"][1]["compilation"]["status"], "unverified")
        self.assertEqual(mismatch["repair_progress"]["status"], "not_comparable")
        self.assertEqual(mismatch["repair_progress"]["advice"], "not_evaluated")
