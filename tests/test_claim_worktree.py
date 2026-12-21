"""Public opt-in reservation tests against real temporary Git working copies."""

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Barrier

import test_diff_coverage as git_fixture

REV = "a" * 64


@unittest.skipUnless(git_fixture.GIT, "Git is required for worktree identity")
class WorktreeClaimTests(unittest.TestCase):
    def setUp(self):
        repo = git_fixture.DiffCoverageTests()
        repo.setUp()
        self.addCleanup(repo.doCleanups)
        repo.put("module.py", b"value = 1\n")
        repo.commit()
        self.repo = repo
        self.copy = repo.root
        self.copy.joinpath("inside").mkdir()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.state = self.directory / "state"
        self.state.mkdir()
        self.record = self.state / "claims-v1.json"
        self.linked = self.directory / "linked"
        repo.git("worktree", "add", "--detach", "-q", str(self.linked))

    def call(self, task, *, copy=None, attempt="first", revision=REV, inspect=False, close=False):
        argv = ["claim", "--state-dir", str(self.state), "--task-id", task,
                "--input-revision", revision, "--attempt-id", attempt]
        if copy is not None:
            argv += ["--worktree", str(copy)]
        if close:
            argv += ["--close", "--confirm-stopped"]
        if inspect:
            argv += ["--inspect"]
        return subprocess.run((sys.executable, "-B", "-m", "project_controller", *argv),
                              cwd=git_fixture.ROOT, capture_output=True, timeout=15, check=False)

    def verify(self, response, code, status):
        self.assertEqual((response.returncode, response.stderr), (code, b""))
        document = json.loads(response.stdout)
        self.assertEqual((document["status"], document["authorization"]), (status, "not_evaluated"))
        return document

    def test_two_aliases_compete_under_one_lock_and_linked_copy_is_independent(self):
        barrier = Barrier(2)
        def reserve(task, copy):
            barrier.wait(timeout=10)
            return self.call(task, copy=copy)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(reserve, "A", self.copy)
            b = pool.submit(reserve, "B", self.copy / "inside" / "..")
            outcomes = {"A": a.result(), "B": b.result()}
        self.assertEqual(sorted(r.returncode for r in outcomes.values()), [0, 3])
        winner, = (task for task, r in outcomes.items() if r.returncode == 0)
        loser, = (task for task, r in outcomes.items() if r.returncode == 3)
        self.verify(outcomes[winner], 0, "reserved")
        self.verify(outcomes[loser], 3, "conflict")
        self.verify(self.call(winner, copy=self.copy), 0, "already_reserved")
        if os.name == "posix":
            alias = self.directory / "same-physical-root"
            alias.symlink_to(self.copy, target_is_directory=True)
            self.verify(self.call(loser, copy=alias), 3, "conflict")
        self.verify(self.call(loser, copy=self.linked), 0, "reserved")

    def test_exact_close_and_old_replay_do_not_release_successor(self):
        self.verify(self.call("A", copy=self.copy), 0, "reserved")
        before = self.record.read_bytes()
        for options in ({"copy": self.linked}, {"attempt": "wrong"}, {"revision": "b" * 64}):
            self.verify(self.call("A", close=True, **({"copy": self.copy} | options)), 3, "conflict")
            self.assertEqual(self.record.read_bytes(), before)
        self.verify(self.call("A", copy=self.copy, close=True), 0, "closed")
        self.verify(self.call("B", copy=self.copy), 0, "reserved")
        self.verify(self.call("A", copy=self.copy, close=True), 0, "already_closed")
        self.verify(self.call("B", copy=self.copy, inspect=True), 0, "active")
        self.verify(self.call("C", copy=self.copy), 3, "conflict")

    def test_legacy_and_worktree_mode_cannot_mix(self):
        self.verify(self.call("A"), 0, "reserved")
        before = self.record.read_bytes()
        self.assertEqual(self.call("B", copy=self.copy).returncode, 1)
        self.assertEqual(self.record.read_bytes(), before)
        self.state = self.directory / "guarded-state"
        self.state.mkdir()
        self.record = self.state / self.record.name
        self.verify(self.call("A", copy=self.copy, inspect=True), 0, "not_recorded")
        self.assertEqual(list(self.state.iterdir()), [])
        self.verify(self.call("A", copy=self.copy), 0, "reserved")
        before = self.record.read_bytes()
        self.assertEqual(self.call("B").returncode, 1)
        self.assertEqual(self.call("A", inspect=True).returncode, 1)
        self.assertEqual(self.record.read_bytes(), before)

    def budget(self, project="demo", worktree=None, *, returning=False, bound=True):
        ledger = self.directory / "budget"
        ledger.mkdir(exist_ok=True)
        args = ["budget-reserve", "--state-dir", str(ledger), "--project", project, "--task", "A",
                "--attempt", "first", "--period", "dec", "--units", "10",
                "--task-limit", "70", "--project-limit", "70", "--period-limit", "70"]
        if bound:
            args += ["--claim-state-dir", str(self.state), "--input-revision", REV]
        if worktree is not None:
            args += ["--worktree", str(worktree)]
        if returning:
            args += ["--return", "--confirm-stopped-no-spend"]
        return subprocess.run((sys.executable, "-B", "-m", "project_controller", *args),
                              cwd=git_fixture.ROOT, capture_output=True, timeout=15, check=False)

    def test_guarded_budget_return_requires_exact_guard_and_preserves_legacy_replay(self):
        self.verify(self.budget("legacy", bound=False), 0, "reserved")
        self.verify(self.call("A", copy=self.copy), 0, "reserved")
        receipt = self.verify(self.budget(worktree=self.copy), 0, "reserved")
        self.assertEqual(receipt["remaining"], {"task": 60, "project": 60, "period": 50})
        self.verify(self.budget(worktree=self.copy), 0, "already_reserved")
        legacy_mode = self.budget()
        self.assertEqual((legacy_mode.returncode, legacy_mode.stdout), (1, b""))
        self.verify(self.budget(worktree=self.linked), 4, "conflict")
        self.verify(self.call("A", copy=self.copy, close=True), 0, "closed")
        legacy_return = self.budget(returning=True)
        self.assertEqual((legacy_return.returncode, legacy_return.stdout), (1, b""))
        refund = self.verify(self.budget(worktree=self.copy, returning=True), 0, "returned")
        self.assertEqual(refund["remaining"], {"task": 70, "project": 70, "period": 60})
        self.verify(self.budget(worktree=self.copy, returning=True), 0, "already_returned")
        self.verify(self.budget("legacy", bound=False), 0, "already_reserved")

    def test_guarded_upgrade_keeps_ordinary_bound_records_replayable(self):
        guarded = self.state
        ordinary = self.directory / "ordinary"
        ordinary.mkdir()
        self.state = ordinary
        self.verify(self.call("A"), 0, "reserved")
        self.verify(self.budget("ordinary"), 0, "reserved")
        self.state = guarded
        self.verify(self.call("A", copy=self.copy), 0, "reserved")
        self.verify(self.budget(worktree=self.copy), 0, "reserved")
        self.state = ordinary
        self.verify(self.budget("ordinary"), 0, "already_reserved")
        self.verify(self.call("A", close=True), 0, "closed")
        refund = self.verify(self.budget("ordinary", returning=True), 0, "returned")
        self.assertEqual(refund["remaining"], {"task": 70, "project": 70, "period": 60})

    def test_guarded_budget_refuses_replaced_root_or_git_directory(self):
        self.verify(self.call("A", copy=self.copy), 0, "reserved")
        self.verify(self.budget(worktree=self.copy), 0, "reserved")
        ledger, = (self.directory / "budget").glob("*.sqlite3")
        expected = ledger.read_bytes()
        for replaced in (self.copy / ".git", self.copy):
            with self.subTest(replaced=replaced.name):
                old = replaced.with_name(replaced.name + "-original")
                replaced.rename(old)
                try:
                    shutil.copytree(old, replaced)
                    self.verify(self.budget(worktree=self.copy), 4, "conflict")
                    self.assertEqual(ledger.read_bytes(), expected)
                finally:
                    if replaced.exists():
                        # Git can mark pack files read-only on Windows.
                        for file in replaced.rglob("*"):
                            if file.is_file():
                                file.chmod(0o600)
                        shutil.rmtree(replaced)
                    old.rename(replaced)
        self.verify(self.call("A", copy=self.copy, close=True), 0, "closed")
        old = self.copy / ".git-original"
        (self.copy / ".git").rename(old)
        shutil.copytree(old, self.copy / ".git")
        self.verify(self.budget(worktree=self.copy, returning=True), 4, "conflict")
        self.assertEqual(ledger.read_bytes(), expected)

    def test_move_or_replacement_does_not_clear_an_active_worktree(self):
        self.verify(self.call("A", copy=self.copy), 0, "reserved")
        before = self.record.read_bytes()
        moved = self.directory / "moved"
        self.copy.rename(moved)
        self.verify(self.call("B", copy=moved), 3, "conflict")
        self.assertEqual(self.call("B", copy=self.copy).returncode, 1)
        self.copy.mkdir()
        self.repo.git("init", "-q")
        self.verify(self.call("B", copy=self.copy), 3, "conflict")
        self.verify(self.call("A", copy=self.copy, close=True), 3, "conflict")
        self.assertEqual(self.record.read_bytes(), before)

    def test_missing_metadata_or_bare_repository_cannot_reserve(self):
        self.verify(self.call("A", copy=self.copy), 0, "reserved")
        before = self.record.read_bytes()
        invalid = self.directory / "invalid"
        invalid.mkdir()
        self.assertEqual(self.call("D", copy=invalid).returncode, 1)
        self.repo.git("init", "--bare", "-q", str(invalid))
        self.assertEqual(self.call("D", copy=invalid).returncode, 1)
        if os.name == "posix":
            loop = self.directory / "private-loop"
            loop.symlink_to(loop, target_is_directory=True)
            response = self.call("D", copy=loop)
            self.assertEqual((response.returncode, response.stdout), (1, b""))
            self.assertNotIn(b"Traceback", response.stderr)
            self.assertNotIn(b"private-loop", response.stderr)
        self.assertEqual(self.record.read_bytes(), before)
