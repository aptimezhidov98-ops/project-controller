"""Public CLI pages recover the same sanitized observation, not repository source."""

import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import test_diff_coverage as inventory

from project_controller.diff_coverage import diff_coverage_command
from project_controller.git_change_inventory import InventoryError, LocalGit

_CONTEXT = ("--format", "context", "--with-source-manifest")
_IMPORTS = ("--with-direct-imports",)


@unittest.skipUnless(inventory.GIT, "Git is required for pinned evidence")
class ManifestPageTests(unittest.TestCase):
    paths = tuple(f"clients/mod{i:02}_строка_проверки.py" for i in range(35))

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._template = None

    @classmethod
    def _base_commit(cls, repo):
        repo.put("api.py", b"def f(): return 1\r\n")
        for path in cls.paths:
            repo.put(path, b"from api import f\r\n")
        return repo.commit()

    @classmethod
    def _full_template(cls):
        # The synthetic template is never handed to a test. Every observer,
        # worktree edit and metadata replacement uses a separate physical copy.
        if cls._template is None:
            repo = inventory.DiffCoverageTests()
            cls.addClassCleanup(repo.doCleanups)
            repo.setUp()
            base = cls._base_commit(repo)
            repo.put("api.py", b"def f(): return 2\r\n")
            repo.put("secrets/hidden.py", b"private_marker = 517\r\n")
            for path in cls.paths:
                repo.put(path, b"from api import f # changed\r\n")
            cls._template = (repo.root, (base, repo.commit()))
        return cls._template

    def prepare_full_fixture(self):
        source, self.pins = self._full_template()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = inventory.DiffCoverageTests()
        self.repo.root = Path(directory.name).resolve() / "repo"
        shutil.copytree(source, self.repo.root)  # Ordinary file copies, not hardlinks.

    def call(self, *flags, root=None, pins=None):
        base, result = pins or self.pins
        args = ["--repository", str(root or self.repo.root), "--base", base, "--result", result, *flags]
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = diff_coverage_command(args)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def page(self, token, *flags, **kwargs):
        code, raw, err = self.call(*_CONTEXT, *flags, "--manifest-page", token, **kwargs)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(raw.isascii())
        self.assertLessEqual(len(raw.rstrip("\r\n")) + 2, 4096)
        self.assertNotIn("hidden", raw)
        self.assertNotIn("private_marker", raw)
        self.assertNotIn(str(self.repo.root), raw)
        return json.loads(raw)

    def test_exact_pages_recover_all_allowed_rows_with_no_extra_git_reads(self):
        self.prepare_full_fixture()
        code, raw, err = self.call(*_CONTEXT, *_IMPORTS)
        self.assertEqual((code, err), (0, ""))
        baseline = json.loads(raw)
        self.assertGreater(baseline["detail_rows"]["omitted_byte_cap"], 0)
        expected = sorted(["api.py", *self.paths])
        protected = self.repo.git("rev-parse", self.pins[1] + ":secrets/hidden.py")
        rows, token = [], "first"
        original, batch = LocalGit.blob, LocalGit.blobs
        while token:
            with (patch.object(LocalGit, "blob", autospec=True, side_effect=original) as reads,
                  patch.object(LocalGit, "blobs", autospec=True, side_effect=batch) as batches):
                report = self.page(token, *_IMPORTS)
            self.assertEqual(reads.call_count, 2 * len(expected))
            self.assertEqual(batches.call_count, 1)
            self.assertNotIn(protected, [c.args[1] for c in reads.call_args_list])
            self.assertNotIn(protected, batches.call_args.args[1])
            for key in ("base_commit", "result_commit", "base_tree", "result_tree", "changed",
                        "python_scan", "acceptance", "authorization"):
                self.assertEqual(report[key], baseline[key])
            page = report["page"]
            self.assertEqual((page["start"], page["eligible"]), (len(rows), len(expected) * 2))
            self.assertEqual(page["shown"], len(page["rows"]))
            self.assertGreater(page["shown"], 0)
            rows.extend((row["source"], row["path"]) for row in page["rows"])
            token = page["next"]
            self.assertLessEqual(len(rows), len(expected) * 2)
        self.assertEqual(rows, [(s, path) for s in ("changed", "python_scan") for path in expected])

    def test_missing_listing_keeps_unknown_and_invalidates_earlier_token(self):
        self.prepare_full_fixture()
        token = self.page("first", *_IMPORTS)["page"]["next"]
        self.assertIsNotNone(token)
        with patch.object(LocalGit, "python_files", side_effect=InventoryError("internal detail")):
            page = self.page("first", *_IMPORTS)
            self.assertEqual(page["python_scan"]["state"], "unavailable")
            self.assertIsNone(page["python_scan"]["total"])
            self.unavailable(token, *_IMPORTS)

    def unavailable(self, token, *flags, **kwargs):
        code, raw, err = self.call(*_CONTEXT, *flags, "--manifest-page", token, **kwargs)
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(raw)["status"], "unavailable")
        self.assertNotIn("rows", raw)
        for hidden in (token, "hidden", "internal detail", str(self.repo.root)):
            self.assertNotIn(hidden, raw + err)

    def test_cursor_bound_to_offset_mode_pins_and_private_root(self):
        self.prepare_full_fixture()
        token = self.page("first", *_IMPORTS)["page"]["next"]
        ver, offset, stamp = token.split(".")
        self.unavailable(f"{ver}.{int(offset) + 1}.{stamp}", *_IMPORTS)
        self.unavailable(token)
        self.unavailable(token, *_IMPORTS, "--direct-import-read-mode", "sequential")
        self.unavailable(token, *_IMPORTS, pins=self.pins[::-1])
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "copy"
            shutil.copytree(self.repo.root, copy)
            self.unavailable(token, *_IMPORTS, root=copy)
        self.repo.put("api.py", b"uncommitted")
        self.assertEqual(self.page(token, *_IMPORTS)["page"]["start"], int(offset))

    def test_zero_eligible_rows_is_last_page_not_an_acceptance(self):
        self.prepare_full_fixture()
        base, result = self.pins
        # The current HEAD differs from the explicitly requested base→base comparison.
        self.assertNotEqual(base, result)
        self.assertEqual(self.repo.git("rev-parse", "HEAD"), result)
        value = self.page("first", pins=(base, base))
        self.assertEqual(value["page"], {"eligible": 0, "shown": 0, "start": 0, "rows": [], "next": None})
        self.assertEqual(value["authorization"], "not_evaluated")
        self.assertEqual(value["acceptance"], "not_evaluated")

    def test_changed_tail_rejected_even_when_all_visible_rows_and_counts_match(self):
        self.prepare_full_fixture()
        from project_controller.git_change_inventory import TreePythonFile

        listing = LocalGit.python_files

        def missing_entry(path):
            def read(repo, tree):
                return [TreePythonFile(f.path, None) if f.path == path else f for f in listing(repo, tree)]
            return read

        with patch.object(LocalGit, "python_files", missing_entry(self.paths[-1])):
            first = self.page("first", *_IMPORTS)
        token = first["page"]["next"]
        with patch.object(LocalGit, "python_files", missing_entry(self.paths[-2])):
            other = self.page("first", *_IMPORTS)
            self.assertEqual(other["python_scan"], first["python_scan"])
            self.assertEqual(other["page"]["rows"], first["page"]["rows"])
            self.unavailable(token, *_IMPORTS)

    def test_same_root_with_replaced_git_metadata_is_a_different_observation(self):
        self.prepare_full_fixture()
        token = self.page("first", *_IMPORTS)["page"]["next"]
        with tempfile.TemporaryDirectory() as directory:
            saved = Path(directory) / "old-admin"
            shutil.move(str(self.repo.root / ".git"), saved)
            shutil.copytree(saved, self.repo.root / ".git")
            self.unavailable(token, *_IMPORTS)

    def test_bare_repository_pages_and_inventory_failure(self):
        self.prepare_full_fixture()
        with tempfile.TemporaryDirectory() as directory:
            bare = Path(directory) / "bare"
            self.repo.git("clone", "--quiet", "--bare", "--no-hardlinks", str(self.repo.root), str(bare))
            first = self.page("first", root=bare)
            second = self.page(first["page"]["next"], root=bare)
            self.assertEqual(second["page"]["start"], first["page"]["shown"])
        with patch.object(LocalGit, "changes", side_effect=InventoryError("internal detail")):
            code, raw, err = self.call(*_CONTEXT, "--manifest-page", "first")
        self.assertEqual((code, json.loads(raw)["status"], err), (4, "unavailable", ""))
        self.assertNotIn("rows", raw)

    def test_invalid_cli_tokens_never_reach_git_or_error_text(self):
        page = ("--manifest-page", "first")
        for flags in ([*page], [*_CONTEXT, *page, *page],
                      [*_CONTEXT, "--manifest-page", "../hidden/input"], [*_CONTEXT, "--manifest-page", "x" * 2048],
                      [*_CONTEXT, "--manifest-page", "v1.001." + "a" * 64],
                      [*_CONTEXT, *_IMPORTS, "--compare-context-parse-reuse", *page],
                      [*_CONTEXT, *_IMPORTS, "--with-static-calls", *page]):
            with self.subTest(flags=flags), patch("project_controller.git_change_inventory._run_git") as git:
                code, raw, err = self.call(*flags, root="unread", pins=("a" * 40, "b" * 40))
                self.assertEqual((code, raw), (2, ""))
                self.assertNotIn("hidden/input", err)
                self.assertNotIn("x" * 30, err)
                git.assert_not_called()


class BoundedPageTests(unittest.TestCase):
    def test_a_row_that_cannot_fit_never_advances_or_reports_empty_success(self):
        from project_controller.context_manifest import ManifestSnapshot
        from project_controller.manifest_pages import _render_page, parse_page

        rows = [{"source": "changed", "path": "я" * 800, "reason": "analyzed"}]
        with self.assertRaises(InventoryError):
            _render_page(ManifestSnapshot({}, rows), parse_page("first"), "a" * 64)
