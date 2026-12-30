"""Publish only the verified graph for this HEAD and this observed selection."""

import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch

import test_dependency_join as fixture
import test_diff_coverage as git_fixture

from project_controller import dependency_publication as pub
from project_controller import dependency_snapshot as snapshot
from project_controller import project_plan_save
from project_controller.dependency_join import build_graph
from project_controller.dependency_metadata import DependencyLimit
from project_controller.project_plan_save import PublicationUnconfirmed

_CRASH = """
import json, os, sys
from project_controller import dependency_publication as pub
from project_controller.dependency_inventory import InventoryPin
from project_controller.dependency_snapshot import GraphPin
root, state, phase = sys.argv[1:]
raw = json.loads(sys.stdin.buffer.read())
pin = GraphPin(**{**raw, "inventory": InventoryPin(**raw["inventory"])})
old = pub.observe_publication(root, state, profile=pin.profile)
move = pub._move
def crash(*args, **kwargs):
    if phase == "before":
        os._exit(71)
    move(*args, **kwargs)
    os._exit(72)
pub._move = crash
pub.publish_graph(root, state, pin, expected=old)
"""


@unittest.skipUnless(git_fixture.GIT, "Git is required for graph publication")
class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.t = fixture.GraphTests()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)
        self.paths = self.t.paths
        self.state = Path(self.paths[1])
        self.pointer = self.state / "dependency-current-v1-compact.json"
        self.facts = self.t.facts(self.t.repo.git("rev-parse", "HEAD"))
        self.pin = self.t.build(self.facts)

    def publish(self, pin, expected=None, **options):
        return pub.publish_graph(*self.paths, pin, expected=expected, **options)

    def observe(self, profile="compact"):
        return pub.observe_publication(*self.paths, profile=profile)

    def rebuild(self):
        return build_graph(*self.paths, self.facts[0], checkpoint=self.facts[1], profile="compact",
                           byte_budget=1 << 20, rebuild=True)

    def test_head_transition_history_and_independent_profiles(self):
        self.assertIsNone(self.observe())
        old = self.publish(self.pin)
        self.assertEqual(self.observe(), old)
        self.assertIsNone(self.observe("broad"))
        self.assertEqual(pub.open_current_graph(*self.paths, trusted=self.pin).pin, self.pin)
        self.assertIsNone(pub.open_current_graph("missing", "missing", trusted=None))
        new = self.t.build(self.t.facts(self.t.project()))
        with self.assertRaisesRegex(ValueError, "HEAD"):
            pub.open_current_graph(*self.paths, trusted=self.pin)
        with self.assertRaisesRegex(ValueError, "HEAD"):
            self.publish(self.pin, old)
        with self.assertRaisesRegex(ValueError, "selection changed"):
            self.publish(new)
        self.assertEqual(self.observe(), old)
        latest = self.publish(new, old)
        self.assertEqual(self.observe(), latest)
        self.assertEqual(self.t.opened(self.pin).pin, self.pin)
        with self.assertRaisesRegex(ValueError, "matching"):
            pub.open_current_graph(*self.paths, trusted=self.pin)

    def test_same_tree_new_commit_during_staging_is_not_the_verified_head(self):
        old = self.publish(self.pin)
        original = self.pin.inventory
        other = self.t.repo.git("commit-tree", original.tree, "-p", original.commit, "-m", "same tree")

        def advance(_):
            self.t.repo.git("update-ref", "HEAD", other, original.commit)

        with (patch.object(pub, "_check_lock_path", side_effect=advance),
              self.assertRaisesRegex(ValueError, "HEAD")):
            self.publish(self.pin, old)
        self.assertEqual(self.observe(), old)
        self.assertEqual(self.t.opened(old.pin).pin, old.pin)

    def test_head_changed_while_reading_pointer_prevents_move(self):
        old = self.publish(self.pin)
        original = self.pin.inventory
        other = self.t.repo.git("commit-tree", original.tree, "-p", original.commit, "-m", "late checkout")
        observe = pub._observe

        def advance(*args):
            result = observe(*args)
            self.t.repo.git("update-ref", "HEAD", other)
            return result

        with (patch.object(pub, "_observe", side_effect=advance),
              self.assertRaisesRegex(ValueError, "HEAD")):
            self.publish(self.pin, old)
        self.assertEqual(self.observe(), old)

    def test_first_selection_never_overwrites_a_late_file(self):
        move = pub._move

        def collide(*args, **kwargs):
            self.pointer.write_bytes(b"other file")
            move(*args, **kwargs)

        with patch.object(pub, "_move", side_effect=collide), self.assertRaises(PublicationUnconfirmed):
            self.publish(self.pin)
        self.assertEqual(self.pointer.read_bytes(), b"other file")

    def test_graph_corruption_requires_explicit_non_destructive_rebuild(self):
        old = self.publish(self.pin)
        page = self.t.opened(self.pin)._pages[0]
        path = self.state / f"{snapshot._PAGE}-{page.digest}.json"
        data = path.read_bytes()
        path.write_bytes(b"!" + data[1:])
        with self.assertRaises(ValueError):
            self.publish(self.pin, old)
        with self.assertRaises(ValueError):
            pub.open_current_graph(*self.paths, trusted=self.pin)
        self.assertEqual(self.observe(), old)
        rebuilt = self.rebuild()
        self.assertEqual(rebuilt.digest, self.pin.digest)
        self.assertNotEqual(rebuilt.copy, self.pin.copy)
        self.publish(rebuilt, old)
        rows = [r for part, _ in pub.open_current_graph(*self.paths, trusted=rebuilt).pages() for r in part]
        self.assertEqual(rows, json.loads(data)["rows"])
        self.assertEqual(path.read_bytes(), b"!" + data[1:])
        for bad in (True, "../x", -1, 2**63):
            with self.assertRaises(ValueError):
                self.t.opened(replace(rebuilt, copy=bad))

    def test_missing_early_page_or_damaged_checkpoint_never_replaces_old_pin(self):
        old = self.publish(self.pin)
        with patch.object(snapshot, "_MAX_EDGES", 2):
            candidate = self.rebuild()
        parts = self.t.opened(candidate)._pages
        self.assertGreater(len(parts), 1)
        (self.state / f"{snapshot._PAGE}-{candidate.copy}-{parts[0].digest}.json").unlink()
        with self.assertRaises(ValueError):
            self.publish(candidate, old)
        facts = next(self.state.glob("dependency-facts-*.json"))
        facts.write_bytes(b"[]")
        with self.assertRaisesRegex(ValueError, "Restore damaged facts"):
            self.publish(self.pin, old)
        self.assertEqual(self.observe(), old)
        self.assertEqual(self.t.opened(old.pin).pin, old.pin)

    def test_disk_short_write_and_cancellation_leave_prior_pointer_and_other_files(self):
        old = self.publish(self.pin)
        for name in ("notes.txt", "journal.json", "budget.sqlite"):
            (self.state / name).write_bytes(b"keep")
        before = {p.name: p.read_bytes() for p in self.state.iterdir() if p.is_file()}
        with patch.object(pub, "disk_usage", return_value=SimpleNamespace(free=0)), self.assertRaises(DependencyLimit):
            self.publish(self.pin, old)
        with patch.object(project_plan_save, "_write_bytes", lambda fd, data: os.write(fd, data[:-1])), self.assertRaises(ValueError):
            self.publish(self.pin, old)
        stop = Event()
        with patch.object(pub, "_check_lock_path", side_effect=lambda _: stop.set()), self.assertRaises(CancelledError):
            self.publish(self.pin, old, cancel=stop)
        self.assertEqual(self.observe(), old)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.state.iterdir() if p.is_file()})

    def test_same_bytes_replacement_and_malformed_selection_are_not_absence(self):
        old = self.publish(self.pin)
        copy = self.state / "other.json"
        copy.write_bytes(self.pointer.read_bytes())
        copy.chmod(0o600)
        os.replace(copy, self.pointer)
        with self.assertRaisesRegex(ValueError, "selection changed"):
            self.publish(self.pin, old)
        self.pointer.write_bytes(b"{}")
        with self.assertRaises(ValueError):
            self.publish(self.pin)
        self.assertEqual(self.pointer.read_bytes(), b"{}")

    def test_two_publishers_staged_together_only_one_wins(self):
        old = self.publish(self.pin)
        ready = Barrier(2, timeout=30)
        check = pub._check_lock_path

        def staged(path):
            check(path)
            ready.wait()

        def run(pin):
            try:
                return self.publish(pin, old)
            except TimeoutError:
                return None
            except ValueError as error:
                self.assertEqual(str(error), "Graph selection changed.")
                return None

        candidates = [self.rebuild(), self.rebuild()]
        with patch.object(pub, "_check_lock_path", staged), ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(run, candidates))
        self.assertEqual([r for r in results if r], [self.observe()])
        self.assertIn(self.observe().pin, candidates)
        with self.assertRaisesRegex(ValueError, "selection changed"):
            self.publish(self.pin, old)

    def test_unknown_move_result_never_retries_or_unlinks_the_winner(self):
        old = self.publish(self.pin)
        replacement = self.rebuild()
        move = pub._move

        def lost(*args, **kwargs):
            move(*args, **kwargs)
            raise OSError("confirmation lost")

        with patch.object(pub, "_move", side_effect=lost) as attempt, self.assertRaises(PublicationUnconfirmed):
            self.publish(replacement, old)
        attempt.assert_called_once()
        self.assertEqual(self.observe().pin, replacement)
        self.assertEqual(self.t.opened(old.pin).pin, old.pin)

    def test_hard_exit_before_and_after_atomic_move(self):
        old = self.publish(self.pin)
        candidate = self.rebuild()
        for phase, code in (("before", 71), ("after", 72)):
            process = subprocess.run([sys.executable, "-B", "-c", _CRASH, *self.paths, phase],
                                     input=json.dumps(asdict(candidate)).encode(), capture_output=True,
                                     timeout=45, cwd=Path(__file__).resolve().parents[1], check=False)
            self.assertEqual(process.returncode, code, process.stderr)
            actual = self.observe()
            if phase == "before":
                self.assertEqual(actual, old)
            else:
                self.assertEqual(actual.pin, candidate)
            trusted = old.pin if phase == "before" else candidate
            self.assertEqual(pub.open_current_graph(*self.paths, trusted=trusted).pin, trusted)
        self.assertEqual(self.t.opened(old.pin).pin, old.pin)
