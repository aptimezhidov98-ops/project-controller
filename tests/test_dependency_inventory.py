"""Private inventory pages, independent of the legacy dependency-map CLI."""

import io
import json
import shutil
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import test_dependency_map as map_fixture
import test_diff_coverage as git_fixture

from project_controller import dependency_inventory as inventory
from project_controller import dependency_map
from project_controller.dependency_metadata import canonical, sha
from project_controller.git_change_inventory import InventoryError, LocalGit


@unittest.skipUnless(git_fixture.GIT, "Git is required for pinned inventories")
class InventoryTests(unittest.TestCase):
    def setUp(self):
        fixture = map_fixture.DependencyMapTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.fixture = fixture
        self.repo, self.state = fixture.repo, fixture.state
        self.root = str(self.repo.root)
        self.oid = self.repo.git("rev-parse", fixture.base + ":pkg/core.py").encode()
        self.prefix = b"100644 blob " + self.oid + b"\t"

    def git_bytes(self, *args, data=b""):
        return subprocess.check_output((git_fixture.GIT, *args), cwd=self.root, input=data, timeout=10).strip()

    def tree(self, rows):
        tree = self.git_bytes("mktree", "--missing", "-z", data=b"".join(row + b"\0" for row in rows))
        return tree.decode()

    def commit(self, rows):
        return self.repo.git("commit-tree", self.tree(rows), "-m", "inventory fixture")

    def ordinary(self, count):
        return [self.prefix + f"f{i:03}.py".encode() for i in range(count)]

    def save(self, commit):
        return inventory.save_inventory(self.root, str(self.state), commit)

    def opened(self, pin):
        return inventory.open_inventory(self.root, str(self.state), pin)

    def contents(self):
        return {p.name: p.read_bytes() for p in self.state.iterdir()}

    def manifest(self, pin):
        return self.state / f"{inventory._MANIFEST}-{pin.digest}.json"

    def artifact(self, part):
        return self.state / f"{inventory._PART}-{part.sha256}.json"

    def test_exact_sorted_511_512_513_and_no_default_map_change(self):
        for count, page_sizes in ((0, []), (511, [511]), (512, [512]), (513, [512, 1])):
            with self.subTest(count=count):
                commit = self.commit(self.ordinary(count))
                git = LocalGit(self.root)
                tree = git.tree(commit)
                before = dependency_map._map_listing(git, tree)
                save = LocalGit.read_map_tree
                with (patch.object(LocalGit, "read_map_tree", autospec=True, side_effect=save) as listing,
                      patch.object(LocalGit, "blob", side_effect=AssertionError("unexpected source read")),
                      patch.object(LocalGit, "blobs", side_effect=AssertionError("unexpected source read"))):
                    pin = self.save(commit)
                    listing.assert_called_once()
                    reopened = self.opened(pin)
                    rows = [row for i in range(len(reopened.parts)) for row in reopened.page(i)]
                    listing.assert_called_once()  # No second full listing for readback/page retrieval.
                self.assertEqual(len(rows), count)
                self.assertEqual([row["path"] for row in rows], [f"f{i:03}.py" for i in range(count)])
                self.assertEqual([p.count for p in reopened.parts], page_sizes)
                self.assertEqual((reopened.total, reopened.filtered), (count, 0))
                self.assertEqual(before, dependency_map._map_listing(git, tree))
                self.assertEqual(len(before.selected), min(512, count))

    def test_large_mixed_historical_tree_global_conflict_and_no_redacted_paths(self):
        nested = self.tree([self.prefix + b"__init__.py"]).encode()
        raw = self.ordinary(509) + [self.prefix + f"text{i:05}.txt".encode() for i in range(4500)] + [
            b"120000 blob "+self.oid+b"\tlink.py",
            b"160000 commit "+b"1"*40+b"\tsub.py",
            self.prefix+b"z.py", b"040000 tree "+nested+b"\tz",
            self.prefix+b"secrets.py", self.prefix+b"z\xff.txt"]
        commit = self.commit(raw)
        pin = self.save(commit)
        result = self.opened(pin)
        self.assertEqual((result.total, result.filtered), (514, 1))
        first, last = result.page(0), result.page(1)
        self.assertEqual(first[-1], {"path": "z.py", "blob": self.oid.decode(), "unique_module": False})
        self.assertEqual(last, [{"path": "z/__init__.py", "blob": self.oid.decode(), "unique_module": False}])
        self.assertEqual([r["blob"] for r in first if r["path"] in ("link.py", "sub.py")], [None, None])
        self.assertFalse(any(b"secrets.py" in data or b"text00000.txt" in data for data in self.contents().values()))

    def test_byte_bounded_pages_with_long_utf8_names(self):
        # Dense supplementary Unicode expands to three times its UTF-8 bytes.
        names = [f"f{i:03}" + "𐐀"*126 + ".py" for i in range(512)]
        self.assertTrue(all(len(name.encode()) <= 512 for name in names))
        commit = self.commit([self.prefix + name.encode() for name in names])
        pin = self.save(commit)
        result = self.opened(pin)
        self.assertGreater(len(result.parts), 1)
        self.assertEqual([row["path"] for i in range(len(result.parts)) for row in result.page(i)], names)
        self.assertTrue(all(p.size == self.artifact(p).stat().st_size <= 512*1024 and p.count <= 512
                            for p in result.parts))

    def test_page_rejects_non_integer_or_out_of_range_before_read(self):
        opened = self.opened(self.save(self.commit(self.ordinary(513))))
        with patch.object(inventory, "_confirm_stamps") as confirm:
            for index in (False, True, 0.0, 1.0, "0", None, -1, 2):
                with self.subTest(index=index), self.assertRaises(ValueError):
                    opened.page(index)
            confirm.assert_not_called()
        self.assertEqual(opened.page(0)[0]["path"], "f000.py")
        self.assertEqual(opened.page(1)[0]["path"], "f512.py")

    def test_damaged_spool_never_publishes_corrupted_rows(self):
        prior = self.save(self.commit(self.ordinary(1)))
        original = self.contents()
        commit = self.commit(self.ordinary(513))

        class Damaged(io.BytesIO):
            def __init__(self, change):
                super().__init__()
                self.change = change

            def seek(self, offset, whence=0):
                data = self.getvalue()
                super().seek(0)
                self.truncate(0)
                self.write(self.change(data))
                return super().seek(offset, whence)

        # Force multiple input blocks and output pages, including a late substitution.
        cases = {
            "first": lambda data: data.replace(b"f000.py", b"evil.py"),
            "later": lambda data: data.replace(b"f400.py", b"evil.py"),
            "short": lambda data: data[:-1],
            "extra": lambda data: data + b" ",
        }
        for label, damage in cases.items():
            with (self.subTest(case=label), patch.object(inventory, "_PAGE_BYTES", 8192),
                  patch.object(inventory, "TemporaryFile", return_value=Damaged(damage))):
                with self.assertRaises(ValueError):
                    self.save(commit)
                self.assertFalse(any(b"evil.py" in data for data in self.contents().values()))
                self.assertEqual(list(self.state.glob(f"{inventory._MANIFEST}-*.json")), [self.manifest(prior)])
                self.assertEqual({name: self.contents()[name] for name in original}, original)
                self.assertEqual(self.opened(prior).total, 1)
        self.assertEqual(self.opened(self.save(commit)).total, 513)

    def test_bad_eof_and_cancel_or_publish_failure_preserve_previous_manifest(self):
        pin = self.save(self.commit(self.ordinary(1)))
        original = self.contents()
        commit = self.commit(self.ordinary(513))
        def incomplete(repo, tree, consume):
            return consume(io.BytesIO(self.prefix+b"ok.py\0"+self.prefix+b"z.txt"))
        def cancelled(repo, tree, consume):
            consume(io.BytesIO(self.prefix+b"ok.py\0"))
            raise KeyboardInterrupt
        for reader, error in ((incomplete, InventoryError), (cancelled, KeyboardInterrupt)):
            with (patch.object(LocalGit, "read_map_tree", new=reader), self.assertRaises(error)):
                self.save(commit)
            self.assertEqual(self.contents(), original)
        publish = inventory._publish
        def fail_manifest(binding, scope, data, prefix, pins, **options):
            if prefix == inventory._MANIFEST:
                raise KeyboardInterrupt
            return publish(binding, scope, data, prefix, pins, **options)
        with (patch.object(inventory, "_publish", new=fail_manifest), self.assertRaises(KeyboardInterrupt)):
            self.save(commit)
        self.assertEqual(list(self.state.glob(f"{inventory._MANIFEST}-*.json")), [self.manifest(pin)])
        self.assertEqual({name: self.contents()[name] for name in original}, original)
        self.assertEqual(self.opened(pin).total, 1)

    def test_part_changed_before_manifest_cannot_confirm_publication(self):
        pin = self.save(self.commit(self.ordinary(1)))
        original = self.contents()
        commit = self.commit(self.ordinary(513))
        publish = inventory._publish
        def tamper(binding, scope, data, prefix, pins, **options):
            if prefix == inventory._MANIFEST:
                path = Path(pins[-1][0])
                path.write_bytes(path.read_bytes() + b" ")
            return publish(binding, scope, data, prefix, pins, **options)
        with (patch.object(inventory, "_publish", new=tamper), self.assertRaises(ValueError)):
            self.save(commit)
        self.assertEqual(list(self.state.glob(f"{inventory._MANIFEST}-*.json")), [self.manifest(pin)])
        self.assertEqual({name: self.contents()[name] for name in original}, original)

    def test_pins_corruption_and_changed_physical_inputs_are_rejected(self):
        pin = self.save(self.commit(self.ordinary(513)))
        result = self.opened(pin)
        different = self.commit(self.ordinary(1))
        for wrong in (replace(pin, commit=different), replace(pin, digest="1"*64), replace(pin, binding="1"*64)):
            with self.subTest(pin=wrong), self.assertRaises((ValueError, OSError)):
                self.opened(wrong)
        # Exact content copied to another physical state directory is not the same input.
        other = self.state.parent / "other"
        shutil.copytree(self.state, other)
        with self.assertRaises(ValueError):
            inventory.open_inventory(self.root, str(other), pin)
        part = self.artifact(result.parts[1])
        part.write_bytes(part.read_bytes()[:-1])
        with self.assertRaises(ValueError):
            self.opened(pin)
        with self.assertRaises(ValueError):
            result.page(1)
        with self.assertRaises(ValueError):
            result.confirm()

    def test_manifest_duplicate_invalid_counts_and_wrong_page_order_are_rejected(self):
        pin = self.save(self.commit(self.ordinary(513)))
        raw = self.manifest(pin).read_bytes()
        for mode in ("duplicate", "count", "order", "malformed"):
            with self.subTest(mode=mode):
                data = json.loads(raw)
                if mode == "duplicate":
                    data["parts"][1] = data["parts"][0]
                    data["total"] = 1024
                elif mode == "count":
                    data["total"] += 1
                elif mode == "order":
                    data["parts"].reverse()
                else:
                    data["parts"][0]["count"] = True
                malformed = canonical(data)
                repin = replace(pin, digest=sha(malformed))
                self.manifest(repin).write_bytes(malformed)
                self.manifest(repin).chmod(0o600)
                # Synthetic malformed data for structural tests does not establish trusted provenance.
                with self.assertRaises(ValueError):
                    self.opened(repin)

    def test_page_read_has_byte_bound_and_uses_verified_manifest_only(self):
        pin = self.save(self.commit(self.ordinary(513)))
        result = self.opened(pin)
        with patch.object(inventory, "_read_private", wraps=inventory._read_private) as read:
            self.assertEqual(len(result.page(1)), 1)
            read.assert_called_once_with(result._binding.state,
                                         f"{inventory._PART}-{result.parts[1].sha256}.json", 512*1024)
        with self.assertRaises(ValueError):
            result.page(2)
