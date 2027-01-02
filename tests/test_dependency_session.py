"""Drive the real managed map path across interruptions, publication and restart."""

import errno
import json
import subprocess
import sys
import time
import unittest
from concurrent.futures import CancelledError
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import test_dependency_reuse as fixture

from project_controller import (
    dependency_checkpoint,
    dependency_inventory,
    dependency_listing,
    dependency_map,
    dependency_receipt,
)
from project_controller import dependency_publication as pub
from project_controller import dependency_snapshot as snapshot
from project_controller.dependency_run import AnalysisPolicy
from project_controller.workspace_store import Project, bind_local_directory

_CRASH = """
import json, os, sys
from project_controller import dependency_publication as pub, dependency_receipt as receipt
from pathlib import Path
from project_controller.dependency_run import AnalysisPolicy
from project_controller.dependency_session import managed_map
from project_controller.workspace_store import Project
project = Project(**json.loads(sys.stdin.buffer.read()))
state, phase = sys.argv[1:]
move = pub._move
def crash(*args, **kwargs):
    if phase == 'before':
        os._exit(71)
    move(*args, **kwargs)
    os._exit(72)
if phase == 'receipt':
    receipt_move = receipt._move
    def provisional(*args, **kwargs):
        receipt_move(*args, **kwargs)
        record = json.loads(Path(args[1]).read_bytes())
        if record.get('accepting'):
            os._exit(73)
    receipt._move = provisional
else:
    pub._move = crash
last = None
for last in managed_map(project, state, profile='compact', policy=AnalysisPolicy(1, 25, ()), byte_budget=1<<22):
    pass
# Reaching this point means the intended forced exit never happened.
print(json.dumps({"stage": last.stage if last else None, "reason": last.reason if last else None,
                  "last_good_present": bool(last and last.last_good is not None)}), file=sys.stderr, flush=True)
sys.exit(74)
"""



_ARTIFACT_CRASH = """
import json, os, sys
from pathlib import Path
from project_controller import project_plan_save as ps
from project_controller.dependency_run import AnalysisPolicy
from project_controller.dependency_session import managed_map
from project_controller.workspace_store import Project
project = Project(**json.loads(sys.stdin.buffer.read()))
state, prefix = sys.argv[1:]
original = ps._publish
def crash(temp, target, parent, **options):
    original(temp, target, parent, **options)
    if Path(target).name.startswith(prefix):
        info = os.lstat(target, dir_fd=parent)
        print(json.dumps({"target":Path(target).name, "staged":Path(temp).name,
                          "inode":info.st_ino, "nlink":info.st_nlink}), flush=True)
        os._exit(75)
ps._publish = crash
list(managed_map(project, state, profile="compact", policy=AnalysisPolicy(1,25,()), byte_budget=1<<22))
"""


_HOLD_ARTIFACT_SESSION = """
import json, sys, time
from pathlib import Path
from threading import Event
from project_controller.dependency_session import managed_map
from project_controller.dependency_run import AnalysisPolicy
from project_controller.workspace_store import Project
project = Project(**json.loads(sys.stdin.buffer.read()))
state, ready, release = sys.argv[1:]
cancel = Event()
for update in managed_map(project, state, profile="compact", policy=AnalysisPolicy(1,25,()),
                          byte_budget=1<<22, cancel=cancel):
    if update.stage == "analysis" and update.checkpoint and not update.checkpoint.complete:
        Path(ready).write_text(str(update.checkpoint.next_file))
        deadline = time.monotonic() + 30
        while not Path(release).exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("fixture did not release held session")
            time.sleep(.01)
        cancel.set()
    if update.stage in ("cancelled","stopped","complete"):
        print(json.dumps({"stage":update.stage,"reason":update.reason}), flush=True)
"""


