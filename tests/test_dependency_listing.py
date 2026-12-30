"""Map-specific tree listing boundaries on real, pinned Git objects."""

import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from project_controller import dependency_listing, dependency_map
from project_controller import git_change_inventory as inventory
from project_controller.dependency_listing import observe_listing
from project_controller.dependency_metadata import DependencyLimit
from project_controller.git_change_inventory import InventoryError, LocalGit


@unittest.skipUnless(shutil.which("git"), "Git is required for pinned tree tests")
class DependencyListingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.git("init", "-q")
        self.data = self.git("hash-object", "-w", "--stdin", data=b"def kept(): pass\n").strip()
        ignored = self.git("hash-object", "-w", "--stdin", data=b"not Python").strip()
        self.prefix = b"100644 blob " + ignored + b"\t"

    def git(self, *args, data=b""):
        return subprocess.run(["git", *args], input=data, cwd=self.root, capture_output=True, check=True).stdout

    def commit(self, tree, *args):
        return self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit-tree", tree, "-m", "fixture", *args).decode().strip()

    def listing(self, non_python, pad=0):
        names = [f"file{i:05}.txt".encode() for i in range(non_python)]
        names[-1] += b"x" * pad
        rows = [self.prefix + name for name in names] + [b"100644 blob " + self.data + b"\tok.py"]
        tree = self.git("mktree", "-z", data=b"\0".join(rows) + b"\0").decode().strip()
        return tree, len(self.git("ls-tree", "-r", "-z", "--full-tree", tree, "--"))

    def check_tree(self, tree):
        repository = LocalGit(str(self.root))
        with patch.object(repository, "blobs", wraps=repository.blobs) as reads:
            files, counts, metrics = dependency_map._scan(repository, tree, None)
        reads.assert_called_once_with((self.data.decode(),), dependency_map.MAX_SOURCE_BYTES)
        self.assertEqual([(r["path"], r["status"]) for r in files], [("ok.py", "parsed")])
        self.assertEqual(counts, {"total": 1, "filtered": 0, "omitted": 0})
        self.assertEqual(metrics["parsed"], 1)
        dependency_map._confirm_prior_listing(repository, {"tree": tree, "files": files, "counts": counts})

    def test_pinned_large_tree_before_filter(self):
        tree, length = self.listing(4500)
        self.assertEqual(length, 301559)
        previous = self.commit(tree)
        empty = self.git("mktree", data=b"").decode().strip()
        head = self.commit(empty, "-p", previous)
        self.git("update-ref", "HEAD", head)
        self.assertNotEqual(LocalGit(str(self.root)).tree(head), tree)
        self.assertEqual(LocalGit(str(self.root)).tree(previous), tree)
        # This separate quick-context contract remains bounded by aggregate bytes.
        with self.assertRaises(InventoryError):
            LocalGit(str(self.root)).python_files(tree)
        self.check_tree(tree)

    def test_aggregate_boundary_is_not_end_of_map(self):
        for size in (262143, 262144, 262145):
            with self.subTest(size=size):
                count, padding = divmod(size-59, 67)
                tree, length = self.listing(count, padding)
                self.assertEqual(length, size)
                self.check_tree(tree)

    def test_real_tree_513th_alias_not_parsed_and_non_regulars_never_read(self):
        blob = b"100644 blob " + self.data + b"\t"
        nested = self.git("mktree", "-z", data=blob + b"__init__.py\0").strip()
        records = [blob + f"m{i:03}.py".encode() for i in range(509)] + [
            b"120000 blob " + self.data + b"\tlink.py",
            b"160000 commit " + b"1"*40 + b"\tsub.py",
            blob + b"z.py", b"040000 tree " + nested + b"\tz", self.prefix + b"z-plain",
            self.prefix + b"z.opaque-\xff", self.prefix + "ёлка.txt".encode()]
        tree = self.git("mktree", "--missing", "-z", data=b"\0".join(records) + b"\0").decode().strip()
        commit = self.commit(tree)
        repo = LocalGit(str(self.root))
        with patch.object(repo, "blobs", wraps=repo.blobs) as reads:
            files, counts, metrics = dependency_map._scan(repo, tree, None)
        self.assertEqual({oid for args, _ in reads.call_args_list for oid in args[0]}, {self.data.decode()})
        self.assertEqual(counts, {"total": 513, "filtered": 0, "omitted": 1})
        rows = {r["path"]: r for r in files}
        self.assertFalse(rows["z.py"]["unique_module"])
        self.assertNotIn("z/__init__.py", rows)
        self.assertEqual([rows[p]["status"] for p in ("link.py", "sub.py")], ["unsupported", "unsupported"])
        self.assertEqual(metrics["parse_attempts"], 510)
        dependency_map._confirm_prior_listing(repo, {"tree": tree, "files": files, "counts": counts})
        report, _ = dependency_map._report(commit, tree, None, None, files, counts, metrics, [], 0, True,
                                           "z/__init__.py", None)
        self.assertEqual(report["status"], "incomplete")
        self.assertIn("focus_not_observed", report["unexamined_regions"])


