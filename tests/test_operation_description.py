"""Operation metadata is descriptive only, with distinct actual byte observations."""

import builtins
import hashlib
import os
import socket
import subprocess
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from examples import describe_operations as examples
from project_controller.operation_description import (
    MAX_OUTPUT_BYTES,
    OperationError,
    describe_operation,
    observe_supplied_bytes,
)
from project_controller.plan_authoring import TaskDefinition
from project_controller.quality_manifest import decode_quality_manifest
from project_controller.task_plan import (
    MAX_DEPTH,
    PlanError,
    decode_snapshot,
    inspect_plan,
)


class OperationDescriptionTests(unittest.TestCase):
    def setUp(self):
        self.code, self.render, self.report = examples.examples()

    def describe(self, draft, *, project=None, scope=None):
        return describe_operation(draft, selected_project=draft.project_id if project is None else project,
                                  allowed_paths=examples.scope_for(draft) if scope is None else scope)

    def observe(self, draft, path, data, *, project=None, scope=None):
        return observe_supplied_bytes(draft, selected_project=draft.project_id if project is None else project,
                                      allowed_paths=examples.scope_for(draft) if scope is None else scope,
                                      path=path, data=data)

    def test_three_examples_use_one_description_and_never_admit_or_execute(self):
        with (patch.object(builtins, "open", side_effect=AssertionError("file access")),
              patch.object(os, "open", side_effect=AssertionError("descriptor access")),
              patch.object(Path, "open", side_effect=AssertionError("path access")),
              patch.object(subprocess, "Popen", side_effect=AssertionError("execution")),
              patch.object(socket, "socket", side_effect=AssertionError("network"))):
            code, render, report = [self.describe(draft) for draft in (self.code, self.render, self.report)]
            self.observe(self.report, self.report.materials[0].path, examples.REPORT_INPUTS[0])
        self.assertEqual(code.contract.implementation, "local_implementation_present")
        self.assertEqual(code.draft.git, self.code.git)
        self.assertEqual(code.blockers, ())  # Complete declarations, not permission or successful execution.
        plan, manifest = examples.code_inputs(self.code.task)
        self.assertEqual(inspect_plan(decode_snapshot(plan))["tasks"][0]["id"], self.code.task.id)
        self.assertEqual(decode_quality_manifest(manifest, self.code.project_id), {self.code.task.id: None})
        for material, data in zip(self.code.materials, (plan, manifest)):
            observation = self.observe(self.code, material.path, data)
            self.assertEqual((observation.pin_status, observation.format_status), ("matched", "syntax_matches"))
        self.assertEqual(render.contract.implementation, "renderer_not_connected")
        self.assertIn("renderer_not_connected", render.blockers)
        self.assertIn("input_version_unknown", render.blockers)
        self.assertIn("material_rights_unconfirmed", render.blockers)
        self.assertIsNone(render.draft.git)
        self.assertEqual(report.contract.implementation, "not_implemented")
        self.assertIsNone(report.draft.git)
        self.assertEqual(report.draft.task.depends_on, ("A",))
        for description in (code, render, report):
            self.assertEqual(description.status, "description_only")
            self.assertEqual(description.authorization, "not_evaluated")
            self.assertEqual(description.actual_availability, "not_observed")
            self.assertFalse(description.execution_enabled)
            self.assertFalse(description.contract.automatic_retry)
            self.assertFalse(description.allows_paid_execution)
            self.assertIsNone(description.price_estimate)
            self.assertIsNone(description.actual_output)
            with self.assertRaises(ValueError):
                replace(description, execution_enabled=True)
        declared = replace(self.render, materials=tuple(replace(item, sha256="a"*64, size_bytes=1, rights="declared_allowed")
                                                         for item in self.render.materials))
        self.assertEqual(self.describe(declared).blockers, ("renderer_not_connected",))
    def test_unknown_version_incompatible_kind_and_fake_git_rejected(self):
        for draft in (replace(self.code, version=2), replace(self.code, version=True),
                      replace(self.code, operation="unknown"), replace(self.code, git=None),
                      replace(self.render, git=self.code.git), replace(self.report, git=self.code.git),
                      replace(self.code, git=replace(self.code.git, result_tree="not-a-tree")),
                      replace(self.code, materials=self.report.materials),
                      replace(self.report, materials=self.report.materials[:1]),
                      replace(self.render, output=replace(self.render.output, format="text/plain"))):
            with self.subTest(draft=draft.operation, version=draft.version), self.assertRaises(OperationError):
                self.describe(draft)

    def test_unknown_task_input_version_is_visible_in_all_three_descriptions(self):
        for original in (self.code, self.render, self.report):
            with self.subTest(operation=original.operation):
                draft = replace(original, task=replace(original.task, inputs=original.task.inputs + (("additional_source_version", None),)))
                previous = self.describe(original)
                report = self.describe(draft)
                self.assertEqual(set(report.blockers), set(previous.blockers) | {"task_input_version_unknown"})
                self.assertEqual(report.authorization, "not_evaluated")
                self.assertFalse(report.execution_enabled)
                resolved = replace(draft, task=replace(draft.task, inputs=original.task.inputs + (("additional_source_version", "v1"),)))
                self.assertEqual(self.describe(resolved).blockers, previous.blockers)
        plan = {"schema_version": 1, "project": self.code.project_id, "tasks": [
            replace(self.code.task, inputs=self.code.task.inputs + (("additional_source_version", None),)).document()]}
        row = inspect_plan(plan)["tasks"][0]
        self.assertIn("unknown_input", [issue["code"] for issue in row["issues"]])
        self.assertIsNone(row["input_revision"])

    def test_non_code_cannot_hide_git_pins_in_task_inputs(self):
        for name in ("quality_base_commit", "review_base_commit", "review_result_commit"):
            with self.subTest(name=name), self.assertRaises(OperationError):
                self.describe(replace(self.render, task=replace(self.render.task, inputs=((name, "a"*40),))))

    def test_project_scope_and_duplicate_paths_rejected_before_observation(self):
        material = self.report.materials[0]
        for path in ("../secret.txt", "/etc/passwd", "C:/outside.txt", "nested/../outside.txt", "x\\y.txt",
                     ".git/config", "keys/token.json", "folder/NUL.txt", "folder/file. "):
            bad = replace(self.report, materials=(replace(material, path=path), self.report.materials[1]))
            with self.subTest(path=path), self.assertRaises(OperationError):
                self.describe(bad)
        with self.assertRaises(OperationError):
            self.describe(self.report, project="another-project")
        with self.assertRaises(OperationError):
            self.describe(replace(self.code, git=replace(self.code.git, project_id="another-project")))
        with self.assertRaises(OperationError):
            self.describe(replace(self.report, materials=(replace(material, project_id="another-project"), self.report.materials[1])))
        with self.assertRaises(OperationError):
            self.describe(replace(self.report, output=replace(self.report.output, project_id="another-project")))
        with self.assertRaises(OperationError):
            self.describe(self.report, scope=(self.report.output.path,))
        with self.assertRaises(OperationError):
            self.describe(replace(self.report, materials=(material, replace(material, path=material.path.upper()))))
        with self.assertRaises(OperationError):
            self.observe(self.report, "outside.txt", b"anything")
        # Same labels in a different project cannot reuse observations.
        copy = replace(self.report, project_id="another-project")
        with self.assertRaises(OperationError):
            self.describe(copy)

    def test_known_limits_and_pin_shape_fail_closed(self):
        material = self.report.materials[0]
        for draft in (replace(self.report, materials=(replace(material, sha256="bad"), self.report.materials[1])),
                      replace(self.report, materials=(replace(material, size_bytes=True), self.report.materials[1])),
                      replace(self.report, materials=(replace(material, size_bytes=10**9), self.report.materials[1])),
                      replace(self.report, output=replace(self.report.output, max_bytes=0)),
                      replace(self.report, output=replace(self.report.output, max_bytes=MAX_OUTPUT_BYTES+1)),
                      replace(self.report, deadline_seconds=-1), replace(self.report, memory_limit_bytes=True)):
            with self.subTest(draft=draft), self.assertRaises(OperationError):
                self.describe(draft)
        incomplete = replace(self.report, materials=(replace(material, sha256=None), self.report.materials[1]))
        self.assertIn("input_version_unknown", self.describe(incomplete).blockers)
        code_with_stale_task_pin = replace(self.code, task=replace(self.code.task, inputs=(("review_base_commit", "e"*40),)))
        with self.assertRaises(OperationError):
            self.describe(code_with_stale_task_pin)

    def test_exact_bytes_and_same_name_damage_never_self_attest(self):
        material = self.report.materials[0]
        data = examples.REPORT_INPUTS[0]
        seen = self.observe(self.report, material.path, data)
        self.assertEqual((seen.size_bytes, seen.sha256), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertEqual((seen.pin_status, seen.format_status), ("matched", "syntax_matches"))
        damaged = self.observe(self.report, material.path, b"x" * len(data))
        self.assertEqual(damaged.pin_status, "mismatch")
        self.assertNotEqual(seen.sha256, damaged.sha256)
        wrong_size = replace(self.report, materials=(replace(material, size_bytes=len(data)+1), self.report.materials[1]))
        self.assertEqual(self.observe(wrong_size, material.path, data).pin_status, "mismatch")
        no_pin = replace(self.report, materials=(replace(material, sha256=None), self.report.materials[1]))
        self.assertEqual(self.observe(no_pin, material.path, data).pin_status, "not_fully_pinned")
        self.assertEqual(self.observe(self.report, material.path, b"\xff\x00").format_status, "syntax_mismatch")
        self.assertEqual(seen.origin, "caller_supplied_bytes")
        self.assertEqual(seen.acceptance, "not_evaluated")

    def test_expected_vs_observed_output_and_bounded_format_check(self):
        observed = self.observe(self.code, self.code.output.path, b'{"status":"clear"}')
        self.assertEqual(observed.format_status, "syntax_matches")
        self.assertEqual(observed.pin_status, "not_fully_pinned")
        self.assertEqual(observed.acceptance, "not_evaluated")
        self.assertIsNone(self.describe(self.code).actual_output)
        for invalid in (b'{"v":1,"v":2}', b'{"v":NaN}', (b"[" * (MAX_DEPTH + 1) + b"0" + b"]" * (MAX_DEPTH + 1)), b'\xff'):
            self.assertEqual(self.observe(self.code, self.code.output.path, invalid).format_status, "syntax_mismatch")
        boundary = b"[" * MAX_DEPTH + b"0" + b"]" * MAX_DEPTH
        self.assertEqual(self.observe(self.code, self.code.output.path, boundary).format_status, "syntax_matches")
        png = self.observe(self.render, self.render.output.path, b'\x89PNG\r\n\x1a\n')
        self.assertEqual(png.format_status, "not_checked")
        self.assertIsNone(png.observed_format)
        self.assertEqual(png.acceptance, "not_evaluated")
        self.assertEqual(self.observe(self.report, self.report.output.path, b"a" * self.report.output.max_bytes).size_bytes,
                         self.report.output.max_bytes)
        with self.assertRaises(OperationError):
            self.observe(self.report, self.report.output.path, b"a" * (self.report.output.max_bytes+1))

    def test_existing_task_snapshot_contract_unchanged(self):
        task = TaskDefinition("A", "Check code", "reviewer", ("Read actual observations",), ("pkg/core.py",))
        valid = {"schema_version": 1, "project": "fixture", "tasks": [task.document()]}
        before = inspect_plan(valid)
        self.describe(self.code)
        self.assertEqual(inspect_plan(valid), before)
        with self.assertRaises(PlanError):
            inspect_plan({**valid, "tasks": [{**task.document(), "operation": asdict(self.describe(self.code).draft)}]})


if __name__ == "__main__":
    unittest.main()
