"""Python naming rules are independent of path access policy."""

import unittest

from project_controller import (
    diff_test_loss,
    python_paths,
    quality,
    quality_report,
    source_paths,
)


class PythonPathTests(unittest.TestCase):
    def test_existing_exports(self):
        for module in (quality_report, quality):
            self.assertIs(module.is_source_label, python_paths.is_source_label)
            self.assertIs(module.is_module_component, python_paths.is_module_component)
            self.assertEqual(module.MAX_LABEL_CHARS, 160)
        for module in (source_paths, diff_test_loss):
            self.assertIs(module.is_test_path, python_paths.is_test_path)

    def test_suffix_does_not_imply_valid_label(self):
        for name in ("a" * 157 + ".py", "pkg/App.py", "pkg/app.py"):
            self.assertTrue(python_paths.is_source_label(name))
        for name in ("a" * 158 + ".py", "class.py", "имя.py", "my-app.py", "pkg//x.py"):
            self.assertTrue(python_paths.has_python_suffix(name))
            self.assertFalse(python_paths.is_source_label(name))
        for name in ("app.PY", "app.ts"):
            self.assertFalse(python_paths.has_python_suffix(name))
            self.assertFalse(python_paths.is_source_label(name))
        self.assertFalse(python_paths.is_source_label(None))

    def test_test_names_and_sensitive_paths(self):
        self.assertTrue(python_paths.is_test_path("tests/unit/test_app.py"))
        for path in ("test_app.py", "tests/test_app.ts", "Tests/test_app.py", "tests/app.py"):
            self.assertFalse(python_paths.is_test_path(path))
        self.assertTrue(python_paths.is_source_label("pkg/SECRET.py"))
        self.assertFalse(source_paths.permitted_source_path("pkg/SECRET.py"))
        self.assertFalse(source_paths.permitted_manifest_path("pkg/secret.ts"))
