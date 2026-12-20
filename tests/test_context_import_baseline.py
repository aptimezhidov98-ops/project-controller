"""Offline baseline for locating static references, not proving calls or test coverage."""

import unittest

import test_diff_coverage as inventory

from project_controller.git_change_inventory import LocalGit
from project_controller.python_imports import collect_imports
from project_controller.quality import MAX_SOURCE_BYTES


@unittest.skipUnless(inventory.GIT, "Git is required for exact local evidence")
class ContextImportBaselineTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture

    def imports(self, repository, tree, module):
        match = repository.python_module(tree, module)
        self.assertIsNotNone(match)
        path, oid = match
        return collect_imports(repository.blob(oid, MAX_SOURCE_BYTES), path)

    def test_exact_changed_symbol_and_static_imports_are_distinct_evidence(self):
        files = {
            "pkg/__init__.py": b"",
            "pkg/api.py": b"def parse(value):\n    return value\n",
            "pkg/consumer.py": b"from pkg.api import parse as parse_config\n"
                               b"def consume(item):\n    return parse_config(item)\n",
            "tests/test_consumer.py": b"from pkg.api import parse as check\n"
                                     b"def test_consumer():\n    assert check('demo') == 'demo'\n",
            "tests/test_decoy.py": b"from pkg.decoy import parse\n"
                                  b"def test_decoy():\n    assert parse('demo') == 'demo'\n",
            "pkg/decoy.py": b"def parse(value):\n    return value\n",
            "pkg/dynamic.py": b"from importlib import import_module\n"
                              b"def consume(value):\n    return getattr(import_module('pkg.api'), 'parse')(value)\n",
            "pkg/indirect.py": b"from pkg.consumer import consume\n",
        }
        for path, data in files.items():
            self.repo.put(path, data)
        base = self.repo.commit()
        self.repo.put("pkg/api.py", b"def parse(value):\n    return value.strip()\n")
        result = self.repo.commit()

        self.repo.put("tests/test_consumer.py", b"from pkg.decoy import parse\n")
        run = self.repo.call(base, result, "--format", "context")
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        text = run.stdout.decode()
        self.assertIn(f"Result: {result}", text)
        self.assertIn('"parse" (modified;', text)
        self.assertIn("callers and coverage are not included", text)
        self.assertNotIn("tests/test_consumer.py", text)

        repository = LocalGit(str(self.repo.root))
        tree = repository.tree(result)
        for module in ("pkg.consumer", "tests.test_consumer"):
            with self.subTest(module=module):
                refs, issues = self.imports(repository, tree, module)
                self.assertEqual(issues, set())
                self.assertEqual([(ref.module, ref.members, ref.line) for ref in refs],
                                 [("pkg.api", ("parse",), 1)])

        decoy, _ = self.imports(repository, tree, "tests.test_decoy")
        self.assertEqual([(ref.module, ref.members) for ref in decoy], [("pkg.decoy", ("parse",))])
        indirect, _ = self.imports(repository, tree, "pkg.indirect")
        self.assertEqual([(ref.module, ref.members) for ref in indirect], [("pkg.consumer", ("consume",))])
        _, dynamic_issues = self.imports(repository, tree, "pkg.dynamic")
        self.assertIn("dynamic_import_unresolved", dynamic_issues)