@unittest.skipUnless(fixture.fixture.git_fixture.GIT, "Git is required for managed maps")
class SessionTests(unittest.TestCase):
    def setUp(self):
        self.t = fixture.ReuseTests()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        bound = bind_local_directory(self.t.paths[0])
        self.project = Project(1, str(uuid4()), bound.path, bound.device, bound.inode,
                               datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self.state = Path(self.t.paths[1])
        self.paths = (self.project.path, str(self.state))
        self.policy = AnalysisPolicy(1, 25, ())
        self.receipt = self.state / "dependency-session-v1-compact.json"

    def run_map(self, *, cancel=None, resume=False, project=None, profile="compact", byte_budget=1<<22):
        from project_controller.dependency_session import managed_map
        return managed_map(project or self.project, str(self.state), profile=profile, policy=self.policy,
                           byte_budget=byte_budget, cancel=cancel, resume=resume)

    def saved(self):
        from project_controller.dependency_session import open_saved_graph
        return open_saved_graph(self.project, str(self.state), profile="compact")

    def observed(self):
        return pub.observe_publication(*self.paths, profile="compact")

    def crash(self, phase):
        def receipt_bytes():
            try:
                return self.receipt.read_bytes()
            except OSError:
                return None
        prior = receipt_bytes()
        result = subprocess.run([sys.executable, "-B", "-c", _CRASH, str(self.state), phase],
                                input=json.dumps(asdict(self.project)).encode(), capture_output=True,
                                check=False, timeout=60)
        expected = {"before": 71, "after": 72, "receipt": 73}[phase]
        message = result.stderr
        if result.returncode != expected:
            current = receipt_bytes()
            unchanged = prior == current if prior is not None and current is not None else None
            message = (f"{result.stderr!r}; prior_receipt_observed={prior is not None}; "
                       f"prior_receipt_unchanged={unchanged}")
        self.assertEqual(result.returncode, expected, message)

    def test_inventory_cancellation_stops_before_manifest_on_non_python_record(self):
        raw = self.t.blob(b"notes")
        # The inventory must observe cancellation even while skipping non-Python files.
        pin = self.t.commit([self.t.entry("a.txt", raw), *self.t.t.ordinary(3)])
        before = set(self.state.glob("dependency-inventory-manifest-*.json"))
        # Use another commit: the fixture's commit helper already stores an inventory.
        commit = self.t.repo.git("commit-tree", pin.tree, "-p", pin.commit, "-m", "cancel listing")
        cancel = Event()
        entry = dependency_listing._entry
        def interrupted(*args):
            value = entry(*args)
            if value[0] == b"a.txt":
                cancel.set()
            return value
        with patch.object(dependency_listing, "_entry", side_effect=interrupted), self.assertRaises(CancelledError):
            dependency_inventory.save_inventory(*self.paths, commit, cancel=cancel)
        self.assertEqual(set(self.state.glob("dependency-inventory-manifest-*.json")), before)
        cancel.clear()
        publish = dependency_inventory._publish
        def before_manifest(binding, scope, data, prefix, pins, **options):
            if prefix == dependency_inventory._MANIFEST:
                cancel.set()
            return publish(binding, scope, data, prefix, pins, **options)
        with patch.object(dependency_inventory, "_publish", side_effect=before_manifest), self.assertRaises(CancelledError):
            dependency_inventory.save_inventory(*self.paths, commit, cancel=cancel)
        self.assertEqual(set(self.state.glob("dependency-inventory-manifest-*.json")), before)

    def test_pause_resume_and_reuse_across_commits_with_real_graph_and_counts(self):
        one = self.t.blob(b"def first(): return 1\n")
        other = self.t.blob(b"def broken(")
        invalid = self.t.blob(b"def third():\n    unknown()\n")
        old = self.t.commit([self.t.entry("a.py", one), self.t.entry("b.py", other), self.t.entry("c.py", invalid)])
        event = Event()
        run = self.run_map(cancel=event)
        for update in run:
            if update.stage == "analysis" and update.checkpoint and update.checkpoint.next_file == 1:
                event.set()
                break
        self.assertTrue(self.receipt.exists())
        self.assertIsNone(self.observed())
        paused = list(run)[-1]
        self.assertEqual((paused.stage, paused.checkpoint.next_file), ("cancelled", 1))
        self.assertEqual(list(self.run_map())[-1].reason, "resume_available")
        with patch.object(dependency_map, "parse_file", wraps=dependency_map.parse_file) as parse:
            resumed = list(self.run_map(resume=True))[-1]
        self.assertEqual(resumed.stage, "complete")
        self.assertEqual([c.args[0] for c in parse.call_args_list], ["b.py", "c.py"])
        self.assertEqual(dict(resumed.analysis.counts)["parsed"], 2)
        self.assertEqual(dict(resumed.analysis.counts)["unparsed"], 1)
        self.assertEqual(resumed.analysis.parsed_with_issues, 1)
        self.assertEqual(resumed.analysis.total, 3)
        self.assertEqual(self.saved().pin, self.observed().pin)
        graph = self.saved()
        self.assertEqual(graph.pin.inventory, old)
        self.assertEqual(graph.counts["files"], 3)
        uninterrupted = list(self.t.scan(old, count=1))[-1]
        expected = self.t.build(old, uninterrupted.checkpoint)
        actual = graph.counts, [row for page, _ in graph.pages() for row in page]
        self.assertEqual(actual, expected)
        self.assertEqual(self.saved().pin, self.observed().pin)
        changed = self.t.blob(b"def fixed(): return 2\n")
        new = self.t.commit([self.t.entry("a.py", one), self.t.entry("b.py", changed), self.t.entry("c.py", invalid)], parent=old)
        with patch.object(dependency_map, "parse_file", wraps=dependency_map.parse_file) as parses:
            done = list(self.run_map())[-1]
        self.assertEqual(done.stage, "complete")
        self.assertEqual([call.args[0] for call in parses.call_args_list], ["b.py"])
        self.assertEqual(self.saved().pin.inventory, new)
        self.assertEqual(dict(done.analysis.counts)["parsed"], 3)

    def test_unexpected_crash_fixture_return_distinguishes_timeout_and_boundary(self):
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        before = self.receipt.read_bytes()
        self.t.commit(self.t.t.ordinary(2), parent=old)
        import_line = "from project_controller.dependency_session import managed_map\n"
        self.assertIn(import_line, _CRASH)
        expire = """
from project_controller import git_change_inventory as git
read_deadline = git.LocalGit._read_deadline
def expired(repository):
    repository.deadline = git.monotonic() - 1
    return read_deadline(repository)
git.LocalGit._read_deadline = expired
"""
        run = subprocess.run
        marker = self.state.parent / "objects"
        for reason, source in (
            ("git_timeout", _CRASH.replace(import_line, import_line + expire)),
            ("unconfirmed_input", _CRASH),
        ):
            with self.subTest(reason=reason):
                def child(command, *, selected_source=source, **kwargs):
                    self.assertEqual(command[3], _CRASH)
                    return run([*command[:3], selected_source, *command[4:]], **kwargs)
                if reason == "unconfirmed_input":
                    marker.mkdir()
                try:
                    with patch.object(subprocess, "run", side_effect=child), self.assertRaises(AssertionError) as caught:
                        self.crash("receipt")
                finally:
                    if marker.exists():
                        marker.rmdir()
                self.assertEqual(self.receipt.read_bytes(), before)
                message = str(caught.exception)
                self.assertIn("74 != 73", message)
                self.assertIn('"stage": "stopped"', message)
                self.assertIn('"reason": "' + reason + '"', message)
                self.assertIn('"last_good_present": false', message)
                self.assertIn("prior_receipt_unchanged=True", message)
                self.assertNotIn(str(self.state), message)

    def test_real_crash_before_and_after_selection_does_not_replay_or_lose_last_good(self):
        old = self.t.commit(self.t.t.ordinary(2))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        original = self.observed()
        second = self.t.commit(self.t.t.ordinary(3), parent=old)
        self.crash("before")
        self.assertEqual(self.observed(), original)
        self.assertEqual(self.saved().pin, original.pin)
        with patch.object(pub, "publish_graph", side_effect=AssertionError("automatic replay")):
            stopped = list(self.run_map(resume=True))[-1]
        self.assertEqual((stopped.stage, stopped.reason), ("stopped", "publication_not_selected"))
        self.assertEqual(self.observed(), original)
        self.assertEqual(list(self.run_map(resume=True))[-1].stage, "complete")
        good = self.observed()
        self.assertEqual(good.pin.inventory, second)
        third = self.t.commit(self.t.t.ordinary(4), parent=second)
        self.crash("after")
        candidate = self.observed()
        self.assertEqual(candidate.pin.inventory, third)
        self.assertEqual(self.saved().pin, good.pin)
        with (patch.object(pub, "publish_graph", side_effect=AssertionError("automatic replay")),
              patch.object(dependency_map, "parse_file", side_effect=AssertionError("reparse"))):
            recovered = list(self.run_map(resume=True))[-1]
        self.assertEqual(recovered.stage, "recovered")
        self.assertEqual(self.observed(), candidate)
        self.assertEqual(self.saved().pin, candidate.pin)

    def test_hard_exit_after_each_immutable_artifact_move_can_resume(self):
        from project_controller.dependency_session import managed_map, open_saved_graph
        # Each crash case builds its own inventory in a separate state directory.
        old = self.t.t.commit(self.t.t.ordinary(1))
        tree = self.t.t.tree(self.t.t.ordinary(3))
        current = self.t.repo.git("commit-tree", tree, "-p", old, "-m", "artifact boundary")
        for number, prefix in enumerate(("dependency-inventory-part-", "dependency-inventory-manifest-",
                                         "dependency-facts-", "dependency-checkpoint-",
                                         "dependency-graph-page-v2-", "dependency-graph-v2-")):
            with self.subTest(prefix=prefix):
                state = self.state.parent / f"artifact-crash-{number}"
                state.mkdir(mode=0o700)
                def run(resume=False, state=state):
                    return list(managed_map(self.project, str(state), profile="compact", policy=self.policy,
                                            byte_budget=1<<22, resume=resume))[-1]
                self.t.repo.git("update-ref", "HEAD", old)
                self.assertEqual(run().stage, "complete")
                old_graph = open_saved_graph(self.project, str(state), profile="compact").pin
                self.t.repo.git("update-ref", "HEAD", current)
                result = subprocess.run([sys.executable, "-B", "-c", _ARTIFACT_CRASH, str(state), prefix],
                                        input=json.dumps(asdict(self.project)).encode(), capture_output=True,
                                        check=False, timeout=60)
                self.assertEqual(result.returncode, 75, result.stderr)
                observed = json.loads(result.stdout)
                self.assertEqual(open_saved_graph(self.project, str(state), profile="compact").pin, old_graph)
                # Inventory crashes precede its durable receipt; fact/checkpoint/
                # graph crashes retain the new inventory and resume its work.
                resumed = run(resume=not prefix.startswith("dependency-inventory"))
                self.assertEqual(resumed.stage, "complete", (prefix, observed, resumed.reason))
                self.assertEqual(resumed.last_good.inventory.commit, current)
                final = (state / observed["target"]).stat()
                self.assertEqual((final.st_ino, final.st_nlink), (observed["inode"], 1))
                self.assertEqual(observed["nlink"], 1)
                self.assertFalse((state / observed["staged"]).exists())

    def test_legacy_unreferenced_fact_hardlink_recomputed_without_read_or_removal(self):
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        old_graph = self.saved().pin
        tree = self.t.t.tree(self.t.t.ordinary(3))
        current = self.t.repo.git("commit-tree", tree, "-p", old.commit, "-m", "legacy orphan")
        self.t.repo.git("update-ref", "HEAD", current)
        legacy = _ARTIFACT_CRASH.replace(
            "original(temp, target, parent, **options)",
            "if Path(target).name.startswith(prefix):\n"
            "        if parent is None:\n"
            "            os.link(temp, target)\n"
            "        else:\n"
            "            os.link(temp, target, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)\n"
            "    else:\n"
            "        original(temp, target, parent, **options)")
        result = subprocess.run([sys.executable, "-B", "-c", legacy, str(self.state), "dependency-facts-"],
                                input=json.dumps(asdict(self.project)).encode(), capture_output=True,
                                check=False, timeout=60)
        self.assertEqual(result.returncode, 75, result.stderr)
        observed = json.loads(result.stdout)
        orphan = self.state / observed["target"]
        staged = self.state / observed["staged"]
        self.assertEqual(observed["nlink"], 2)
        self.assertEqual(self.saved().pin, old_graph)
        origin = dependency_checkpoint._read_private

        def no_orphan_read(binding, name, maximum):
            self.assertNotEqual(name, orphan.name, "unsafe orphan was read")
            return origin(binding, name, maximum)

        with (patch.object(dependency_checkpoint, "_read_private", side_effect=no_orphan_read),
              patch.object(dependency_map, "_read_private", side_effect=no_orphan_read)):
            done = list(self.run_map(resume=True))[-1]
        self.assertEqual(done.stage, "complete", done.reason)
        self.assertEqual(done.last_good.inventory.commit, current)
        self.assertEqual((orphan.stat().st_ino, orphan.stat().st_nlink), (observed["inode"], 2))
        self.assertEqual(staged.stat().st_ino, observed["inode"])
        doc = json.loads((self.state / f"dependency-checkpoint-{done.checkpoint.digest}.json").read_bytes())
        part = next(p for p in doc["parts"] if p["sha256"] in observed["target"])
        self.assertNotEqual(part["copy"], 0)

    def test_v2_consuming_move_unavailable_does_not_fall_back_or_displace_prior(self):
        from project_controller import project_plan_save
        from project_controller.workspace_store import WorkspaceError
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        selected = self.observed()
        tree = self.t.t.tree(self.t.t.ordinary(3))
        current = self.t.repo.git("commit-tree", tree, "-p", old.commit, "-m", "unavailable move")
        self.t.repo.git("update-ref", "HEAD", current)
        before = set(self.state.iterdir())
        with (patch.object(project_plan_save, "_publish_no_replace", side_effect=WorkspaceError("unavailable")) as moved,
              patch.object(project_plan_save.os, "link", side_effect=AssertionError("hardlink fallback"))):
            failed = list(self.run_map())[-1]
        self.assertEqual((failed.stage, failed.reason), ("stopped", "atomic_publication_unavailable"))
        moved.assert_called_once()
        self.assertEqual(set(self.state.iterdir()), before)
        self.assertEqual(self.observed(), selected)
        self.assertEqual(self.saved().pin, selected.pin)

    def test_v2_consumer_does_not_replace_competing_artifact(self):
        from project_controller import project_plan_save
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        selected = self.observed()
        tree = self.t.t.tree(self.t.t.ordinary(3))
        current = self.t.repo.git("commit-tree", tree, "-p", old.commit, "-m", "competing artifact")
        self.t.repo.git("update-ref", "HEAD", current)
        original = project_plan_save._publish_no_replace
        competing = []

        def collide(temp, target, parent):
            dest = self.state / target.name
            dest.touch(mode=0o600)
            dest.write_bytes(b"synthetic competing bytes")
            competing.append(dest)
            return original(temp, target, parent)

        with patch.object(project_plan_save, "_publish_no_replace", side_effect=collide):
            failed = list(self.run_map())[-1]
        self.assertEqual(failed.stage, "stopped")
        self.assertEqual(len(competing), 1)
        self.assertEqual(competing[0].read_bytes(), b"synthetic competing bytes")
        self.assertEqual(self.observed(), selected)
        self.assertEqual(self.saved().pin, selected.pin)

    def test_separate_process_competitor_cannot_replace_retained_checkpoint_or_old_map(self):
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        selected = self.observed()
        self.t.commit(self.t.t.ordinary(3), parent=old)
        ready, release = self.state.parent / "writer-ready", self.state.parent / "writer-release"
        child = subprocess.Popen([sys.executable, "-B", "-c", _HOLD_ARTIFACT_SESSION, str(self.state),
                                  str(ready), str(release)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE)
        try:
            child.stdin.write(json.dumps(asdict(self.project)).encode())
            child.stdin.close()
            child.stdin = None
            deadline = time.monotonic() + 30
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(ready.exists(), "worker did not retain a checkpoint")
            self.assertEqual(ready.read_text(), "1")
            before = self.receipt.read_bytes()
            files = set(self.state.iterdir())
            result = list(self.run_map(resume=True))[-1]
            self.assertEqual((result.stage, result.reason), ("stopped", "session_busy"))
            self.assertIsNone(child.poll())
            self.assertEqual(self.receipt.read_bytes(), before)
            self.assertEqual(set(self.state.iterdir()), files)
            self.assertEqual(self.observed(), selected)
            self.assertEqual(self.saved().pin, selected.pin)
            release.touch()
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual(child.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout), {"stage":"cancelled", "reason":"cancelled"})
        finally:
            release.touch()
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=30)
        self.assertEqual(self.receipt.read_bytes(), before)
        self.assertEqual(self.observed(), selected)

    def test_competing_session_stale_head_and_wrong_project_preserve_verified_map(self):
        first = self.t.commit(self.t.t.ordinary(2))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        old = self.observed()
        second = self.t.commit(self.t.t.ordinary(3), parent=first)
        event = Event()
        run = self.run_map(cancel=event)
        for progress in run:
            if progress.stage == "analysis" and progress.checkpoint:
                break
        competing = list(self.run_map())[-1]
        self.assertEqual((competing.stage, competing.reason), ("stopped", "session_busy"))
        event.set()
        self.assertEqual(list(run)[-1].stage, "cancelled")
        before = self.receipt.read_bytes()
        self.t.commit(self.t.t.ordinary(4), parent=second)
        stopped = list(self.run_map(resume=True))[-1]
        self.assertEqual((stopped.stage, stopped.reason), ("stopped", "head_changed"))
        other = replace(self.project, id=str(uuid4()))
        foreign = list(self.run_map(project=other))[-1]
        self.assertEqual((foreign.stage, foreign.reason), ("stopped", "receipt_unconfirmed"))
        self.assertEqual(self.receipt.read_bytes(), before)
        self.assertEqual(self.observed(), old)
        self.assertEqual(self.saved().pin, old.pin)
        self.assertEqual(list(self.run_map())[-1].stage, "complete")

    def test_corrupt_receipt_and_failed_graph_budget_never_replace_last_good(self):
        old = self.t.commit(self.t.t.ordinary(2))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        selected = self.observed()
        self.t.commit(self.t.t.ordinary(3), parent=old)
        stopped = list(self.run_map(byte_budget=1))[-1]
        self.assertEqual(stopped.stage, "stopped")
        self.assertEqual(stopped.reason, "resource_limit")
        self.assertEqual(self.saved().pin, selected.pin)
        self.assertEqual(self.observed(), selected)
        self.receipt.write_bytes(b"{}")
        result = list(self.run_map(resume=True))[-1]
        self.assertEqual((result.stage, result.reason), ("stopped", "receipt_unconfirmed"))
        self.assertEqual(self.receipt.read_bytes(), b"{}")
        self.assertEqual(self.observed(), selected)

    def test_receipt_write_failure_before_and_after_replace_preserves_previous_selection(self):
        old = self.t.commit(self.t.t.ordinary(2))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        selected = self.observed()
        self.t.commit(self.t.t.ordinary(3), parent=old)
        old_bytes = self.receipt.read_bytes()
        move = dependency_receipt._move
        with patch.object(dependency_receipt, "_move", side_effect=OSError(errno.EIO, "before replace")):
            failed = list(self.run_map())[-1]
        self.assertEqual((failed.stage, failed.reason), ("stopped", "publication_unconfirmed"))
        self.assertEqual(self.receipt.read_bytes(), old_bytes)
        self.assertEqual(self.observed(), selected)
        def lost_reply(*args, **kwargs):
            move(*args, **kwargs)
            raise OSError(errno.EIO, "after replace")
        with patch.object(dependency_receipt, "_move", side_effect=lost_reply):
            uncertain = list(self.run_map())[-1]
        self.assertEqual((uncertain.stage, uncertain.reason), ("stopped", "publication_unconfirmed"))
        self.assertNotEqual(self.receipt.read_bytes(), old_bytes)
        self.assertEqual(self.observed(), selected)
        self.assertEqual(self.saved().pin, selected.pin)
        self.assertEqual(list(self.run_map(resume=True))[-1].stage, "complete")

    def test_cancel_before_publication_resumes_exact_complete_checkpoint(self):
        self.t.commit(self.t.t.ordinary(3))
        event = Event()
        run = self.run_map(cancel=event)
        for update in run:
            if update.stage == "publish":
                event.set()
                break
        self.assertEqual(list(run)[-1].stage, "cancelled")
        self.assertIsNone(self.observed())
        with patch.object(dependency_map, "parse_file", side_effect=AssertionError("unexpected reparse")):
            resumed = list(self.run_map(resume=True))[-1]
        self.assertEqual(resumed.stage, "complete")
        self.assertEqual(self.saved().pin, self.observed().pin)

    def test_missing_receipt_does_not_adopt_untrusted_pointer(self):
        self.t.commit(self.t.t.ordinary(2))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        old = self.observed()
        self.receipt.unlink()
        stopped = list(self.run_map())[-1]
        self.assertEqual((stopped.stage, stopped.reason), ("stopped", "selection_unconfirmed"))
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.observed(), old)
        self.assertIsNone(self.saved())

    def test_profile_receipts_are_independent_and_disk_full_does_not_replace_old_map(self):
        first = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        compact = self.observed()
        original = self.receipt.read_bytes()
        self.assertEqual(list(self.run_map(profile="broad"))[-1].stage, "complete")
        broad = pub.observe_publication(*self.paths, profile="broad")
        self.assertEqual(broad.pin.profile, "broad")
        self.assertEqual(self.receipt.read_bytes(), original)
        self.assertEqual(self.observed(), compact)
        self.t.commit(self.t.t.ordinary(2), parent=first)
        with patch.object(dependency_receipt, "disk_usage", return_value=SimpleNamespace(free=0)):
            stopped = list(self.run_map())[-1]
        self.assertEqual((stopped.stage, stopped.reason), ("stopped", "disk_full"))
        self.assertEqual(self.receipt.read_bytes(), original)
        self.assertEqual(self.observed(), compact)
        self.assertEqual(pub.observe_publication(*self.paths, profile="broad"), broad)
        self.assertEqual(self.saved().pin, compact.pin)

    def graph_page(self, pin):
        graph = snapshot.open_graph(*self.paths, pin, step_seconds=25)
        first = graph._pages[0]
        prefix = snapshot._prefix(snapshot._PAGE, pin.copy)
        return self.state / f"{prefix}-{first.digest}.json"

    def test_graph_changes_after_verified_publish_before_receipt_do_not_accept_candidate(self):
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        good = self.observed()
        self.t.commit(self.t.t.ordinary(2), parent=old)
        publish = pub.publish_graph
        damaged = []
        def corrupt(*args, **kwargs):
            selected = publish(*args, **kwargs)
            path = self.graph_page(selected.pin)
            damaged.append((path, path.read_bytes()))
            path.write_bytes(b"{}")
            return selected
        with patch.object(pub, "publish_graph", side_effect=corrupt):
            stopped = list(self.run_map())[-1]
        self.assertEqual(stopped.stage, "stopped")
        self.assertEqual(stopped.last_good, good.pin)
        self.assertEqual(self.saved().pin, good.pin)
        path, data = damaged[0]
        path.write_bytes(data)
        self.assertEqual(list(self.run_map(resume=True))[-1].stage, "recovered")

    def test_head_changes_after_verified_publish_then_historical_recovery_allows_new_head(self):
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        good = self.observed()
        second = self.t.commit(self.t.t.ordinary(2), parent=old)
        third = self.t.commit(self.t.t.ordinary(3), parent=second)
        self.t.repo.git("update-ref", "HEAD", second.commit)
        publish = pub.publish_graph
        def checkout(*args, **kwargs):
            publication = publish(*args, **kwargs)
            self.t.repo.git("update-ref", "HEAD", third.commit)
            return publication
        with patch.object(pub, "publish_graph", side_effect=checkout):
            stopped = list(self.run_map())[-1]
        self.assertEqual((stopped.stage, stopped.reason), ("stopped", "head_changed"))
        self.assertEqual(self.saved().pin, good.pin)
        self.assertEqual(self.observed().pin.inventory, second)
        with patch.object(pub, "publish_graph", side_effect=AssertionError("automatic replay")):
            recovered = list(self.run_map(resume=True))[-1]
        self.assertEqual((recovered.stage, recovered.reason), ("recovered_stale", "historical_selection"))
        self.assertEqual(self.saved().pin.inventory, second)
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        self.assertEqual(self.saved().pin.inventory, third)

    def test_recover_after_real_pointer_crash_rejects_damaged_candidate_facts(self):
        old = self.t.commit(self.t.t.ordinary(2))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        good = self.observed()
        self.t.commit(self.t.t.ordinary(3), parent=old)
        self.crash("after")
        candidate = self.observed()
        index = json.loads((self.state / f"dependency-checkpoint-{candidate.pin.checkpoint}.json").read_bytes())
        part = self.t.checkpoints.part(index["parts"][-1])
        data = part.read_bytes()
        part.write_bytes(b"[]")
        stopped = list(self.run_map(resume=True))[-1]
        self.assertEqual(stopped.stage, "stopped")
        self.assertEqual(self.saved().pin, good.pin)
        self.assertEqual(self.observed(), candidate)
        self.assertEqual(part.read_bytes(), b"[]")
        part.write_bytes(data)
        self.assertEqual(list(self.run_map(resume=True))[-1].stage, "recovered")
        self.assertEqual(self.saved().pin, candidate.pin)

    def test_uncertain_receipt_after_move_keeps_previous_pin_until_candidate_verified(self):
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        good = self.observed()
        new = self.t.commit(self.t.t.ordinary(2), parent=old)
        move = dependency_receipt._move
        damage = []
        def corrupt(*args, **kwargs):
            move(*args, **kwargs)
            record = json.loads(self.receipt.read_bytes())
            last = record.get("last_good")
            if not damage and last and last["publication"]["pin"]["inventory"]["commit"] == new.commit:
                path = self.graph_page(self.observed().pin)
                damage.append((path, path.read_bytes()))
                path.write_bytes(b"{}")
        with patch.object(dependency_receipt, "_move", side_effect=corrupt):
            stopped = list(self.run_map())[-1]
        self.assertEqual(stopped.stage, "stopped")
        self.assertEqual(stopped.last_good, good.pin)
        self.assertEqual(self.saved().pin, good.pin)
        self.assertEqual(list(self.run_map(resume=True))[-1].stage, "stopped")
        path, data = damage[0]
        path.write_bytes(data)
        self.assertEqual(list(self.run_map(resume=True))[-1].stage, "recovered")
        self.assertEqual(self.saved().pin.inventory, new)

    def test_second_checkpoint_receipt_failure_never_reports_unretained_progress(self):
        self.t.commit(self.t.t.ordinary(3))
        save = dependency_receipt.ReceiptStore.save
        def fail(store, receipt, **kwargs):
            point = receipt.work.checkpoint if receipt.work else None
            if point and point.next_file == 2:
                raise OSError(errno.ENOSPC, "synthetic full state drive")
            return save(store, receipt, **kwargs)
        with patch.object(dependency_receipt.ReceiptStore, "save", fail):
            stopped = list(self.run_map())[-1]
        self.assertEqual((stopped.stage, stopped.reason), ("stopped", "disk_full"))
        self.assertEqual(stopped.checkpoint.next_file, 1)
        self.assertEqual(stopped.analysis.checkpoint.next_file, 1)
        self.assertEqual(sum(dict(stopped.analysis.counts).values()), 1)
        self.assertEqual(json.loads(self.receipt.read_bytes())["work"]["checkpoint"]["next_file"], 1)

    def test_new_git_worktree_inside_state_blocks_receipt_write_and_lock(self):
        store = dependency_receipt.ReceiptStore(self.project, str(self.state), "compact")
        commit = self.t.repo.git("rev-parse", "HEAD")
        child = self.state / "unexpected-worktree"
        with store.locked():
            self.t.repo.git("worktree", "add", "--detach", str(child), commit)
            with self.assertRaises((ValueError, OSError)):
                store.save(store.receipt)
        self.assertFalse(self.receipt.exists())
        with self.assertRaises((ValueError, OSError)), store.locked():
            self.fail("changed Git scope accepted")
        self.assertFalse(self.receipt.exists())

    def test_real_crash_after_provisional_receipt_retains_predecessor_and_recovers_historical(self):
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        good = self.observed()
        candidate = self.t.commit(self.t.t.ordinary(2), parent=old)
        self.crash("receipt")
        self.assertTrue(json.loads(self.receipt.read_bytes())["accepting"])
        self.assertEqual(self.saved().pin, good.pin)
        self.assertEqual(self.observed().pin.inventory, candidate)
        current = self.t.commit(self.t.t.ordinary(3), parent=candidate)
        with patch.object(pub, "publish_graph", side_effect=AssertionError("automatic replay")):
            recovered = list(self.run_map(resume=True))[-1]
        self.assertEqual((recovered.stage, recovered.reason), ("recovered_stale", "historical_selection"))
        self.assertEqual(self.saved().pin.inventory, candidate)
        self.assertFalse(json.loads(self.receipt.read_bytes())["accepting"])
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        self.assertEqual(self.saved().pin.inventory, current)

    def test_receipt_staging_changed_during_long_proof_cannot_replace_retained_intent(self):
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        good = self.observed()
        self.t.commit(self.t.t.ordinary(2), parent=old)
        confirm = pub.SelectionProof.confirm
        pending = []
        def corrupt(proof, **kwargs):
            confirm(proof, **kwargs)
            if pending:
                return
            for path in self.state.glob(".pc-plan-*.tmp"):
                record = json.loads(path.read_bytes())
                if record.get("kind") == "dependency-session-v1" and record["accepting"]:
                    pending.append(self.receipt.read_bytes())
                    path.write_bytes(b"{}")
                    return
        with patch.object(pub.SelectionProof, "confirm", corrupt):
            stopped = list(self.run_map())[-1]
        self.assertEqual(stopped.stage, "stopped")
        self.assertEqual(len(pending), 1)
        self.assertEqual(self.receipt.read_bytes(), pending[0])
        self.assertEqual(self.saved().pin, good.pin)
        self.assertEqual(list(self.run_map(resume=True))[-1].stage, "recovered")

    def test_receipt_changed_during_final_readback_proof_is_not_reported_complete(self):
        old = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        good = self.observed()
        new = self.t.commit(self.t.t.ordinary(2), parent=old)
        confirm = pub.SelectionProof.confirm
        damage = []
        def corrupt(proof, **kwargs):
            confirm(proof, **kwargs)
            if damage:
                return
            record = json.loads(self.receipt.read_bytes())
            last = record.get("last_good")
            if (not record["accepting"] and last
                    and last["publication"]["pin"]["inventory"]["commit"] == new.commit):
                damage.append(True)
                self.receipt.write_bytes(b"{}")
        with patch.object(pub.SelectionProof, "confirm", corrupt):
            stopped = list(self.run_map())[-1]
        self.assertEqual((stopped.stage, stopped.reason), ("stopped", "publication_unconfirmed"))
        self.assertEqual(damage, [True])
        self.assertEqual(self.receipt.read_bytes(), b"{}")
        self.assertEqual(stopped.last_good, good.pin)
        # External destruction of the entire receipt cannot authorize discovery.
        self.assertEqual(snapshot.open_graph(*self.paths, good.pin).pin, good.pin)
        self.assertEqual(list(self.run_map())[-1].reason, "receipt_unconfirmed")

    def test_final_marker_fact_damage_never_confirms_selection_on_reopen(self):
        first = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        good = self.observed()
        second = self.t.commit(self.t.t.ordinary(2), parent=first)
        move = dependency_receipt._move
        damage = []
        def corrupt(*args, **kwargs):
            move(*args, **kwargs)
            if damage:
                return
            record = json.loads(self.receipt.read_bytes())
            last = record.get("last_good")
            if (not record["accepting"] and last
                    and last["publication"]["pin"]["inventory"]["commit"] == second.commit):
                pin = self.observed().pin
                index = json.loads((self.state / f"dependency-checkpoint-{pin.checkpoint}.json").read_bytes())
                part = self.t.checkpoints.part(index["parts"][-1])
                damage.append((part, part.read_bytes()))
                part.write_bytes(b"[]")
        with patch.object(dependency_receipt, "_move", side_effect=corrupt):
            stopped = list(self.run_map())[-1]
        self.assertEqual((stopped.stage, stopped.reason), ("stopped", "publication_unconfirmed"))
        self.assertEqual(stopped.last_good, good.pin)
        self.assertEqual(self.saved().pin, good.pin)
        with patch.object(dependency_map, "parse_file", side_effect=AssertionError("unexpected reparse")):
            reopened = list(self.run_map())[-1]
        self.assertEqual(reopened.stage, "stopped")
        self.assertEqual(reopened.last_good, good.pin)
        path, data = damage[0]
        self.assertEqual(path.read_bytes(), b"[]")
        path.write_bytes(data)
        with patch.object(dependency_map, "parse_file", side_effect=AssertionError("unexpected reparse")):
            repaired = list(self.run_map())[-1]
        self.assertEqual(repaired.stage, "complete")
        self.assertEqual(self.saved().pin.inventory, second)

    def test_damaged_middle_selection_cannot_displace_valid_predecessor_on_next_crash(self):
        a = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        good = self.observed()
        b = self.t.commit(self.t.t.ordinary(2), parent=a)
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        middle = self.observed()
        self.assertEqual(middle.pin.inventory, b)
        damaged = self.graph_page(middle.pin)
        damaged.write_bytes(b"{}")
        self.assertEqual(self.saved().pin, good.pin)
        c = self.t.commit(self.t.t.ordinary(3), parent=b)
        self.crash("receipt")
        record = json.loads(self.receipt.read_bytes())
        self.assertTrue(record["accepting"])
        self.assertEqual(record["previous_verified"]["digest"], good.pin.digest)
        self.assertEqual(self.saved().pin, good.pin)
        self.assertEqual(self.observed().pin.inventory, c)
        self.assertEqual(damaged.read_bytes(), b"{}")
        self.assertEqual(list(self.run_map(resume=True))[-1].stage, "recovered")
        self.assertEqual(self.saved().pin.inventory, c)

    def test_predecessor_damaged_during_candidate_proof_cannot_displace_older_map(self):
        a = self.t.commit(self.t.t.ordinary(1))
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        first = self.observed()
        b = self.t.commit(self.t.t.ordinary(2), parent=a)
        self.assertEqual(list(self.run_map())[-1].stage, "complete")
        middle = self.observed()
        page = self.graph_page(middle.pin)
        c = self.t.commit(self.t.t.ordinary(3), parent=b)
        confirm = pub.SelectionProof.confirm
        damage = []
        def corrupt(proof, **kwargs):
            confirm(proof, **kwargs)
            if not damage and proof.publication.pin.inventory == c:
                for path in self.state.glob(".pc-plan-*.tmp"):
                    record = json.loads(path.read_bytes())
                    if record.get("kind") == "dependency-session-v1" and record["accepting"]:
                        damage.append(True)
                        page.write_bytes(b"{}")
                        break
        with patch.object(pub.SelectionProof, "confirm", corrupt):
            stopped = list(self.run_map())[-1]
        self.assertEqual(stopped.stage, "stopped")
        self.assertEqual(damage, [True])
        self.assertEqual(stopped.last_good, first.pin)
        self.assertEqual(self.saved().pin, first.pin)
        self.assertEqual(list(self.run_map(resume=True))[-1].stage, "recovered")
        self.assertEqual(self.saved().pin.inventory, c)
        self.assertEqual(json.loads(self.receipt.read_bytes())["previous_verified"]["digest"], first.pin.digest)
