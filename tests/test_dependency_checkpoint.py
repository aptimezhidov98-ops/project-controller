"""Restart a pinned file analysis without exposing a partial graph."""

import json
import os
import unittest
from concurrent.futures import CancelledError
from threading import Event
from unittest.mock import patch

import test_dependency_inventory as fixture

from project_controller import dependency_checkpoint as checkpoint
from project_controller import dependency_map
from project_controller.dependency_metadata import canonical, sha
from project_controller.git_change_inventory import LocalGit


@unittest.skipUnless(fixture.git_fixture.GIT, "Git is required for analysis checkpoints")
class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.setup_repository()
        self.pin = self.t.save(self.t.commit(self.t.ordinary(5)))

    def setup_repository(self):
        self.t = fixture.InventoryTests()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.state = self.t.state

    def steps(self, previous=None, *, pin=None, count=2, profile="compact", cancel=None):
        return checkpoint.analysis_steps(self.t.root, str(self.state), pin or self.pin, previous=previous,
                                         files_per_step=count, profile=profile, cancel=cancel)

    def index(self, progress):
        return json.loads((self.state / f"dependency-checkpoint-{progress.digest}.json").read_bytes())

    def part(self, part):
        return self.state / f"dependency-facts-{part['copy']}-{part['sha256']}.json"

    def rows(self, progress):
        return [row for part in self.index(progress)["parts"] for row in json.loads(self.part(part).read_bytes())]

    def test_interruption_and_restart_match_clean_scan_without_reparsing_prefix(self):
        steps = self.steps()
        first = next(steps)
        self.assertEqual((first.next_file, first.complete), (2, False))
        with patch.object(dependency_map, "parse_file", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            next(steps)
        parse = dependency_map.parse_file
        with patch.object(dependency_map, "parse_file", wraps=parse) as called:
            last = list(self.steps(first.digest))
            self.assertEqual([p.next_file for p in last], [4, 5])
            self.assertEqual([c.args[0] for c in called.call_args_list], ["f002.py", "f003.py", "f004.py"])
        self.assertTrue(last[-1].complete)
        self.assertEqual(self.rows(last[-1]), dependency_map._scan(LocalGit(self.t.root), self.pin.tree, None)[0])
        with patch.object(LocalGit, "blobs", side_effect=AssertionError("unexpected source reads")):
            self.assertEqual(list(self.steps(last[-1].digest)), [last[-1]])

    def test_cancellation_between_files_keeps_completed_prefix(self):
        cancel = Event()
        parse = dependency_map.parse_file

        def pause(*args, **kwargs):
            cancel.set()
            return parse(*args, **kwargs)

        with patch.object(dependency_map, "parse_file", side_effect=pause):
            first, = self.steps(cancel=cancel)
        self.assertEqual(first.next_file, 1)
        with self.assertRaises(CancelledError):
            next(self.steps(first.digest, cancel=cancel))
        self.assertTrue(list(self.steps(first.digest))[-1].complete)

    def test_wrong_version_profile_or_digest_rejected_before_source_reads(self):
        first = next(self.steps())
        other = self.t.repo.git("commit-tree", self.pin.tree, "-m", "same tree, different commit")
        changed = self.t.save(other)
        with patch.object(LocalGit, "blobs", side_effect=AssertionError("unexpected source reads")):
            for step in (self.steps(first.digest, pin=changed), self.steps(first.digest, profile="broad"),
                         self.steps("0"*64), self.steps(profile="unknown"), self.steps(count=True),
                         self.steps(count=0), self.steps(count=513)):
                with self.assertRaises((ValueError, FileNotFoundError)):
                    next(step)

    def test_middle_part_corruption_repairs_only_affected_rows(self):
        last = list(self.steps())[-1]
        parts = self.index(last)["parts"]
        expected = self.rows(last)
        damaged = self.part(parts[1])
        damaged.write_bytes(b"[]")
        parse = dependency_map.parse_file
        with patch.object(dependency_map, "parse_file", wraps=parse) as called:
            repaired, = self.steps(last.digest)
            self.assertEqual([c.args[0] for c in called.call_args_list], ["f002.py", "f003.py"])
        self.assertEqual(self.rows(repaired), expected)
        self.assertNotEqual(last.digest, repaired.digest)
        self.assertEqual(damaged.read_bytes(), b"[]")
        self.part(parts[0]).unlink()
        restored, = self.steps(repaired.digest)
        self.assertEqual(self.rows(restored), expected)

    def test_untrusted_index_cannot_skip_repeat_or_miscount(self):
        last = list(self.steps())[-1]
        def duplicate(index):
            index["parts"][1] = index["parts"][0]
        def swap(index):
            index["parts"][:2] = index["parts"][1::-1]
        for alter in (duplicate, swap, lambda v: v.update(next_file=4), lambda v: v.update(schema_version=True),
                      lambda v: v["counts"].update(parsed=4), lambda v: v["parts"][0].update(count=True),
                      lambda v: v["parts"][0].update(size=1), lambda v: v["parts"][0].update(copy="../../bad")):
            index = self.index(last)
            alter(index)
            data = canonical(index)
            dest = self.state / f"dependency-checkpoint-{sha(data)}.json"
            dest.touch(mode=0o600)
            dest.write_bytes(data)
            with self.subTest(alter=alter), self.assertRaises(ValueError):
                next(self.steps(sha(data)))

    def test_omissions_and_failures_are_explicit_and_never_coverage(self):
        bad = self.t.git_bytes("hash-object", "-w", "--stdin", data=b"def ???")
        commit = self.t.commit(self.t.ordinary(1) + [self.t.prefix + b"secrets.py",
                               b"120000 blob "+self.t.oid+b"\tlink.py", b"100644 blob "+bad+b"\tbad.py",
                               b"100644 blob "+b"1"*40+b"\tmissing.py"])
        last = list(self.steps(pin=self.t.save(commit)))[-1]
        index = self.index(last)
        self.assertEqual((last.complete, last.next_file), (True, 4))
        self.assertEqual(index["counts"], dict(parsed=1, unparsed=1, unreadable=1, unsupported=1, filtered=1))
        self.assertEqual(sum(index["skip_reasons"].values()), 4)
        self.assertFalse(any(b"secrets.py" in data for data in self.t.contents().values()))

    def test_late_file_and_global_ambiguity_across_inventory_pages(self):
        nested = self.t.tree([self.t.prefix+b"__init__.py"]).encode()
        entries = self.t.ordinary(511)+[self.t.prefix+b"z.py", b"040000 tree "+nested+b"\tz"]
        pin = self.t.save(self.t.commit(entries))
        first = next(self.steps(pin=pin, count=512, profile="broad"))
        last, = self.steps(first.digest, pin=pin, profile="broad")
        rows = self.rows(last)
        self.assertEqual(len(rows), 513)
        self.assertEqual([r["path"] for r in rows[-2:]], ["z.py", "z/__init__.py"])
        self.assertFalse(any(r["unique_module"] for r in rows[-2:]))

    def test_budget_boundary_carries_next_entry_and_rejects_no_progress(self):
        rows = self.rows(next(self.steps()))
        with patch.object(checkpoint, "_MAX_BYTES", len(canonical(rows))):
            progress = list(self.steps(count=5))
            self.assertEqual([p.next_file for p in progress], [2, 4, 5])
            self.assertEqual([r["path"] for r in self.rows(progress[-1])], [f"f{i:03}.py" for i in range(5)])
        with patch.object(checkpoint, "_MAX_BYTES", len(canonical(rows[:1]))-1), self.assertRaises(ValueError):
            next(self.steps())

    def test_empty_and_fully_filtered_inputs_finish_without_source_reads(self):
        for entries in ([], [self.t.prefix+b"secrets.py"]):
            pin = self.t.save(self.t.commit(entries))
            with patch.object(LocalGit, "blobs", side_effect=AssertionError("unexpected source reads")):
                last, = self.steps(pin=pin)
                self.assertEqual((last.complete, last.next_file), (True, 0))
                self.assertEqual(self.index(last)["counts"]["filtered"], len(entries))
                self.assertEqual(self.rows(last), [])
                self.assertEqual(list(self.steps(last.digest, pin=pin)), [last])

    def test_changed_part_blocks_publication_and_restart_uses_trusted_bytes(self):
        steps = self.steps()
        first = next(steps)
        original = self.part(self.index(first)["parts"][0])
        data = original.read_bytes()
        original.write_bytes(data+b" ")
        with self.assertRaises(ValueError):
            next(steps)
        self.assertEqual(len(list(self.state.glob("dependency-checkpoint-*.json"))), 1)
        with patch.object(LocalGit, "blobs", return_value={self.t.oid.decode(): None}), self.assertRaises(ValueError):
            next(self.steps(first.digest))
        repaired = list(self.steps(first.digest))[-1]
        self.assertEqual(self.part(self.index(repaired)["parts"][0]).read_bytes(), data)
        self.assertEqual(original.read_bytes(), data+b" ")
        self.assertEqual(self.rows(list(self.steps())[-1]), self.rows(repaired))

    def test_unsafe_replacement_and_changed_inventory_are_rejected(self):
        first = next(self.steps())
        part = self.part(self.index(first)["parts"][0])
        if os.name == "posix":
            original = part.read_bytes()
            part.chmod(0o644)
            part.write_bytes(original+b" ")
            with patch.object(LocalGit, "blobs", side_effect=AssertionError("non-private repair")), self.assertRaises(ValueError):
                next(self.steps(first.digest))
            part.chmod(0o600)
            part.write_bytes(original)
        os.link(part, self.state / "shared.json")
        with patch.object(LocalGit, "blobs", side_effect=AssertionError("unsafe repair")), self.assertRaises(ValueError):
            next(self.steps(first.digest))
        (self.state / "shared.json").unlink()
        inv = self.t.opened(self.pin)
        self.t.artifact(inv.parts[0]).write_bytes(b"[]")
        with patch.object(LocalGit, "blobs", side_effect=AssertionError("stale inventory")), self.assertRaises(ValueError):
            next(self.steps(first.digest))

    def test_reordered_valid_facts_do_not_match_inventory_even_with_new_digest(self):
        first = next(self.steps())
        index = self.index(first)
        part = index["parts"][0]
        data = canonical(self.rows(first)[::-1])
        part["sha256"] = sha(data)
        self.part(part).touch(mode=0o600)
        self.part(part).write_bytes(data)
        forged = canonical(index)
        path = self.state / f"dependency-checkpoint-{sha(forged)}.json"
        path.touch(mode=0o600)
        path.write_bytes(forged)
        with patch.object(LocalGit, "blobs", side_effect=AssertionError("unexpected source reads")), self.assertRaises(ValueError):
            next(self.steps(sha(forged)))
