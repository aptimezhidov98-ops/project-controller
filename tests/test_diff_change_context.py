"""Public CLI cases for a short local code-change brief."""

import os
import unittest

import test_diff_coverage as inventory

FILE = "pkg/build.py"


@unittest.skipUnless(inventory.GIT, "Git is required for a pinned local context")
class DiffChangeContextTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture

    def brief(self, base, result, *flags):
        run = self.repo.call(base, result, "--format", "context", *flags)
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        return run.stdout.decode("utf-8")

    def test_exact_pins_changed_function_and_explicit_gaps(self):
        self.repo.put(FILE, b"def build():\n    return 'PRIVATE_LITERAL'\n\ndef unchanged(): pass\n")
        self.repo.put("pkg/bad.py", b"pass\n")
        self.repo.put("pkg/old.py", b"def retired(): pass\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"def build():\n    return 'OTHER_PRIVATE_LITERAL'\n\ndef unchanged(): pass\n")
        self.repo.put("pkg/bad.py", b"def invalid(:\n")
        self.repo.put("notes.txt", b"unread text\n")
        (self.repo.root / "pkg/old.py").unlink()
        result = self.repo.commit()
        self.repo.put(FILE, b"def ignored_worktree(): pass\n")
        before = self.repo.git("status", "--porcelain")
        plain = self.repo.report(base, result)
        brief = self.brief(base, result)
        self.assertEqual(brief, self.brief(base, result))
        self.assertEqual(plain, self.repo.report(base, result))
        self.assertEqual(before, self.repo.git("status", "--porcelain"))
        for expected in (f"Base: {base}", f"Result: {result}", "Changed files: 4",
                         '"build" (modified; before line 1; after line 1)',
                         '"retired" (removed; before line 1; after line -)', "unparseable_source",
                         "non-Python; not analyzed", "CI not checked"):
            self.assertIn(expected, brief)
        for excluded in ("unchanged", "PRIVATE_LITERAL", "ignored_worktree", "unread text"):
            self.assertNotIn(excluded, brief)

    def test_output_is_bounded_and_keeps_pins_and_omission_count(self):
        self.repo.put("base.txt", b"base\n")
        base = self.repo.commit()
        for i in range(90):
            self.repo.put(f"pkg/example_module_{i:03}.py", b"def name_for_context_summary(): pass\n")
        result = self.repo.commit()
        brief = self.brief(base, result)
        self.assertLessEqual(len(brief.encode("utf-8")), 4096)
        self.assertIn(f"Base: {base}", brief)
        self.assertIn(f"Result: {result}", brief)
        self.assertIn("Changed files: 90", brief)
        self.assertRegex(brief, r"Omitted detail lines: [1-9]\d*\.")
        self.assertTrue(brief.endswith("\n"))

    def test_sensitive_labels_are_hidden_without_concealing_file_status(self):
        self.repo.put("base.txt", b"base\n")
        base = self.repo.commit()
        self.repo.put("pkg/token_fixture.py", b"def secret_fixture(): pass\n")
        brief = self.brief(base, self.repo.commit())
        self.assertNotIn("token_fixture", brief)
        self.assertNotIn("secret_fixture", brief)
        self.assertIn("[name omitted]", brief)
        self.assertIn("added", brief)

    @unittest.skipIf(os.name == "nt", "Line breaks are not legal in Windows path components")
    def test_control_characters_cannot_inject_lines(self):
        self.repo.put("initial.txt", b"base\n")
        base = self.repo.commit()
        self.repo.put("pkg/line\nbreak.txt", b"data\n")
        run = self.repo.call(base, self.repo.commit(), "--format", "context")
        if run.returncode == 0:
            self.assertIn(b"line\\nbreak", run.stdout)
            self.assertNotIn(b"line\nbreak", run.stdout)
        else:
            self.assertEqual(run.returncode, 1)
            self.assertEqual(run.stdout, b"")

    def test_rejects_mixed_modes_before_reading_any_repository(self):
        revision = "a" * 40
        for extra in (("--compare-complexity",), ("--assess-change",), ("--format", "context")):
            with self.subTest(extra=extra):
                run = self.repo.call(revision, revision, "--format", "context", *extra)
                self.assertEqual((run.returncode, run.stdout), (2, b""))
                self.assertIn(b"context", run.stderr)