class MapStreamTests(unittest.TestCase):
    prefix = b"100644 blob " + b"a"*40 + b"\t"

    def read(self, raw):
        return observe_listing(io.BytesIO(raw), 512)

    def test_invalid_framing_paths_and_metadata_even_when_not_python(self):
        good = self.prefix + b"a.py\0"
        for raw in (b"\0", self.prefix + b"\0", good[:-1], good + self.prefix + b"z.txt",
                    good + good, good + self.prefix + b"0.txt\0", self.prefix + b"/a.txt\0",
                    self.prefix + b"a/../b.txt\0", self.prefix + b"./b.txt\0",
                    self.prefix + b"a//b.txt\0", good + b"broken\tz.txt\0",
                    b"040000 tree " + b"a"*40 + b"\tz.txt\0",
                    b"160000 blob " + b"a"*40 + b"\tz.txt\0",
                    b"100644 blob " + b"0"*40 + b"\tz.txt\0",
                    b"100644 blob " + b"\xff"*40 + b"\tz.txt\0", self.prefix + b"z\xff.py\0"):
            with self.subTest(row=raw[:90]), self.assertRaises(ValueError):
                self.read(raw)
        self.assertEqual(self.read(b"").total, 0)
        self.assertEqual(self.read(good + self.prefix + b"z\xff.txt\0").total, 1)

    def test_record_and_chunk_boundaries_including_terminator(self):
        cap = 256*1024
        for size in (65535, 65536, 65537, cap-1, cap, cap+1):
            row = self.prefix + b"a"*(size - len(self.prefix) - 1) + b"\0"
            with self.subTest(size=size):
                if size > cap:
                    with self.assertRaises(DependencyLimit):
                        self.read(row)
                else:
                    self.assertEqual(self.read(row + self.prefix + b"z.py\0").total, 1)

    def test_byte_path_boundaries_filters_and_count_limit(self):
        paths = [b"a"*508+b".py", b"b"*509+b".py", b"c"*508+"яя".encode()+b".py",
                 b"d"*510+b".py", b"e\t.py", b"secrets/info.py", b"zz.py"]
        stream = b"".join(self.prefix + p + b"\0" for p in paths)
        result = self.read(stream)
        self.assertEqual([row.path.encode() for row in result.selected], [paths[0], paths[1], paths[-1]])
        self.assertEqual((result.total, result.filtered), (7, 4))
        with patch.object(dependency_listing, "_PYTHON_ROWS", 7):
            self.assertEqual(self.read(stream).total, 7)
            with self.assertRaises(DependencyLimit):
                self.read(stream + self.prefix + b"zzz.py\0")

    def child_reader(self, script, consume, seconds=4):
        # A controlled test producer (not Git); exercise real pipe/exit/timeout handling.
        children = []
        popen = subprocess.Popen
        def start(_cmd, **kwargs):
            proc = popen([sys.executable, "-B", "-c", script], **kwargs)
            children.append(proc)
            return proc
        try:
            with patch.object(inventory.subprocess, "Popen", side_effect=start):
                return inventory._consume_git("git", Path.cwd(), (), consume, monotonic() + seconds)
        finally:
            self.assertEqual(len(children), 1)
            self.assertIsNotNone(children[0].poll())
            self.assertTrue(children[0].stdout.closed)

    def test_partial_nonzero_slow_and_interrupted_producer_never_commits(self):
        def read(stream):
            return observe_listing(stream, 512)
        complete = 'import sys; sys.stdout.buffer.write(' + repr(self.prefix+b"a.py\0") + '); sys.exit(7)'
        with self.assertRaises(InventoryError):
            self.child_reader(complete, read)
        with self.assertRaisesRegex(InventoryError, "deadline"):
            self.child_reader("import sys,time; print('partial', end='', flush=True); time.sleep(20)", read, 0.3)
        def cancel(stream):
            stream.read(1)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.child_reader("import time; print('a', flush=True); time.sleep(20)", cancel)

    def test_interruption_after_submit_kills_producer_before_join(self):
        children = []
        popen = subprocess.Popen
        submit = inventory.ThreadPoolExecutor.submit

        def start(_cmd, **kwargs):
            proc = popen([sys.executable, "-B", "-c", "import time; time.sleep(1.7)"], **kwargs)
            children.append(proc)
            return proc

        def interrupted(reader, consumer, stream):
            submit(reader, consumer, stream)
            raise KeyboardInterrupt

        with (patch.object(inventory.subprocess, "Popen", side_effect=start),
              patch.object(inventory.ThreadPoolExecutor, "submit", new=interrupted),
              self.assertRaises(KeyboardInterrupt)):
            inventory._consume_git("git", Path.cwd(), (), lambda stream: observe_listing(stream, 512),
                                   monotonic() + 0.2)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())
        self.assertTrue(children[0].stdout.closed)
        self.assertNotEqual(children[0].returncode, 0, "producer exited naturally before executor was joined")

    def test_root_recheck_before_source_reads(self):
        repository = object.__new__(LocalGit)
        repository.root = Path.cwd()
        repository.executable = "git"
        repository.deadline = monotonic() + 8
        from unittest.mock import Mock
        repository._root_check = Mock(side_effect=[None, InventoryError("root changed")])
        def produce(_git, _root, args, consume, _deadline):
            self.assertEqual(args, ("ls-tree", "-r", "-z", "--full-tree", "1"*40, "--"))
            return consume(io.BytesIO(self.prefix + b"ok.py\0"))
        with (patch.object(inventory, "_consume_git", side_effect=produce),
              patch.object(repository, "blobs", side_effect=AssertionError("premature blob read")),
              self.assertRaisesRegex(InventoryError, "root changed")):
            dependency_map._scan(repository, "1"*40, None)
        self.assertEqual(repository._root_check.call_count, 2)
