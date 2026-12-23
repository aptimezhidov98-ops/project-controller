"""Public offline checks for direct calls in defaults of module-level definitions."""

import json
import unittest

import test_diff_assessment as assessment
import test_diff_coverage as inventory
import test_gate_local as gate
from test_quality_python import FILE

PATH = "pkg/module.py"
FLAG = "--compare-default-calls"


@unittest.skipUnless(inventory.GIT, "Git is required for local default comparison")
class DiffDefaultCallTests(unittest.TestCase):
    def setUp(self):
        self.repo = inventory.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)

    def test_pins_roles_alignment_and_private_arguments(self):
        self.repo.put(PATH, b'def banner(head, /, keep, label=None): pass\n')
        base = self.repo.commit()
        self.repo.put(PATH, b'''def banner(head, /, keep,
           label=make_label("private-argument")): pass
async def prompt(x=select(), /, *, required,
                 label=outer(inner())): pass
''')
        result = self.repo.commit()
        self.repo.put(PATH, b"def banner(label=None): pass\n")
        original = self.repo.call(base, result, "--compare-module-calls")
        new = self.repo.call(base, result, "--compare-module-calls", FLAG)
        self.assertEqual((original.returncode, new.returncode, new.stderr), (0, 0, b""))
        report = json.loads(new.stdout)
        block = report.pop("default_calls")
        self.assertEqual(report, json.loads(original.stdout))
        self.assertEqual(self.repo.call(base, result, "--compare-module-calls").stdout, original.stdout)
        self.assertEqual((block["status"], block["added_count"]), ("measured", 3))
        self.assertEqual(block["added"], [
            {"file": PATH, "line": 2, "role": "positional_default"},
            {"file": PATH, "line": 3, "role": "positional_default"},
            {"file": PATH, "line": 4, "role": "keyword_only_default"},
        ])
        for private in ("banner", "make_label", "private-argument", "outer", "inner"):
            self.assertNotIn(private.encode(), new.stdout)

    def test_function_and_parameter_identity_not_line_or_whitespace(self):
        self.repo.put(PATH, b'def one(x=f(1), y=None, *, z=g()): pass\ndef two(x=None): pass\n')
        base = self.repo.commit()
        self.repo.put(PATH, b'''# changed layout and declaration order
def two(x=f(1)): pass
def one(y=f(1), x=f( 1 ), *, z=g(2)): pass
''')
        report = self.repo.report(base, self.repo.commit(), FLAG)["default_calls"]
        self.assertEqual(report["added"], [{"file": PATH, "line": 2, "role": "positional_default"},
                                          {"file": PATH, "line": 3, "role": "positional_default"},
                                          {"file": PATH, "line": 3, "role": "keyword_only_default"}])

    def test_excludes_methods_nested_functions_body_decorators_expressions_and_text(self):
        self.repo.put(PATH, b"pass\n")
        base = self.repo.commit()
        self.repo.put(PATH, b'''# def no(x=hint()): pass
@decorate()
def one(x="hint()", y=1 + hint()):
    def nested(z=hint()): pass
    body()
class Type:
    def method(self, z=hint()): pass
if flag:
    def conditional(z=hint()): pass
''')
        block = self.repo.report(base, self.repo.commit(), FLAG)["default_calls"]
        self.assertEqual((block["status"], block["added_count"], block["added"]), ("measured", 0, []))

    def test_duplicate_definition_or_parameter_and_parse_failures_withhold_all_findings(self):
        self.repo.put(PATH, b"def f(x=None): pass\n")
        valid = self.repo.commit()
        for source, reason in ((b"def f(x=calc()): pass\nasync def f(): pass\n", "ambiguous_definition"),
                               (b"def f(x, /, *, x=calc()): pass\n", "ambiguous_parameter"),
                               (b"def f(:\n", "unparseable_source"),
                               (b"v = 1\n" * 400, "source_too_complex")):
            with self.subTest(reason=reason):
                self.repo.put(PATH, source)
                self.repo.put("ok.py", b"def ok(x=calc()): pass\n")
                other = self.repo.commit()
                for before, after, side in ((valid, other, "after"), (other, valid, "before")):
                    block = self.repo.report(before, after, FLAG)["default_calls"]
                    self.assertEqual((block["status"], block["added_count"], block["added"]), ("partial", None, []))
                    self.assertIn({"file": PATH, "side": side, "reason": reason}, block["unverified"])

    def test_output_is_bounded_even_for_many_valid_calls(self):
        self.repo.put("initial.txt", b"start\n")
        base = self.repo.commit()
        data = b"".join(f"def f{i}(x=calc()): pass\n".encode() for i in range(60))
        for idx in range(4):
            path = f"pkg/{'x' * 125}{idx}.py"
            self.repo.put(path, data)
        result = self.repo.commit()
        block = self.repo.report(base, result, FLAG)["default_calls"]
        self.assertEqual((block["status"], block["reason"], block["added_count"], block["added"]),
                         ("partial", "output_limit", None, []))
        self.assertEqual(self.repo.report(result, result, FLAG)["default_calls"]["status"], "not_applicable")

    def test_only_advisory_changes_when_used_with_a_verified_assessment(self):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        candidate = gate.ORIGINAL + b"\ndef greet(label=make_label()): pass\n"
        fixture.repo.put(FILE, candidate)
        result = fixture.repo.commit()
        pinned = fixture.pin(fixture.evidence(result, FILE, candidate))
        previous = fixture.assess(result, 0, *pinned)
        report = fixture.assess(result, 0, *pinned, FLAG)
        self.assertEqual(report.pop("default_calls")["added_count"], 1)
        self.assertEqual(report, previous)
