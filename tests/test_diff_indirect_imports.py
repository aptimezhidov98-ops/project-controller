"""Public CLI checks for bounded static chains in an exact local Git tree."""

import json
import unittest

import test_diff_assessment as assessment
import test_diff_coverage as inventory
import test_gate_local as gate
from test_quality_python import FILE

IMPORTS_BRIDGE = b"from .bridge import value\n"
BRIDGE = "pkg/bridge.py"
FORBIDDEN = b"import pkg.ui\nvalue = 1\n"


@unittest.skipUnless(inventory.GIT, "Git is required for local import assessment")
class DiffIndirectImportsTests(unittest.TestCase):
    def setUp(self):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.repo = fixture.repo

    def change(self, entries, *, source=IMPORTS_BRIDGE):
        self.repo.put(FILE, gate.ORIGINAL)
        self.repo.put("pkg/__init__.py", b"")
        for path, data in entries.items():
            self.repo.put(path, data)
        self.fixture.base = self.repo.commit()
        self.repo.put(FILE, source)
        result = self.repo.commit()
        flags = self.fixture.pin(self.fixture.evidence(result, FILE, source))
        return result, flags

    def invoke(self, result, flags, expected_code):
        run = self.repo.call(self.fixture.base, result, *flags, "--assess-change", "--follow-local-imports")
        self.assertEqual((run.returncode, run.stderr), (expected_code, b""))
        content = json.loads(run.stdout)
        self.assertEqual((content["acceptance"], content["authorization"]), ("not_evaluated", "not_evaluated"))
        return content

    def test_exact_indirect_dependency_blocks_but_legacy_mode_stays_clean(self):
        result, flags = self.change({BRIDGE: FORBIDDEN})
        self.assertEqual(self.fixture.assess(result, 0, *flags)["assessment"]["status"], "verified_for_scope")
        # Worktree bytes are deliberately different from the pinned result tree.
        self.repo.put(BRIDGE, b"value = 0\n")
        content = self.invoke(result, flags, 3)
        row, = content["changes"]
        self.assertEqual(row["reason"], "forbidden_indirect_import")
        self.assertEqual(row["indirect_imports"]["chain"], [
            {"file": FILE, "line": 1, "module": "pkg.bridge"},
            {"file": BRIDGE, "line": 1, "module": "pkg.ui"},
        ])
        self.assertIsNone(content["assessment"]["repair_draft"])

    def test_clean_cycle_terminates_and_other_package_is_out_of_scope(self):
        result, flags = self.change({BRIDGE: b"import pkg.logic\nimport other\nvalue = 1\n"})
        row, = self.invoke(result, flags, 0)["changes"]
        self.assertEqual(row["indirect_imports"]["status"], "clear_for_scope")

    def test_ambiguity_and_missing_locals_trigger_recheck(self):
        result, flags = self.change({BRIDGE: FORBIDDEN, "pkg/bridge/__init__.py": b"value = 1\n"})
        row, = self.invoke(result, flags, 4)["changes"]
        self.assertEqual(row["indirect_imports"]["status"], "unverified")
        self.assertFalse(row["indirect_imports"]["chain"])
        result, flags = self.change({}, source=b"import pkg.missing\n")
        row, = self.invoke(result, flags, 4)["changes"]
        self.assertEqual(row["indirect_imports"]["status"], "unverified")

    def test_proven_branch_wins_over_unknown_earlier_sibling(self):
        result, flags = self.change({BRIDGE: FORBIDDEN}, source=b"import pkg.unknown_mod\nimport pkg.bridge\n")
        row, = self.invoke(result, flags, 3)["changes"]
        self.assertTrue(row["indirect_imports"]["issues"])
        self.assertEqual(row["indirect_imports"]["chain"][0]["line"], 2)

    def test_new_result_tree_requires_updated_review_even_when_start_byte_does_not_change(self):
        result, flags = self.change({BRIDGE: FORBIDDEN})
        self.invoke(result, flags, 3)
        self.repo.put(BRIDGE, gate.CLEAR)
        newer = self.repo.commit()
        document = self.invoke(newer, flags, 4)
        self.assertTrue(all(row["coverage"] == "unverified" for row in document["changes"]))

    def test_package_attribute_edge_is_not_guessed(self):
        result, flags = self.change({BRIDGE: FORBIDDEN}, source=b"from pkg import bridge\n")
        row, = self.invoke(result, flags, 4)["changes"]
        self.assertEqual(row["indirect_imports"]["status"], "unverified")
        self.assertFalse(row["indirect_imports"]["chain"])

    def test_package_initializer_is_examined_without_executing_it(self):
        result, flags = self.change({"pkg/__init__.py": b"import pkg.ui\nraise RuntimeError('never run')\n",
                                     BRIDGE: b"value = 1\n"})
        row, = self.invoke(result, flags, 3)["changes"]
        self.assertEqual(row["indirect_imports"]["chain"][-1],
                         {"file": "pkg/__init__.py", "line": 1, "module": "pkg.ui"})

    def test_dynamic_expression_and_traversal_budget_are_not_reported_clean(self):
        result, flags = self.change({BRIDGE: b"__import__('pkg.ui')\nvalue = 1\n"})
        row, = self.invoke(result, flags, 4)["changes"]
        self.assertIn("dynamic_import_unresolved", row["indirect_imports"]["issues"])

        entries = {f"pkg/layer{i}.py": f"import pkg.layer{i + 1}\n".encode() for i in range(20)}
        entries["pkg/layer20.py"] = FORBIDDEN
        result, flags = self.change(entries, source=b"import pkg.layer0\n")
        row, = self.invoke(result, flags, 4)["changes"]
        self.assertIn("local_import_limit", row["indirect_imports"]["issues"])

    def test_follow_requires_aggregate_mode(self):
        result, flags = self.change({BRIDGE: FORBIDDEN})
        run = self.repo.call(self.fixture.base, result, *flags, "--follow-local-imports")
        self.assertEqual((run.returncode, run.stdout), (2, b""))
