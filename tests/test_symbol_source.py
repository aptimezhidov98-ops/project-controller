"""One explicitly selected local Python function from an exact synthetic Git tree."""

import hashlib
import json
import unittest
from unittest.mock import patch

import test_diff_coverage as inventory
from test_plan_local import run_cli

from project_controller.git_change_inventory import LocalGit

FILE = "pkg/logic.py"
_FIELDS = {"schema_version", "status", "reason", "commit", "tree", "blob", "path", "definition",
           "def_line", "start_line", "end_line", "file_bytes", "source_bytes", "source_sha256", "source",
           "authorization", "acceptance"}


class SymbolSourceTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture

    def commit(self, source, path=FILE):
        self.repo.put(path, source)
        return self.repo.commit()

    def invoke(self, commit, definition="selected", path=FILE, *extra):
        return run_cli("symbol-source", "--repository", self.repo.root, "--commit", commit,
                       "--path", path, "--definition", definition, *extra)

    def available(self, commit, definition, source, expected, *, path=FILE, lines=(1, 1, 2), extra=()):
        code, out, err = self.invoke(commit, definition, path, *extra)
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(set(report), _FIELDS)
        tree = self.repo.git("rev-parse", commit + "^{tree}")
        blob = hashlib.sha1(f"blob {len(source)}\0".encode("ascii") + source).hexdigest()
        self.assertEqual((report["status"], report["commit"], report["tree"], report["blob"]),
                         ("available", commit, tree, blob))
        self.assertEqual((report["path"], report["definition"]), (path, definition))
        self.assertEqual((report["def_line"], report["start_line"], report["end_line"]), lines)
        self.assertEqual(report["source"].encode("utf-8"), expected)
        self.assertEqual((report["file_bytes"], report["source_bytes"], report["source_sha256"]),
                         (len(source), len(expected), hashlib.sha256(expected).hexdigest()))
        self.assertEqual((report["authorization"], report["acceptance"]), ("not_evaluated", "not_evaluated"))
        self.assertTrue(out.isascii())
        self.assertLessEqual(len(out.encode("ascii")) + 1, 16384)  # Account for Windows CRLF.
        return report, out

    def unavailable(self, commit, definition="selected", path=FILE, *extra, reason=None):
        code, out, err = self.invoke(commit, definition, path, *extra)
        self.assertEqual((code, err), (4, ""))
        report = json.loads(out)
        self.assertEqual(set(report), _FIELDS)
        self.assertEqual((report["status"], report["authorization"], report["acceptance"]),
                         ("unavailable", "not_evaluated", "not_evaluated"))
        if reason is not None:
            self.assertEqual(report["reason"], reason)
        for field in _FIELDS - {"schema_version", "status", "reason", "authorization", "acceptance"}:
            self.assertIsNone(report[field], field)
        return report

    def test_exact_method_nested_async_and_worktree_changes_do_not_leak_other_definitions(self):
        source = (b"class First:\n    def run(self):\n        return 'first only'\n\n"
                  b"class Second:\n    def run(self):\n        return 'selected only'  # inline comment\n\n"
                  b"def outer():\n    async def inner():\n        return 'nested only'\n    return inner\n")
        commit = self.commit(source)
        self.repo.put(FILE, b"def run():\n    return 'worktree only'\n")
        before = self.repo.git("status", "--porcelain")
        _, out = self.available(commit, "Second.run", source,
                                b"    def run(self):\n        return 'selected only'  # inline comment\n", lines=(6, 6, 7),
                                extra=("--expect-line", "6"))
        for excluded in ("first only", "nested only", "worktree only", "class Second"):
            self.assertNotIn(excluded, out)
        self.available(commit, "outer.<locals>.inner", source,
                       b"    async def inner():\n        return 'nested only'\n", lines=(10, 10, 11))
        self.assertEqual(self.repo.git("status", "--porcelain"), before)

    def test_multiline_parenthesized_and_multiple_decorators_include_at_not_matrix(self):
        source = (b"before = 'excluded before'\n@first\n@(\n    combine\n    @ option\n)\n"
                  b"async def selected():\n    return 'chosen'  # keep inline\n\n"
                  b"def after():\n    return 'excluded after'\n")
        commit = self.commit(source)
        expected = b"@first\n@(\n    combine\n    @ option\n)\nasync def selected():\n    return 'chosen'  # keep inline\n"
        _, out = self.available(commit, "selected", source, expected, lines=(7, 2, 8), extra=("--expect-line", "7"))
        self.assertNotIn("excluded before", out)
        self.assertNotIn("excluded after", out)
        self.unavailable(commit, "selected", FILE, "--expect-line", "2", reason="line_mismatch")

    def test_nested_decorated_method_preserves_indent_and_no_final_newline(self):
        source = b"class Example:\n\t@(\n\t\tstaticmethod\n\t)\n\tdef selected():\n\t\treturn 2  # last line"
        commit = self.commit(source)
        fragment = b"\t@(\n\t\tstaticmethod\n\t)\n\tdef selected():\n\t\treturn 2  # last line"
        self.available(commit, "Example.selected", source, fragment, lines=(5, 2, 6), extra=("--expect-line", "5"))

    def test_bom_crlf_cr_lf_and_unicode_line_chars_preserve_exact_physical_lines(self):
        first = b"\xef\xbb\xbf" + "def selected():\r\n    return 'a\u2028b\u0085c\v'\r\n".encode("utf-8")
        second = b"def other():\r    return 2  # keep\n"
        source = first + b"\r" + second
        path = "Папка с пробелами/пример.py"
        commit = self.commit(source, path)
        self.available(commit, "selected", source, first, path=path, lines=(1, 1, 2))
        self.available(commit, "other", source, second, path=path, lines=(4, 4, 5))

    def test_deleted_definition_and_wrong_exact_commit_or_line_have_no_fallback(self):
        source = b"def selected():\n    return 4\n"
        base = self.commit(source)
        (self.repo.root / FILE).unlink()
        result = self.repo.commit()
        self.available(base, "selected", source, source)
        self.unavailable(result)
        self.unavailable("f" * 40)
        self.unavailable(self.repo.git("rev-parse", base + "^{tree}"))
        self.unavailable(base, "selected", FILE, "--expect-line", "2", reason="line_mismatch")
        self.unavailable(base, "not_present", reason="definition_not_found")

    def test_duplicate_qualified_names_and_conditional_definition_are_unavailable(self):
        duplicate = b"def selected():\n    return 1\n\ndef selected():\n    return 2\n"
        conditional = b"if condition:\n    def selected():\n        return 2\n"
        self.unavailable(self.commit(duplicate), reason="ambiguous_function_name")
        self.unavailable(self.commit(conditional), reason="ambiguous_definition")

    def test_excess_definitions_withhold_even_the_first_function(self):
        first = b"def selected():\n    return 1\n"
        data = first + b"".join(f"def other_{i}():\n    return {i}\n".encode() for i in range(63))
        self.available(self.commit(data), "selected", data, first)
        oversized = data + b"def one_more():\n    return 65\n"
        self.unavailable(self.commit(oversized), reason="function_limit")

    def test_invalid_args_are_rejected_before_io_and_do_not_echo_path(self):
        commit = self.commit(b"def selected():\n    return 1\n")
        with patch.object(LocalGit, "__init__", side_effect=AssertionError("invalid arguments must not open repository")):
            for bad_commit, path, definition, extra in (
                ("HEAD", FILE, "selected", ()), (commit[:8], FILE, "selected", ()),
                (commit, "notes.txt", "selected", ()), (commit, "/tmp/private.py", "selected", ()),
                (commit, "pkg/../logic.py", "selected", ()), (commit, "pkg\\\\logic.py", "selected", ()),
                (commit, "pkg/logic.py:note.py", "selected", ()), (commit, "pkg/secret_notes.py", "selected", ()),
                (commit, ".ssh/example.py", "selected", ()), (commit, "pkg/line\n.py", "selected", ()),
                (commit, "credentials/example.py", "selected", ()), (commit, ".env.py", "selected", ()),
                (commit, "api-key.py", "selected", ()),
                (commit, FILE, "not a name", ()), (commit, FILE, "selected", ("--expect-line", "0")),
                (commit, FILE, "selected", ("--expect-line", "1", "--expect-line", "1")),
                (commit, FILE, "selected", ("--path", FILE)),
            ):
                with self.subTest(path=path, extra=extra):
                    code, out, err = self.invoke(bad_commit, definition, path, *extra)
                    self.assertEqual((code, out), (2, ""))
                    self.assertNotIn("private.py", err)
                    self.assertNotIn("secret_notes.py", err)
                    self.assertNotIn("Traceback", err)

    def test_tree_entry_must_be_regular_and_exact_blob_hash_must_match(self):
        source = b"def selected():\n    return 1\n"
        self.repo.put(FILE, source)
        self.repo.put("folder.py/inside.py", source)
        self.repo.put("link.py", b"pkg/logic.py")
        self.repo.git("add", "-A")
        oid = self.repo.git("hash-object", "-w", "link.py")
        self.repo.git("update-index", "--cacheinfo", f"120000,{oid},link.py")
        self.repo.git("commit", "--no-gpg-sign", "-qm", "fixture modes")
        commit = self.repo.git("rev-parse", "HEAD")
        self.unavailable(commit, path="folder.py")
        self.unavailable(commit, path="link.py")
        with patch.object(LocalGit, "blob", return_value=b"def selected():\n    return 99\n"):
            self.unavailable(commit, reason="blob_identity_mismatch")

    def test_raw_and_wire_limits_withhold_entire_source(self):
        prefix = b"def selected():\n    return '"
        suffix = b"'\n"
        exact = prefix + b"x" * (4096 - len(prefix) - len(suffix)) + suffix
        commit = self.commit(exact)
        self.available(commit, "selected", exact, exact)
        large = exact.replace(b"'\n", b"x'\n")
        self.unavailable(self.commit(large), reason="source_limit")
        # Vertical spaces inside a benign literal are physical non-newline bytes;
        # their JSON escapes may exceed the wire cap even within the raw cap.
        wide = prefix + b"\v" * 3000 + suffix
        self.unavailable(self.commit(wide), reason="output_limit")
        big_file = exact + b"# ordinary comment line\n" * 3000
        self.unavailable(self.commit(big_file))

    def test_unsupported_encoding_syntax_and_context_token_limit(self):
        self.unavailable(self.commit(b"# coding: latin-1\ndef selected():\n    return 1\n"), reason="unsupported_source")
        self.unavailable(self.commit(b"def selected(:\n"), reason="unparseable_source")
        data = b"def selected():\n    return 1\n" + b"value = 1\n" * 1500
        self.unavailable(self.commit(data), reason="source_too_complex")

    def test_only_explicit_tree_path_and_blob_read_and_large_benign_source_measurement(self):
        selected = b"def selected(items):\n    values = [item.amount for item in items]\n    return sum(values)\n"
        data = b"".join(f'ITEM_{i:03d} = "Catalog observation number {i:03d}"\n'.encode() for i in range(800)) + selected
        commit = self.commit(data)
        actual_blob, actual_tree, actual_entry = LocalGit.blob, LocalGit.tree, LocalGit.regular_blob_at
        with (patch.object(LocalGit, "blob", autospec=True, side_effect=actual_blob) as blob,
              patch.object(LocalGit, "tree", autospec=True, side_effect=actual_tree) as tree,
              patch.object(LocalGit, "regular_blob_at", autospec=True, side_effect=actual_entry) as entry,
              patch.object(LocalGit, "python_files", side_effect=AssertionError("no tree scan")),
              patch.object(LocalGit, "changes", side_effect=AssertionError("no change scan")),
              patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))):
            report, out = self.available(commit, "selected", data, selected, lines=(801, 801, 803))
        blob.assert_called_once()
        tree.assert_called_once()
        entry.assert_called_once()
        self.assertLess(report["source_bytes"], report["file_bytes"] // 100)
        self.assertLess(len(out.encode("ascii")), report["file_bytes"])

    def test_interruption_reports_only_fixed_message(self):
        commit = self.commit(b"def selected():\n    return 1\n")
        with patch.object(LocalGit, "tree", side_effect=KeyboardInterrupt):
            code, out, err = self.invoke(commit)
        self.assertEqual((code, out), (130, ""))
        self.assertIn("interrupted", err)
