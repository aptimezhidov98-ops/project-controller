"""One direct import boundary of the real recommendation module, not a dependency-graph audit."""

import unittest
from pathlib import Path

from project_controller.python_imports import CONTEXT_MAX_TOKENS, collect_imports

_LABEL = "project_controller/recommendation.py"
_GUI_MODULES = (
    "_tkinter",
    "tkinter",
    "project_controller.beginner_screen",
    "project_controller.codex_probe_dialog",
    "project_controller.practice_launcher",
    "project_controller.project_plan_editor",
    "project_controller.project_resources",
    "project_controller.project_task_panel",
    "project_controller.project_workspace",
    "project_controller.workspace_presentation",
    "project_controller.workspace_screen",
)


class RecommendationBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.source = (Path(__file__).resolve().parents[1] / _LABEL).read_bytes()

    def assert_direct_gui_boundary(self, source):
        # Use the existing context parser budget on this one full source file.
        # An incomplete observation is not a successful boundary check.
        imports, issues = collect_imports(source, _LABEL, max_tokens=CONTEXT_MAX_TOKENS)
        self.assertEqual(issues, set(), f"Incomplete direct import observation: {_LABEL}")
        violations = []
        for ref in imports:
            targets = (ref.module, *(f"{ref.module}.{member}" for member in ref.members))
            for target in targets:
                if any(target == module or target.startswith(module + ".") for module in _GUI_MODULES):
                    violations.append((ref.line, target))
                elif target == "project_controller.*":
                    violations.append((ref.line, target))
        self.assertFalse(violations, f"direct GUI dependency in {_LABEL}: {violations}")

    def test_real_recommendation_has_no_direct_import_of_known_gui_modules(self):
        self.assert_direct_gui_boundary(self.source)

    def test_negative_control_detects_literal_gui_imports_without_executing_them(self):
        for statement, module in (
                (b"import tkinter as tk\n", "tkinter"),
                (b"from . import project_resources\n", "project_controller.project_resources"),
                (b"from project_controller.project_workspace import ProjectWorkspace\n", "project_controller.project_workspace"),
                (b"def preview():\n    from .workspace_presentation import hint_button\n", "project_controller.workspace_presentation")):
            with self.subTest(module=module):
                with self.assertRaisesRegex(AssertionError, "direct GUI dependency") as error:
                    self.assert_direct_gui_boundary(self.source + b"\n" + statement)
                self.assertIn(module, str(error.exception))
