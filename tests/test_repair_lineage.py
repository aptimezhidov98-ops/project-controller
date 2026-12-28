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

    def receive(self, declared, sources, *, verdict):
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
        received = self.f.evidence_dir / "received.json"
        flags = self.m.result_flags(self.m.output, received)
        preview = self.call(*flags, "--result-preview")
        self.call(*flags, "--confirm-result", preview["manual_result"]["confirmation_sha256"])
        expected = deepcopy(declared)
        expected["tasks"][0]["result"] = result
        expected["tasks"][0].pop("review")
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
