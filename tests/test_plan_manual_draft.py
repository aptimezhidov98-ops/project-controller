"""Plan draft copies only one ready task from one bounded local snapshot."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli, task

from project_controller import plan as planner


def fixture():
    first = task("A")
    first.update(goal="Проверить контракт", inputs={"dependency": "DO-NOT-COPY-INPUT"})
    secondary = task("B", "A")
    secondary.update(goal="DO-NOT-COPY-OTHER")
    return {"schema_version": 1, "project": "demo", "tasks": [first, secondary]}


class PlanManualDraftTests(unittest.TestCase):
    def invoke(self, document, *flags):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            payload = document if isinstance(document, bytes) else json.dumps(document).encode()
            path.write_bytes(payload)
            before = path.stat().st_mtime_ns
            result = run_cli("plan", "--file", path, *flags)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (payload, before))
            return result

    def rows(self, document):
        code, out, err = self.invoke(document)
        self.assertEqual((code, err), (0, ""))
        return {row["id"]: row for row in json.loads(out)["tasks"]}

    def draft(self, document, task_id="A", revision=None, code=0):
        if revision is None:
            revision = self.rows(document)[task_id]["input_revision"] or "0" * 64
        status, out, err = self.invoke(document, "--draft-task", task_id, "--input-revision", revision)
        self.assertEqual((status, err), (code, ""))
        return json.loads(out), out

    def test_exact_ready_draft_copies_only_selected_fields_from_one_read(self):
        document = fixture()
        revision = self.rows(document)["A"]["input_revision"]
        denied = AssertionError("manual draft must not perform an external or write operation")
        with (
            patch.object(planner, "read_snapshot", wraps=planner.read_snapshot) as read,
            patch.object(planner, "inspect_plan", wraps=planner.inspect_plan) as inspect,
            patch("socket.socket.connect", side_effect=denied),
            patch("subprocess.Popen", side_effect=denied),
            patch("os.replace", side_effect=denied),
        ):
            report, out = self.draft(document, revision=revision)
        read.assert_called_once()
        inspect.assert_called_once()
        first = document["tasks"][0]
        self.assertEqual(report, {
            "schema_version": 1, "status": "prepared", "task": "A", "authorization": "not_evaluated",
            "reason": "local_plan_for_manual_copy", "draft": {
                "project": "demo", **{key: first[key] for key in ("id", "role", "goal", "criteria", "scope",
                                                                 "constraints")}, "input_revision": revision,
            },
        })
        self.assertNotIn("DO-NOT-COPY", out)

    def test_public_builder_has_the_same_exact_ordinary_cli_contract(self):
        from project_controller.manual_draft import compact_json, prepare_manual_draft
        from project_controller.task_plan import inspect_plan
        document = fixture()
        document["tasks"][0]["inputs"]["quality_policy"] = "declared-only"
        inspected = inspect_plan(document)
        revision = inspected["tasks"][0]["input_revision"]
        value = prepare_manual_draft(document, inspected, "A", revision)
        cli, stdout = self.draft(document, revision=revision)
        self.assertEqual(value, cli)
        self.assertEqual(compact_json(value) + "\n", stdout)
        self.assertEqual(value["authorization"], "not_evaluated")
        self.assertEqual(value["status"], "prepared")

    def test_not_ready_or_unmatched_identity_returns_no_copy(self):
        document = fixture()
        for task_id, revision, reason in (
            ("Z", "0" * 64, "task_not_found"),
            ("A", "0" * 64, "input_revision_mismatch"),
            ("B", "0" * 64, "dependency_unaccepted"),
        ):
            with self.subTest(task=task_id):
                result, out = self.draft(document, task_id, revision, code=4)
                self.assertEqual((result["status"], result["reason"], result["draft"]),
                                 ("not_prepared", reason, None))
                self.assertNotIn("DO-NOT-COPY", out)
        first = document["tasks"][0]
        first["inputs"]["dependency"] = None
        self.assertEqual(self.draft(document, code=4)[0]["reason"], "unknown_input")
        first["inputs"]["dependency"] = "bound"
        first["assignment_id"] = "job-a"
        self.assertEqual(self.draft(document, code=4)[0]["reason"], "dispatch_unconfirmed")
        row = self.rows(document)["A"]
        pins = {"input_revision": row["input_revision"], "assignment_id": "job-a",
                "artifact_sha256": "a" * 64, "tree": "b" * 40}
        first["result"] = {**pins, "definition_revision": row["definition_revision"], "author": "builder"}
        self.assertEqual(self.draft(document, code=4)[0]["reason"], "acceptance_unconfirmed")
        for decision, reason in (("reviewed", "acceptance_unconfirmed"),
                                 ("changes_requested", "changes_requested"), ("accepted", "accepted_in_plan")):
            first["review"] = {**pins, "reviewer": "reviewer", "decision": decision}
            self.assertEqual(self.draft(document, code=4)[0]["reason"], reason)
        dependent, out = self.draft(document, task_id="B")
        self.assertEqual(dependent["draft"]["id"], "B")
        self.assertNotIn("builder", out)
        self.assertNotIn(pins["artifact_sha256"], out)
        first["goal"] += " changed"
        self.assertEqual(self.draft(document, code=4)[0]["reason"], "stale_result")

    def test_unsafe_content_is_never_copied(self):
        for text in ("bad\nline", "hidden\u202edirection", "surrogate\ud800", "tab\tinside"):
            with self.subTest(text=repr(text)):
                document = fixture()
                document["tasks"][0]["constraints"] = [text]
                report, out = self.draft(document, code=4)
                self.assertEqual((report["reason"], report["draft"]), ("unsafe_copy_content", None))
                self.assertNotIn("DO-NOT-COPY", out)

    def test_same_task_in_another_project_or_revised_scope_requires_a_new_pin(self):
        source = fixture()
        other = fixture() | {"project": "other"}
        revision = self.rows(source)["A"]["input_revision"]
        foreign_revision = self.rows(other)["A"]["input_revision"]
        self.assertNotEqual(revision, foreign_revision)
        for document, old_pin in ((other, revision), (source, foreign_revision)):
            report, _ = self.draft(document, revision=old_pin, code=4)
            self.assertEqual((report["status"], report["reason"], report["draft"], report["authorization"]),
                             ("not_prepared", "input_revision_mismatch", None, "not_evaluated"))

        updated = fixture()
        updated["tasks"][0]["scope"] = ["src/only.py"]
        updated["tasks"][0]["constraints"] = ["Do not edit other files."]
        refused, text = self.draft(updated, revision=revision, code=4)
        self.assertEqual((refused["reason"], refused["draft"]), ("input_revision_mismatch", None))
        self.assertNotIn("src/only.py", text)
        current_pin = self.rows(updated)["A"]["input_revision"]
        self.assertNotEqual(revision, current_pin)
        ready, _ = self.draft(updated, revision=current_pin)
        self.assertEqual((ready["status"], ready["authorization"]), ("prepared", "not_evaluated"))
        self.assertEqual({key: ready["draft"][key] for key in ("project", "id", "input_revision", "scope",
                                                              "constraints")},
                         {"project": "demo", "id": "A", "input_revision": current_pin,
                          "scope": ["src/only.py"], "constraints": ["Do not edit other files."]})

    def test_actual_serialized_draft_has_an_inclusive_8192_byte_boundary(self):
        document = fixture()
        first = document["tasks"][0]
        first["goal"] = "x"
        first["criteria"] = ["x" * 480] * 16
        probe = {"project": "demo", **{k: first[k] for k in ("id", "role", "goal", "criteria", "scope", "constraints")},
                 "input_revision": "a" * 64}
        size = len(json.dumps(probe, separators=(",", ":")).encode())
        first["goal"] += "x" * (8192 - size)
        report, out = self.draft(document)
        self.assertEqual(len(json.dumps(report["draft"], separators=(",", ":")).encode()), 8192)
        self.assertIn(json.dumps(report["draft"], separators=(",", ":")), out)
        first["goal"] += "x"
        self.assertEqual(self.draft(document, code=4)[0]["reason"], "draft_too_large")

    def test_invalid_args_leave_plan_unread_and_malformed_plan_keeps_error(self):
        rev = "c" * 64
        with patch.object(planner, "read_snapshot", side_effect=AssertionError("invalid options must not read")):
            for flags in (
                ("--draft-task", "A"), ("--input-revision", rev),
                ("--draft-task", "A", "--input-revision", rev, "--coordination"),
                ("--draft-task", "A", "--draft-task", "A", "--input-revision", rev),
                ("--draft-task", "A", "--input-revision", rev, "--input-revision", rev),
                ("--draft-task", "invalid id", "--input-revision", rev),
                ("--draft-task", "A", "--input-revision", "short"),
            ):
                with self.subTest(flags=flags):
                    code, out, err = self.invoke(fixture(), *flags)
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn("Invalid plan arguments", err)
        code, out, err = self.invoke(b"{", "--draft-task", "A", "--input-revision", rev)
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
