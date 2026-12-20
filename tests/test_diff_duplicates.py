"""Public CLI cases for new exact Python function-body repeats within the diff."""

import json
import unittest

import test_diff_assessment as assessment
import test_diff_coverage as inventory
import test_gate_local as gate
from test_quality_python import FILE

LEFT, RIGHT, THIRD = "pkg/left.py", "pkg/right.py", "pkg/third.py"


def function(name: str, *, tail: int = 0, doc: str = "") -> bytes:
    return (
        f"def {name}(seed):\n"
        + (f'    """{doc}"""\n' if doc else "")
        + "    first = seed + 1\n    second = first * 2\n    third = second - 3\n"
        + f"    fourth = third + 4\n    return fourth + {tail}\n"
    ).encode()


@unittest.skipUnless(inventory.GIT, "Git is required for local duplicate comparison")
class DiffDuplicateTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture

    def compare(self, base, result, *flags, code=0):
        response = self.repo.call(base, result, *flags, "--compare-duplicates")
        self.assertEqual((response.returncode, response.stderr), (code, b""))
        document = json.loads(response.stdout)
        self.assertEqual((document["acceptance"], document["authorization"]),
                         ("not_evaluated", "not_evaluated"))
        return document

    def test_exact_pins_find_new_pair_ignore_docstrings_comments_and_worktree(self):
        self.repo.put(LEFT, function("source"))
        self.repo.put(RIGHT, function("copy", tail=1))
        base = self.repo.commit()
        self.repo.put(LEFT, b"# changed only in the Git diff\n" + function("source", doc="first doc"))
        self.repo.put(RIGHT, function("copy", doc="second doc"))
        result = self.repo.commit()
        self.repo.put(RIGHT, b"def changed_in_worktree(): pass\n")
        before = self.repo.git("status", "--porcelain")
        report = self.compare(base, result)
        self.assertEqual(before, self.repo.git("status", "--porcelain"))
        old_format = self.repo.report(base, result)
        self.assertNotIn("duplication", old_format)
        self.assertEqual(report["changes"], old_format["changes"])
        duplicates = report["duplication"]
        self.assertEqual((duplicates["status"], duplicates["scope"]), ("measured", "changed_python_files"))
        group, = duplicates["findings"]
        self.assertEqual((group["change"], group["before_count"], group["after_count"]), ("new", 1, 2))
        self.assertEqual(group["locations"], [
            {"file": LEFT, "function": "source", "line": 2},
            {"file": RIGHT, "function": "copy", "line": 1},
        ])
        self.assertNotIn("fourth", json.dumps(report))

    def test_preexisting_repeat_is_not_new_after_rename_or_moving_a_file(self):
        self.repo.put(LEFT, function("a"))
        self.repo.put(RIGHT, function("b"))
        base = self.repo.commit()
        self.repo.put(LEFT, function("new_name"))
        (self.repo.root / RIGHT).rename(self.repo.root / THIRD)
        result = self.repo.commit()
        report = self.compare(base, result)
        self.assertEqual(report["duplication"]["findings"], [])
        self.assertEqual(report["duplication"]["status"], "measured")

    def test_existing_group_growth_is_not_labeled_new(self):
        self.repo.put(LEFT, function("a"))
        self.repo.put(RIGHT, function("b"))
        base = self.repo.commit()
        self.repo.put(LEFT, b"# refresh\n" + function("a"))
        self.repo.put(RIGHT, b"# refresh\n" + function("b"))
        self.repo.put(THIRD, function("c"))
        result = self.repo.commit()
        group, = self.compare(base, result)["duplication"]["findings"]
        self.assertEqual((group["change"], group["before_count"], group["after_count"]), ("expanded", 2, 3))

    def test_short_trivial_bodies_are_excluded(self):
        self.repo.put(LEFT, b"def one():\n    return 0\n")
        base = self.repo.commit()
        self.repo.put(LEFT, b"def one():\n    return 1\ndef two():\n    return 1\n")
        result = self.repo.commit()
        self.assertEqual(self.compare(base, result)["duplication"]["findings"], [])

    def test_incomplete_baseline_never_certifies_an_apparently_new_group(self):
        self.repo.put(LEFT, function("a"))
        self.repo.put(RIGHT, function("b", tail=1))
        self.repo.put(THIRD, b"def cannot_parse(:\n")
        base = self.repo.commit()
        self.repo.put(LEFT, b"# refresh\n" + function("a"))
        self.repo.put(RIGHT, function("b"))
        (self.repo.root / THIRD).unlink()
        result = self.repo.commit()
        report = self.compare(base, result)["duplication"]
        self.assertEqual((report["status"], report["findings"]), ("partial", []))
        self.assertEqual(report["unverified"], [{"file": THIRD, "side": "before", "reason": "unparseable_source"}])

    def test_approximate_names_are_not_normalized_and_unchanged_files_are_out_of_scope(self):
        self.repo.put(LEFT, function("a"))
        self.repo.put(RIGHT, function("known_unchanged"))
        base = self.repo.commit()
        self.repo.put(LEFT, function("a") + function("b").replace(b"first", b"step"))
        result = self.repo.commit()
        report = self.compare(base, result)["duplication"]
        self.assertEqual((report["status"], report["findings"]), ("measured", []))

    def test_advisory_output_does_not_change_proven_assessment_or_complexity(self):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        result = fixture.change_two(second=gate.FORBIDDEN)
        flags = fixture.pin(fixture.evidence(result, assessment.SECOND, gate.FORBIDDEN, approved=False))
        self.repo = fixture.repo
        compared = self.compare(fixture.base, result, "--assess-change", "--compare-complexity", *flags, code=3)
        ordinary = self.repo.call(fixture.base, result, "--assess-change", "--compare-complexity", *flags)
        self.assertEqual(ordinary.returncode, 3)
        self.assertEqual(compared.pop("duplication")["status"], "measured")
        self.assertEqual(compared, json.loads(ordinary.stdout))

    def test_nested_bodies_count_once_and_async_copies_do_not_join_sync_group(self):
        self.repo.put(LEFT, b"pass\n")
        base = self.repo.commit()
        inner = b"".join(b"    " + line for line in function("inner").splitlines(keepends=True))
        outer_prefix = b"def outer_a():\n    x = 1\n    y = 2\n    z = 3\n    w = 4\n"
        first = outer_prefix + inner + b"    return inner(x + y + z + w)\n"
        second = first.replace(b"outer_a", b"outer_b")
        self.repo.put(LEFT, first + second + b"async " + function("async_inner"))
        result = self.repo.commit()
        group, = self.compare(base, result)["duplication"]["findings"]
        self.assertEqual((group["before_count"], group["after_count"]), (0, 2))
        self.assertEqual([x["function"] for x in group["locations"]],
                         ["outer_a.<locals>.inner", "outer_b.<locals>.inner"])

    def test_duplicate_report_limit_does_not_remove_inventory_or_claim_no_repeats(self):
        paths = [f"pkg/module{i:02}.py" for i in range(10)]
        for path in paths:
            self.repo.put(path, b"pass\n")
        base = self.repo.commit()
        suffix = "long_descriptive_name_for_reading_the_same_repeated_source_body"
        for path in paths:
            self.repo.put(path, b"".join(function(f"{suffix}_{i}") for i in range(28)))
        result = self.repo.commit()
        report = self.compare(base, result)
        self.assertEqual((report["duplication"]["status"], report["duplication"]["reason"],
                          report["duplication"]["findings"]), ("partial", "output_limit", []))
        self.assertEqual([item["path"] for item in report["changes"]], paths)

    def test_duplicate_option_is_rejected(self):
        self.repo.put(FILE, b"pass\n")
        base = self.repo.commit()
        run = self.repo.call(base, base, "--compare-duplicates", "--compare-duplicates")
        self.assertEqual((run.returncode, run.stdout), (2, b""))
