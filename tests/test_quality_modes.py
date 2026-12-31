"""Plan validation must not need manifest decoding or a repository."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from test_plan_local import task

from project_controller import quality_manifest
from project_controller.task_plan import MANUAL_CRITERIA_REVIEW, PlanError, inspect_plan

ROOT = Path(__file__).resolve().parents[1]
REGULAR = "python_regular_change_set_v1"
COMPILED = "python_regular_compiled_change_set_v1"


class QualityModeTests(unittest.TestCase):
    def test_plan_authoring_preserves_the_original_mode_predicate(self):
        from project_controller.plan_authoring import is_change_set_mode

        self.assertIs(is_change_set_mode, quality_manifest.is_change_set_mode)

    def test_criteria_plan_in_clean_process_without_manifest(self):
        items = [task("A"), task("B")]
        for item, mode in zip(items, (REGULAR, COMPILED)):
            item["inputs"] = {"quality_mode": mode, MANUAL_CRITERIA_REVIEW: "all"}
        plan = {"schema_version": 1, "project": "demo", "tasks": items}
        script = """
import json, sys
sys.modules['project_controller.quality_manifest'] = None
from project_controller.task_plan import inspect_plan
print(json.dumps(inspect_plan(json.load(sys.stdin))))
"""
        result = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, input=json.dumps(plan),
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), inspect_plan(plan))

    def test_unknown_profile_cannot_enable_criteria_or_bypass_quality(self):
        item = task("A")
        item["inputs"] = {"quality_mode": "future_v1"}
        plan = {"schema_version": 1, "project": "demo", "tasks": [item]}
        self.assertEqual(inspect_plan(plan)["tasks"][0]["stage"], "ready")
        self.assertTrue(quality_manifest.requires_quality(item))
        item["inputs"][MANUAL_CRITERIA_REVIEW] = "all"
        with self.assertRaises(PlanError):
            inspect_plan(plan)

    def test_manifest_kind_stays_regular_even_for_compiled_profile(self):
        self.assertEqual(quality_manifest.CHANGE_SET_MODE, REGULAR)
        self.assertEqual(quality_manifest.COMPILED_CHANGE_SET_MODE, COMPILED)
        for mode in (REGULAR, COMPILED):
            self.assertTrue(quality_manifest.is_change_set_mode(mode))
        entry = {"kind": REGULAR, "policy": "policy.json", "result_commit": None, "selected_files": []}
        doc = {"schema_version": 2, "project": "demo", "tasks": {"A": entry}}
        decoded = quality_manifest.decode_change_manifest(json.dumps(doc).encode(), "demo")
        self.assertIsInstance(decoded["A"], quality_manifest.ChangeSetFiles)
        entry["kind"] = COMPILED
        with self.assertRaises(ValueError):
            quality_manifest.decode_change_manifest(json.dumps(doc).encode(), "demo")
