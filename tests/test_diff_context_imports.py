"""Public CLI cases for bounded and literal Python import hints in a context brief."""

import stat
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

import test_diff_coverage as inventory

from project_controller.context_imports import _select_scan_files
from project_controller.diff_coverage import diff_coverage_command
from project_controller.git_change_inventory import TreePythonFile, _run_git


class ScanSelectionTests(unittest.TestCase):
    def test_limit_balances_groups_refills_slots_and_is_order_independent(self):
        tests = [TreePythonFile(f"tests/test_{i:02}.py", None) for i in range(60)]
        ordinary = [TreePythonFile(f"pkg/file_{i:02}.py", None) for i in range(60)]
        cases = ((0, 0, 0, 0), (0, 60, 0, 48), (60, 0, 48, 0),
                 (24, 24, 24, 24), (60, 60, 24, 24), (45, 15, 33, 15), (15, 45, 15, 33))
        for test_size, code_size, test_count, code_count in cases:
            with self.subTest(tests=test_size, ordinary=code_size):
                files = tests[:test_size] + ordinary[:code_size]
                expected = tests[:test_count] + ordinary[:code_count]
                self.assertEqual(_select_scan_files(files), expected)
                self.assertEqual(_select_scan_files(list(reversed(files))), expected)


@unittest.skipUnless(inventory.GIT, "Git is required for exact Python import hints")
class DiffContextImportsTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture
        self.repo.put("pkg/__init__.py", b"")
        self.repo.put("pkg/api.py", b"def parse(value):\n    return value\n")

    def change_api(self):
        self.repo.put("pkg/api.py", b"def parse(value):\n    return value.strip()\n")
        return self.repo.commit()

    def brief(self, base, result, *flags):
        run = self.repo.call(base, result, "--format", "context", *flags)
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        return run.stdout.decode()

    def test_exact_result_imports_and_potential_tests_exclude_decoys(self):
        for path, body in {
            "pkg/use.py": b"from .api import parse as work_alias\nfrom pkg.api import parse\n",
            "tests/test_use.py": b"from pkg.api import parse as test_alias\n",
            "tests/test_decoy.py": b"from pkg.other import parse\n",
            "pkg/module_only.py": b"import pkg.api\n",
            "pkg/dynamic.py": b"from importlib import import_module\nimport_module('pkg.api')\n",
            "pkg/star.py": b"from pkg.api import *\n",
        }.items():
            self.repo.put(path, body)
        base = self.repo.commit()
        result = self.change_api()
        self.repo.put("tests/test_decoy.py", b"from pkg.api import parse\n")
        plain = self.brief(base, result)
        self.assertNotIn("Direct import hints:", plain)
        text = self.brief(base, result, "--with-direct-imports")
        self.assertIn(f"Result: {result}", text)
        self.assertIn('Import: "pkg/use.py":1 -> "pkg.api.parse".', text)
        self.assertIn('Possible test: "tests/test_use.py":1 -> "pkg.api.parse".', text)
        self.assertEqual(text.count('"pkg/use.py"'), 1)
        for not_a_hint in ("test_decoy.py", "module_only.py", "dynamic.py", "star.py", "work_alias", "test_alias"):
            self.assertNotIn(not_a_hint, text)
        self.assertIn("incomplete", text)
        self.assertIn("not calls or test coverage", text)

    def test_context_reads_larger_targets_and_consumers_without_changing_other_modes(self):
        padding = b"pass\n" * 1500
        self.repo.put("pkg/api.py", b"def parse(value):\n    return value\n" + padding)
        self.repo.put("tests/test_large_consumer.py", b"from pkg.api import parse\n" + padding)
        base = self.repo.commit()
        self.repo.put("pkg/api.py", b"def parse(value):\n    return value.strip()\n" + padding)
        result = self.repo.commit()
        plain = self.brief(base, result)
        self.assertIn('"parse" (modified;', plain)
        hints = self.brief(base, result, "--with-direct-imports")
        self.assertIn('Possible test: "tests/test_large_consumer.py":1 -> "pkg.api.parse".', hints)
        advisory = self.repo.call(base, result, "--compare-complexity")
        self.assertEqual(advisory.returncode, 0)
        self.assertIn(b"source_too_complex", advisory.stdout)

    def test_unavailable_middle_blob_does_not_shift_neighbouring_imports(self):
        for letter in ("a", "m", "z"):
            self.repo.put(f"pkg/client_{letter}.py", f"from pkg.api import parse # {letter}\n".encode())
        base = self.repo.commit()
        result = self.change_api()
        missing_path = "pkg/client_m.py"
        oid = self.repo.git("rev-parse", f"{result}:{missing_path}")
        loose_blob = self.repo.root / ".git" / "objects" / oid[:2] / oid[2:]
        # A fresh temporary repository holds this fixture as a loose object.
        # Git for Windows can mark loose objects read-only, which prevents unlink.
        loose_blob.chmod(loose_blob.stat().st_mode | stat.S_IWRITE)
        loose_blob.unlink()
        text = self.brief(base, result, "--with-direct-imports")
        self.assertIn("Direct import hints: 2; incomplete; 5 of 5 Python files inspected;", text)
        self.assertIn("unverified files: 1", text)
        for letter in ("a", "z"):
            self.assertIn(f'Import: "pkg/client_{letter}.py":1 -> "pkg.api.parse".', text)
        self.assertNotIn(missing_path, text)

    def test_batch_threshold_and_exact_public_text_with_oversize_and_missing_neighbours(self):
        for i in range(7):
            self.repo.put(f"pkg/client_{i:02}.py", f"from pkg.api import parse # {i}\n".encode())
        base = self.repo.commit()
        result = self.change_api()

        def capture(base_pin, result_pin, threshold=None):
            stream = StringIO()
            argv = ["--repository", str(self.repo.root), "--base", base_pin, "--result", result_pin,
                    "--format", "context", "--with-direct-imports"]
            with redirect_stdout(stream), patch("project_controller.git_change_inventory._run_git",
                                                wraps=_run_git) as transport:
                if threshold is None:
                    self.assertEqual(diff_coverage_command(argv), 0)
                else:
                    with patch("project_controller.context_imports._MIN_BATCH_FILES", threshold, create=True):
                        self.assertEqual(diff_coverage_command(argv), 0)
            commands = [c.args[2] for c in transport.call_args_list]
            return stream.getvalue(), [cmd for cmd in commands if cmd[0] == "cat-file" and "--batch" in " ".join(cmd)]

        report, calls = capture(base, result)
        self.assertIn("9 of 9 Python files", report)
        self.assertEqual(calls, [])

        self.repo.put("pkg/client_07.py", b"#" * (64 * 1024 + 1))
        large_base = self.repo.commit()
        self.repo.put("pkg/api.py", b"def parse(value):\n    return value.upper()\n")
        large_result = self.repo.commit()
        missing_path = "pkg/client_03.py"
        oid = self.repo.git("rev-parse", f"{large_result}:{missing_path}")
        loose_blob = self.repo.root / ".git" / "objects" / oid[:2] / oid[2:]
        loose_blob.chmod(loose_blob.stat().st_mode | stat.S_IWRITE)
        loose_blob.unlink()
        fast, calls = capture(large_base, large_result)
        old, _ = capture(large_base, large_result, 49)
        self.assertEqual(fast, old)
        self.assertEqual(calls, [("cat-file", "--batch-check"), ("cat-file", "--batch")])
        self.assertIn("10 of 10 Python files", fast)
        self.assertIn("unverified files: 2", fast)
        self.assertIn('Import: "pkg/client_02.py":1', fast)
        self.assertIn('Import: "pkg/client_04.py":1', fast)
        self.assertNotIn(missing_path, fast)

    def test_corrupt_batch_cannot_make_empty_hints_look_complete(self):
        for i in range(8):
            self.repo.put(f"pkg/client_{i:02}.py", f"from pkg.api import parse # {i}\n".encode())
        base = self.repo.commit()
        result = self.change_api()
        stream = StringIO()
        def damaged(executable, root, args, limit, deadline, **kwargs):
            if args == ("cat-file", "--batch-check"):
                return b"not a Git header\n"
            return _run_git(executable, root, args, limit, deadline, **kwargs)

        with (redirect_stdout(stream),
              patch("project_controller.git_change_inventory._run_git", side_effect=damaged) as invocations):
            code = diff_coverage_command(["--repository", str(self.repo.root), "--base", base, "--result",
                                          result, "--format", "context", "--with-direct-imports"])
        self.assertEqual(code, 0)
        self.assertIn("Direct import hints: 0; incomplete", stream.getvalue())
        self.assertIn("unverified files: 10", stream.getvalue())
        self.assertFalse(any(c.args[2] == ("cat-file", "--batch") for c in invocations.call_args_list))

    def test_context_token_cap_is_bounded_for_both_roles(self):
        base = self.repo.commit()
        prefix = b"from pkg.api import parse\n"  # Six significant tokens.
        self.repo.put("pkg/at_cap.py", b"pass\n" * 4096)
        self.repo.put("pkg/beyond_cap.py", b"pass\n" * 4097)
        self.repo.put("tests/test_at_cap.py", prefix + b"pass\n" * 4090)
        self.repo.put("tests/test_beyond_cap.py", prefix + b"pass\n" * 4091)
        result = self.change_api()
        text = self.brief(base, result, "--with-direct-imports")
        self.assertIn('"pkg/at_cap.py" (added): 0 changed function definitions.', text)
        self.assertIn('"pkg/beyond_cap.py" (added): unverified (source_too_complex).', text)
        self.assertIn('Possible test: "tests/test_at_cap.py":1', text)
        self.assertNotIn('Possible test: "tests/test_beyond_cap.py":1', text)
        self.assertIn("incomplete", text)

    def test_ambiguous_module_has_no_hints(self):
        self.repo.put("pkg/api/__init__.py", b"def parse(value): pass\n")
        self.repo.put("pkg/use.py", b"from pkg.api import parse\n")
        base = self.repo.commit()
        text = self.brief(base, self.change_api(), "--with-direct-imports")
        self.assertIn("ambiguous targets: 1", text)
        self.assertNotIn('"pkg/use.py"', text)

    def test_scan_cap_explicitly_reports_unread_files(self):
        for i in range(50):
            self.repo.put(f"pkg/synthetic_{i:02}.py", b"value = 1\n")
        self.repo.put("tests/test_priority.py", b"from pkg.api import parse\n")
        base = self.repo.commit()
        text = self.brief(base, self.change_api(), "--with-direct-imports")
        self.assertIn("48 of 53 Python files", text)
        self.assertIn("incomplete", text)
        self.assertIn('Possible test: "tests/test_priority.py":1', text)

    def test_test_heavy_tree_keeps_consumer_and_first_test_within_cap(self):
        consumer = 'Import: "pkg/consumer.py":1 -> "pkg.api.parse".'
        test = 'Possible test: "tests/test_00.py":1 -> "pkg.api.parse".'
        self.repo.put("pkg/consumer.py", b"from pkg.api import parse\n\ndef consume(): return parse('demo')\n")
        for count in (0, 45, 46, 47, 48, 60):
            with self.subTest(count=count):
                for i in range(count):
                    body = b"from pkg.api import parse\n" if i == 0 else b"pass\n"
                    self.repo.put(f"tests/test_{i:02}.py", body)
                self.repo.put("pkg/api.py", b"def parse(value): return value\n")
                base = self.repo.commit()
                text = self.brief(base, self.change_api(), "--with-direct-imports")
                total = count + 3
                self.assertIn(f"{min(48, total)} of {total} Python files inspected", text)
                self.assertEqual("incomplete" in text, total > 48)
                self.assertIn(consumer, text)
                if count:
                    self.assertLess(text.index(test), text.index(consumer))

    def test_truncated_details_keep_an_exact_import_and_possible_test(self):
        self.repo.put("pkg/consumer.py", b"from pkg.api import parse\n")
        self.repo.put("tests/test_[name omitted].py", b"from pkg.api import parse\n")
        self.repo.put("tests/test_decoy.py", b"from pkg.other import parse\n")
        self.repo.put("tests/test_00_token_fixture.py", b"from pkg.api import parse\n")
        base = self.repo.commit()
        for i in range(8):
            body = "".join(f"def explanatory_name_{j:02}(): pass\n" for j in range(8)).encode()
            self.repo.put(f"pkg/description_file_{i:02}.py", body)
        result = self.change_api()
        self.repo.put("tests/test_[name omitted].py", b"from pkg.other import parse\n")
        self.repo.put("tests/test_decoy.py", b"from pkg.api import parse\n")

        plain = self.brief(base, result)
        first = self.brief(base, result, "--with-direct-imports")
        self.assertEqual(self.brief(base, result, "--with-direct-imports"), first)
        self.assertLessEqual(len(first.replace("\r\n", "\n").replace("\n", "\r\n").encode()), 4096)
        self.assertIn(f"Base: {base}", first)
        self.assertIn(f"Result: {result}", first)
        self.assertIn("CI not checked", first)
        self.assertIn("Direct import hints: 3", first)
        self.assertEqual(first.count('Import: "pkg/consumer.py":1 -> "pkg.api.parse".'), 1)
        self.assertEqual(first.count('Possible test: "tests/test_[name omitted].py":1 -> "pkg.api.parse".'), 1)
        self.assertNotIn("test_decoy.py", first)
        self.assertNotIn("token_fixture", first)
        self.assertNotIn("Possible test:", plain)
        displayed = len(first.splitlines()[7:-1])
        self.assertIn(f"Omitted detail lines: {77 - displayed}.", first)

    def test_truncated_details_keep_original_order_if_both_categories_are_visible(self):
        for i in range(45):
            path = f"pkg/consumer_{i:02}_" + ("entry_" * 14) + "module.py"
            self.repo.put(path, b"from pkg.api import parse\n")
        self.repo.put("tests/test_first.py", b"from pkg.api import parse\n")
        base = self.repo.commit()
        first = self.brief(base, self.change_api(), "--with-direct-imports")
        self.assertIn("Omitted detail lines:", first)
        self.assertLess(first.index('- "pkg/api.py"'), first.index("Possible test:"))
        self.assertLess(first.index("Possible test:"), first.index("Import:"))
        self.assertLessEqual(len(first.replace("\r\n", "\n").replace("\n", "\r\n").encode()), 4096)

    def test_import_hints_require_separate_context_mode(self):
        base = self.repo.commit()
        for flags in (("--with-direct-imports",), ("--format", "context", "--with-direct-imports",
                                                   "--with-direct-imports")):
            with self.subTest(flags=flags):
                run = self.repo.call(base, base, *flags)
                self.assertEqual((run.returncode, run.stdout), (2, b""))
                self.assertIn(b"with-direct-imports", run.stderr)

    def test_removed_function_is_not_replaced_by_a_same_name_other_definition(self):
        self.repo.put("pkg/use.py", b"from pkg.api import parse\n")
        self.repo.put("pkg/other.py", b"def parse(value): pass\n")
        base = self.repo.commit()
        self.repo.put("pkg/api.py", b"pass\n")
        result = self.repo.commit()
        text = self.brief(base, result, "--with-direct-imports")
        self.assertIn('"parse" (removed;', text)
        self.assertNotIn('-> "pkg.api.parse"', text)
        self.assertNotIn('-> "pkg.other.parse"', text)

    def test_unparseable_candidate_marks_partial_without_hiding_direct_hint(self):
        self.repo.put("pkg/bad.py", b"def missing(:\n")
        self.repo.put("pkg/use.py", b"from pkg.api import parse\n")
        base = self.repo.commit()
        text = self.brief(base, self.change_api(), "--with-direct-imports")
        self.assertIn("unverified files: 1", text)
        self.assertIn("incomplete", text)
        self.assertIn('Import: "pkg/use.py":1 -> "pkg.api.parse".', text)

    def test_ineligible_module_and_unparsed_changed_file_mark_targets_incomplete(self):
        self.repo.put("pkg/café.py", b"def parse(value): pass\n")
        self.repo.put("pkg/unreadable.py", b"pass\n")
        self.repo.put("pkg/use.py", "from pkg.café import parse\nfrom pkg.api import parse\n".encode())
        base = self.repo.commit()
        self.repo.put("pkg/café.py", b"def parse(value): return 1\n")
        unicode_result = self.change_api()
        unicode_text = self.brief(base, unicode_result, "--with-direct-imports")
        self.assertIn("unavailable targets: 1", unicode_text)
        self.assertIn("incomplete", unicode_text)
        self.repo.put("pkg/unreadable.py", b"def invalid(:\n")
        text = self.brief(base, self.repo.commit(), "--with-direct-imports")
        self.assertIn("unavailable targets: 2", text)
        self.assertIn("incomplete", text)
        self.assertIn('Import: "pkg/use.py":2 -> "pkg.api.parse".', text)
        self.assertNotIn('-> "pkg.caf', text)
