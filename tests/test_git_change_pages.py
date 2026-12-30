"""One complete comparison of pinned commits across multiple provisional pages."""

import hashlib
import io
import subprocess
import sys
import unittest
from threading import Event
from unittest.mock import patch

import test_diff_coverage as fixture

from project_controller import git_change_inventory as inventory
from project_controller import git_change_pages as pages
from project_controller.git_change_inventory import (
    InventoryError,
    LocalChangeSet,
    LocalGit,
)


@unittest.skipUnless(fixture.GIT, "Git is required for paged diff tests")
class ChangePagesTests(fixture.LazyDiffRepository, unittest.TestCase):
    def setUp(self):
        self.oid = self.git("hash-object", "-w", "--stdin", data=b"fixture").strip()
        self.base = self.commit([])
        self.repo.git("update-ref", "HEAD", self.base)
        self.seen = []

    def git(self, *args, data=b""):
        return subprocess.check_output((fixture.GIT, *args), cwd=self.repo.root, input=data, timeout=10)

    def commit(self, names):
        data = b"".join(b"100644 blob " + self.oid + b"\t" + path + b"\0" for path in names)
        tree = self.git("mktree", "-z", data=data).decode().strip()
        return self.repo.git("commit-tree", tree, "-m", "pinned")

    def raw(self, result):
        return self.git("diff-tree", "-r", "--raw", "--no-abbrev", "--no-commit-id", "--no-renames",
                        "-z", self.base, result, "--")

    def read(self, result, *, visit=None, budget=1024*1024, cancel=None):
        self.seen.clear()
        return pages.visit_change_pages(str(self.repo.root), self.base, result,
                                        visit or self.seen.append, spool_budget=budget, cancel=cancel)

    def check_all(self, names, size=None):
        result = self.commit(names)
        raw = self.raw(result)
        if size is not None:
            self.assertEqual(len(raw), size)
        summary = self.read(result, budget=len(raw))
        self.assertEqual((summary.base_commit, summary.result_commit), (self.base, result))
        self.assertEqual((summary.base_tree, summary.tree),
                         tuple(self.repo.git("rev-parse", sha+"^{tree}") for sha in (self.base, result)))
        self.assertEqual(summary.raw_sha256, hashlib.sha256(raw).hexdigest())
        self.assertEqual((summary.count, summary.raw_bytes), (len(names), len(raw)))
        self.assertEqual([row.path.encode() for page in self.seen for row in page], names)
        self.assertTrue(all(0 < len(page) <= 256 for page in self.seen))
        return result

    def test_path_boundaries_exact_non_head_commits_and_legacy_gate(self):
        for count in (0, 255, 256, 257):
            with self.subTest(count=count):
                result = self.check_all([f"p{i:05}.py".encode() for i in range(count)])
                self.assertEqual([len(page) for page in self.seen], {0: [], 257: [256, 1]}.get(count, [count]))
                repo = LocalGit(str(self.repo.root))
                if count <= 256:
                    self.assertEqual([row for page in self.seen for row in page],
                                     LocalChangeSet.read(repo, self.base, result).changes)
                else:
                    with self.assertRaisesRegex(InventoryError, "256 paths"):
                        LocalChangeSet.read(repo, self.base, result)
                    cli = self.repo.call(self.base, result)
                    self.assertEqual((cli.returncode, cli.stdout), (1, b""))

    def test_independent_byte_boundaries_and_split_records(self):
        names = [f"p{i:05}".encode() for i in range(1024)]
        initial = len(self.raw(self.commit(names)))
        for delta in (-1, 0, 1):
            size = 192*1024 + delta
            common, extra = divmod(size-initial, len(names))
            with self.subTest(delta=delta):
                self.check_all([p+b"x"*(common+(i < extra)) for i, p in enumerate(names)], size)

    def test_mixed_types_and_tree_identity(self):
        self.repo.put("a", b"before")
        self.repo.put("x", b"remove")
        self.base = self.repo.commit()
        self.repo.put("a", b"after")
        (self.repo.root/"x").unlink()
        self.repo.put("z/я.py", b"new")
        result = self.repo.commit()
        self.read(result)
        self.assertEqual([row.status for row in self.seen[0]], ["modified", "deleted", "added"])
        with self.assertRaises(InventoryError):
            self.read(self.repo.git("rev-parse", result+"^{tree}"))
        self.assertFalse(self.seen)

    def test_bad_tail_order_and_duplicate_across_page_never_visit(self):
        result = self.commit([f"p{i:03}".encode() for i in range(257)])
        raw = self.raw(result)
        metadata, path, _ = raw.split(b"\0", 2)
        for data in (raw[:-1], raw+b"\0", raw+metadata+b"\0", raw+b"invalid\0z\0",
                     raw+metadata+b"\0"+path+b"\0", raw+metadata+b"\0a\0",
                     raw+metadata+b"\0z/../x\0", raw+metadata+b"\0"+b"z"*513+b"\0"):
            with self.subTest(end=data[-10:]), patch.object(LocalGit, "read_change_stream",
                    side_effect=lambda *args, data=data: args[2](io.BytesIO(data))), self.assertRaises(InventoryError):
                self.read(result)
            self.assertFalse(self.seen)

    def test_spool_shortage_and_cancel(self):
        result = self.commit([f"p{i:03}".encode() for i in range(257)])
        with self.assertRaises(InventoryError):
            self.read(result, budget=len(self.raw(result))-1)
        self.assertFalse(self.seen)
        cancel = Event()
        def stop(page):
            self.seen.append(page)
            cancel.set()
        with self.assertRaises(InventoryError):
            self.read(result, cancel=cancel, visit=stop)
        self.assertEqual(len(self.seen), 1)
        with self.assertRaises(InventoryError):
            self.read(result, cancel=cancel)
        self.assertFalse(self.seen)

    def test_nonzero_git_after_complete_stream_never_visits(self):
        result = self.commit([b"x"])
        raw = self.raw(result)
        popen = subprocess.Popen
        def start(cmd, **kwargs):
            if "diff-tree" in cmd:
                cmd = [sys.executable, "-B", "-c", f"import sys; sys.stdout.buffer.write({raw!r}); sys.exit(7)"]
            return popen(cmd, **kwargs)
        with patch.object(inventory.subprocess, "Popen", side_effect=start), self.assertRaises(InventoryError):
            self.read(result)
        self.assertFalse(self.seen)

    def test_fragmented_header_and_utf8_paths_include_final_512_byte_name(self):
        names = [b"a", b"b"*510+"я".encode()]
        result = self.commit(names)
        raw = self.raw(result)
        class Fragmented(io.BytesIO):
            def read(self, size):
                return super().read(1)
        with patch.object(LocalGit, "read_change_stream", side_effect=lambda *a: a[2](Fragmented(raw))):
            self.assertEqual(self.read(result).count, 2)
        self.assertEqual([row.path.encode() for row in self.seen[0]], names)

    def test_valid_but_different_spool_and_short_writes_never_return_summary(self):
        result = self.commit([b"a"])
        class Corrupt(io.BytesIO):
            def read(self, size):
                return super().read(size).replace(b"\0a\0", b"\0b\0")
        class Short(io.BytesIO):
            def write(self, data):
                return super().write(data[:-1])
        for stream in (Corrupt(), Short()):
            with patch.object(pages, "TemporaryFile", return_value=stream), self.assertRaises(InventoryError):
                self.read(result)
            self.assertTrue(stream.closed)

    def test_root_or_tree_change_during_replay_prevents_completion(self):
        result = self.commit([b"a"])
        root = pages.bind_local_directory(str(self.repo.root))
        def moved(_page):
            binding.return_value = None
        with patch.object(pages, "bind_local_directory", return_value=root) as binding, self.assertRaisesRegex(
                InventoryError, "root changed"):
            self.read(result, visit=moved)
        with patch.object(LocalGit, "tree", side_effect=["a"*40, "b"*40, "c"*40, "b"*40]), patch.object(
                LocalGit, "read_change_stream", side_effect=lambda *a: a[2](io.BytesIO())), self.assertRaisesRegex(
                InventoryError, "trees changed"):
            self.read(result)

    def test_timeout_and_visitor_failure_discard_entire_operation(self):
        result = self.commit([b"a"])
        with patch.object(pages, "monotonic", return_value=float("inf")), self.assertRaisesRegex(
                InventoryError, "deadline"):
            self.read(result)
        self.assertFalse(self.seen)
        def fail(_page):
            raise OSError("consumer failed")
        with self.assertRaisesRegex(OSError, "consumer failed"):
            self.read(result, visit=fail)

    def test_mode_only_change_and_type_change_share_the_same_comparison(self):
        self.base = self.commit([b"a", b"b"])
        data = b"100755 blob " + self.oid + b"\ta\0" + b"120000 blob " + self.oid + b"\tb\0"
        tree = self.git("mktree", "-z", data=data).decode().strip()
        result = self.repo.git("commit-tree", tree, "-m", "modes")
        self.read(result)
        self.assertEqual([row.status for row in self.seen[0]], ["modified", "type_changed"])
        raw = self.raw(result)
        for bad in (raw.replace(b" T\0", b" M\0"), raw.replace(b"100755", b"100644")):
            with patch.object(LocalGit, "read_change_stream",
                              side_effect=lambda *a, raw=bad: a[2](io.BytesIO(raw))), self.assertRaises(InventoryError):
                self.read(result)
            self.assertFalse(self.seen)
