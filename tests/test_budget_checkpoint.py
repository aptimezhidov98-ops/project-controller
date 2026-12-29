"""Opt-in protected local budgets; a separate trusted checkpoint detects partial rollback."""

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "rehearse_coordinator_restart.py"
REVISION = "a" * 64
UNSET = object()


class ProtectedBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.directory("budget")
        self.anchor = self.directory("checkpoint")
        self.ledger = self.state / "budget-reservations-v1.sqlite3"

    def directory(self, name):
        path = self.root / name
        path.mkdir(mode=0o700)
        return path

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, args)],
                              cwd=ROOT, capture_output=True, check=False, timeout=15)

    def checkpoint(self, operation, *, state=None, anchor=None, pin=None):
        args = ["budget-checkpoint", operation, "--state-dir", state or self.state,
                "--checkpoint-dir", anchor or self.anchor]
        if pin is not None:
            args.extend(("--checkpoint-sha256", pin))
        return self.cli(*args)

    def report(self, result, code=0):
        self.assertEqual((result.returncode, result.stderr), (code, b""), result.stdout)
        return json.loads(result.stdout)

    def checkpoint_file(self):
        candidates = sorted(self.anchor.glob("*.json"))
        self.assertEqual(len(candidates), 1)
        return candidates[0]

    def manifest(self):
        candidates = sorted(self.state.glob("*.json"))
        self.assertEqual(len(candidates), 1)
        return candidates[0]

    def digest(self):
        return hashlib.sha256(self.checkpoint_file().read_bytes()).hexdigest()

    def status(self, code=0, expected="committed"):
        result = self.report(self.checkpoint("status"), code)
        self.assertEqual(result["status"], expected)
        self.assertEqual(result["checkpoint_sha256"], self.digest())
        return result

    @staticmethod
    def payloads(*directories):
        # Existing lock sidecars are infrastructure; the durable budget and
        # checkpoint records must not change on observations or refusal.
        return {str(path): path.read_bytes() for directory in directories
                for path in directory.iterdir() if path.is_file()}

    def init_pair(self):
        self.report(self.checkpoint("init"))
        self.assertTrue(self.ledger.is_file())
        self.manifest()
        with closing(sqlite3.connect(f"{self.ledger.as_uri()}?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (4,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reservations").fetchone(), (0,))
        report = self.status()
        self.assertIs(type(report["generation"]), int)
        self.assertGreaterEqual(report["generation"], 0)
        return report

    def reserve_args(self, *, state=None, anchor=UNSET, project="alpha", task="A", attempt="A-1",
                     units=45, claims=None, returning=False):
        if anchor is UNSET:
            anchor = self.anchor
        args = ["budget-reserve", "--state-dir", state or self.state, "--project", project,
                "--task", task, "--period", "rehearsal", "--attempt", attempt, "--units", units,
                "--task-limit", 70, "--project-limit", 70, "--period-limit", 70]
        if anchor is not None:
            args.extend(("--checkpoint-dir", anchor))
        if claims is not None:
            args.extend(("--claim-state-dir", claims, "--input-revision", REVISION))
        if returning:
            args.extend(("--return", "--confirm-stopped-no-spend"))
        return args

    def reserve(self, **options):
        return self.cli(*self.reserve_args(**options))

    def claim(self, claims, *, closing=False):
        args = ["claim", "--state-dir", claims, "--task-id", "A",
                "--input-revision", REVISION, "--attempt-id", "A-1"]
        if closing:
            args.extend(("--close", "--confirm-stopped"))
        return self.report(self.cli(*args))

    def budget(self):
        with closing(sqlite3.connect(f"{self.ledger.as_uri()}?mode=ro", uri=True)) as db:
            balances = db.execute("SELECT initial, remaining FROM budgets WHERE kind='period'").fetchall()
            reservations = db.execute("SELECT project, task, attempt, units FROM reservations "
                                      "ORDER BY project, task, attempt").fetchall()
        return balances, reservations

    def assert_refused(self, result):
        self.assertIn(result.returncode, (1, 4), result.stdout)

    def test_exact_reserve_return_and_replay_advance_only_real_mutations(self):
        initialized = self.init_pair()
        claims = self.directory("claims")
        self.assertEqual(self.claim(claims)["status"], "reserved")
        manifest = self.manifest().read_bytes()
        reserved = self.report(self.reserve(claims=claims))
        self.assertEqual((reserved["status"], reserved["remaining"]["period"]), ("reserved", 25))
        self.assertEqual((reserved["accounting"], reserved["authorization"]), ("simulation_only", "not_evaluated"))
        first = self.status()
        self.assertEqual(first["generation"], initialized["generation"] + 1)
        self.assertNotEqual(first["checkpoint_sha256"], initialized["checkpoint_sha256"])
        stable = self.payloads(self.state, self.anchor)
        self.assertEqual(self.report(self.reserve(claims=claims))["status"], "already_reserved")
        self.assertEqual(self.report(self.reserve(claims=claims, units=44), 4)["reason"], "attempt_conflict")
        self.assertEqual(self.report(self.reserve(project="beta"), 4)["reason"], "insufficient_balance")
        unchanged = self.status()
        self.assertEqual((unchanged["generation"], unchanged["checkpoint_sha256"]),
                         (first["generation"], first["checkpoint_sha256"]))
        self.assertEqual(self.payloads(self.state, self.anchor), stable)
        self.assertEqual(self.claim(claims, closing=True)["status"], "closed")
        returned = self.report(self.reserve(claims=claims, returning=True))
        self.assertEqual((returned["status"], returned["remaining"]["period"]), ("returned", 70))
        final = self.status()
        self.assertEqual(final["generation"], first["generation"] + 1)
        self.assertNotEqual(final["checkpoint_sha256"], first["checkpoint_sha256"])
        stable = self.payloads(self.state, self.anchor)
        self.assertEqual(self.report(self.reserve(claims=claims, returning=True))["status"], "already_returned")
        self.assert_refused(self.reserve(claims=claims))
        unchanged = self.status()
        self.assertEqual((unchanged["generation"], unchanged["checkpoint_sha256"]),
                         (final["generation"], final["checkpoint_sha256"]))
        self.assertEqual(self.payloads(self.state, self.anchor), stable)
        self.assertEqual(self.manifest().read_bytes(), manifest)

    def test_new_mode_cannot_migrate_legacy_or_fall_back_after_database_loss(self):
        legacy, spare = self.directory("legacy"), self.directory("spare")
        self.assertEqual(self.report(self.reserve(state=legacy, anchor=None))["status"], "reserved")
        old = self.payloads(legacy, spare)
        self.assert_refused(self.checkpoint("init", state=legacy, anchor=spare))
        self.assertEqual(self.payloads(legacy, spare), old)
        self.assertEqual(self.report(self.reserve(state=legacy, anchor=None))["status"], "already_reserved")
        self.init_pair()
        self.report(self.reserve())
        protected = self.payloads(self.state, self.anchor)
        self.assert_refused(self.reserve(anchor=None, project="beta"))
        self.assert_refused(self.checkpoint("init"))
        self.assertEqual(self.payloads(self.state, self.anchor), protected)
        self.ledger.rename(self.root / "stopped-ledger.sqlite3")
        missing = self.payloads(self.state, self.anchor)
        self.assertFalse(self.ledger.exists())
        for result in (self.reserve(anchor=None, project="beta"), self.reserve(project="beta"),
                       self.checkpoint("init"), self.checkpoint("status")):
            self.assert_refused(result)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.payloads(self.state, self.anchor), missing)

    def test_checkpoint_pair_is_separate_and_wrong_or_recreated_anchor_is_not_accepted(self):
        inner = self.state / "nested"
        reverse = self.anchor / "nested"
        inner.mkdir(mode=0o700)
        reverse.mkdir(mode=0o700)
        pairs = ((self.state, self.state), (self.state, inner), (reverse, self.anchor))
        for state, anchor in pairs:
            with self.subTest(state=state.name, anchor=anchor.name):
                self.assertNotEqual(self.checkpoint("init", state=state, anchor=anchor).returncode, 0)
                self.assertFalse(self.ledger.exists())
                self.assertEqual(self.payloads(self.state, self.anchor, inner, reverse), {})
        inner.rmdir()
        reverse.rmdir()
        self.init_pair()
        other_state, other_anchor = self.directory("other-budget"), self.directory("other-checkpoint")
        self.report(self.checkpoint("init", state=other_state, anchor=other_anchor))
        stable = self.payloads(self.state, self.anchor, other_state, other_anchor)
        self.assert_refused(self.checkpoint("status", anchor=other_anchor))
        self.assert_refused(self.reserve(anchor=other_anchor))
        self.assertEqual(self.payloads(self.state, self.anchor, other_state, other_anchor), stable)
        moved = self.root / "old-checkpoint"
        self.anchor.rename(moved)
        shutil.copytree(moved, self.anchor)
        stable = self.payloads(self.state, self.anchor)
        self.assert_refused(self.checkpoint("status"))
        self.assert_refused(self.reserve())
        self.assertEqual(self.payloads(self.state, self.anchor), stable)

    def test_concurrent_initialization_and_reservation_share_one_pair(self):
        barrier = Barrier(2, timeout=5)

        def init():
            barrier.wait()
            return self.checkpoint("init")

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(init) for _ in range(2)]
            results = [future.result(timeout=15) for future in outcomes]
        self.assertEqual(sum(result.returncode == 0 for result in results), 1)
        first = self.status()
        self.manifest()
        barrier = Barrier(2, timeout=5)

        def debit(project):
            barrier.wait()
            return self.reserve(project=project)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(debit, project) for project in ("alpha", "beta")]
            results = [future.result(timeout=15) for future in outcomes]
        self.assertEqual(sorted(result.returncode for result in results), [0, 4])
        self.assertEqual(self.status()["generation"], first["generation"] + 1)
        self.assertEqual(self.budget()[0], [(70, 25)])
        self.assertEqual(len(self.budget()[1]), 1)

    def rehearsal(self, directory, *args):
        result = subprocess.run([sys.executable, "-B", str(EXAMPLE), "--directory", str(directory), *map(str, args)],
                                cwd=ROOT, capture_output=True, check=False, timeout=15)
        self.assertEqual(result.stderr, b"")
        if result.returncode == 75:
            self.assertEqual(result.stdout, b"")
            return 75, None
        return result.returncode, json.loads(result.stdout)

    def receiver(self, directory):
        path = directory / "fake.sqlite3"
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            return db.execute("SELECT task, attempt, count(*) FROM submissions "
                              "GROUP BY task, attempt ORDER BY task, attempt").fetchall()

    def test_protected_budget_rollback_blocks_other_project_first_in_either_order(self):
        for source_name, other_name in (("alpha", "beta"), ("beta", "alpha")):
            with self.subTest(source=source_name), tempfile.TemporaryDirectory() as work:
                source, other = Path(work) / source_name, Path(work) / other_name
                # Use distinct budget/checkpoint pairs for the two directions.
                original = self.state, self.anchor, self.ledger
                self.state, self.anchor = Path(work) / "budget", Path(work) / "checkpoint"
                self.ledger = self.state / "budget-reservations-v1.sqlite3"
                for folder in (source, other, self.state, self.anchor):
                    folder.mkdir(mode=0o700)
                try:
                    self.init_pair()
                    for folder in (source, other):
                        code, _ = self.rehearsal(folder, "init", "--budget-dir", self.state,
                                                 "--budget-project", folder.name,
                                                 "--budget-checkpoint-dir", self.anchor)
                        self.assertEqual(code, 0)
                    self.assertEqual(self.rehearsal(source, "submit", "D")[0], 0)
                    previous = self.ledger.read_bytes()
                    info = self.ledger.stat()
                    self.assertEqual(self.budget()[0], [(70, 50)])
                    self.assertEqual(self.rehearsal(source, "submit", "A")[0], 0)
                    self.assertEqual(self.budget()[0], [(70, 5)])
                    self.ledger.write_bytes(previous)
                    current = self.ledger.stat()
                    self.assertEqual((current.st_dev, current.st_ino), (info.st_dev, info.st_ino))
                    stable = self.payloads(self.state, self.anchor)
                    self.assert_refused(self.checkpoint("status"))
                    code, report = self.rehearsal(other, "submit", "A")
                    self.assertEqual((code, report["status"], report["reason"], report["submissions"]),
                                     (4, "unknown", "budget_unconfirmed", 0))
                    self.assertEqual(self.receiver(other), [])
                    self.assertEqual(self.receiver(source), [("A", "A-1", 1), ("D", "D-1", 1)])
                    # The prior receipt remains historical, not permission
                    # to create another debit or submission.
                    self.rehearsal(source, "inspect", "A")
                    self.assertEqual(self.receiver(source), [("A", "A-1", 1), ("D", "D-1", 1)])
                    self.assertEqual(self.payloads(self.state, self.anchor), stable)
                finally:
                    self.state, self.anchor, self.ledger = original

    def test_committed_checkpoint_rollback_alone_cannot_be_reconciled_as_pending(self):
        self.init_pair()
        previous = self.checkpoint_file().read_bytes()
        self.report(self.reserve())
        self.checkpoint_file().write_bytes(previous)
        stable = self.payloads(self.state, self.anchor)
        self.assert_refused(self.checkpoint("status"))
        self.assert_refused(self.checkpoint("reconcile-pending", pin=self.digest()))
        self.assert_refused(self.reserve(project="beta"))
        self.assertEqual(self.payloads(self.state, self.anchor), stable)
        self.checkpoint_file().write_bytes(b"{}")
        stable = self.payloads(self.state, self.anchor)
        self.assert_refused(self.checkpoint("status"))
        self.assert_refused(self.checkpoint("reconcile-pending", pin=self.digest()))
        self.assert_refused(self.reserve(project="beta"))
        self.assertEqual(self.payloads(self.state, self.anchor), stable)

    def test_protected_snapshot_requires_matching_opt_in_and_does_not_change_records(self):
        self.init_pair()
        self.report(self.reserve())
        policy = self.root / "policy.json"
        policy.write_text(json.dumps({"budget": 70, "project_budget": {"budget": 70, "spent": 0},
                                      "period_budget": {"budget": 70, "spent": 0},
                                      "models": [{"model": "chosen", "effort": "medium",
                                                  "available": True, "cost": 45}]}), encoding="utf-8")
        args = ("recommend", "development", "--policy", policy, "--all-budgets", "--spent", 0,
                "--check-pair", "chosen", "medium", "--reservation-snapshot", self.state, "alpha", "A", "rehearsal")
        stable = self.payloads(self.state, self.anchor)
        known = self.report(self.cli(*args, "--checkpoint-dir", self.anchor))["reservation_snapshot"]
        self.assertEqual((known["status"], known["remaining"]["period"]), ("insufficient_at_snapshot", 25))
        wrong = self.directory("wrong-checkpoint")
        for options in ((), ("--checkpoint-dir", wrong)):
            unknown = self.report(self.cli(*args, *options))["reservation_snapshot"]
            self.assertEqual((unknown["status"], unknown["remaining"]),
                             ("incomplete", {"task": None, "project": None, "period": None}))
        self.assertEqual(self.payloads(self.state, self.anchor), stable)

    def break_publication(self, stage, **options):
        # Stop in a separate process at the real atomic checkpoint-file
        # replacement, not at a production bypass. Only Unix/Windows local
        # cooperative process interruption is modeled, not loss of power.
        script = """
import os
import sys
from pathlib import Path
from project_controller.__main__ import main
target = Path(sys.argv[1]).resolve()
stage = sys.argv[2]
original = os.replace
calls = 0
def replace(source, destination, *args, **kwargs):
    global calls
    matched = Path(destination).resolve() == target
    if matched:
        calls += 1
        phase = "pending" if calls == 1 else "committed"
        if stage == "before_" + phase:
            os._exit(73)
    result = original(source, destination, *args, **kwargs)
    if matched and stage == "after_" + phase:
        os._exit(73)
    return result
os.replace = replace
sys.argv = ["project-controller", *sys.argv[3:]]
raise SystemExit(main())
"""
        args = [sys.executable, "-B", "-c", script, str(self.checkpoint_file()), stage,
                *map(str, self.reserve_args(**options))]
        result = subprocess.run(args, cwd=ROOT, capture_output=True, check=False, timeout=15)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (73, b"", b""))

    def test_pending_crash_reconciliation_requires_exact_digest_and_previous_or_next_database(self):
        for stage, pending, applied in (("before_pending", False, False), ("after_pending", True, False),
                                        ("before_committed", True, True), ("after_committed", False, True)):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as work:
                original = self.state, self.anchor, self.ledger
                self.state, self.anchor = Path(work) / "budget", Path(work) / "checkpoint"
                self.ledger = self.state / "budget-reservations-v1.sqlite3"
                self.state.mkdir(mode=0o700)
                self.anchor.mkdir(mode=0o700)
                try:
                    first = self.init_pair()
                    self.break_publication(stage)
                    if pending:
                        observed = self.status(4, "pending")
                        stable = self.payloads(self.state, self.anchor)
                        self.assert_refused(self.reserve())
                        self.assert_refused(self.reserve(project="beta"))
                        self.assert_refused(self.checkpoint("reconcile-pending", pin="0" * 64))
                        self.assertEqual(self.payloads(self.state, self.anchor), stable)
                        before = self.ledger.read_bytes()
                        self.report(self.checkpoint("reconcile-pending", pin=observed["checkpoint_sha256"]))
                        self.assertEqual(self.ledger.read_bytes(), before)
                    current = self.status()
                    self.assertEqual(current["generation"], first["generation"] + int(applied))
                    result = self.report(self.reserve())
                    self.assertEqual(result["status"], "already_reserved" if applied else "reserved")
                    self.assertEqual(self.budget(), ([(70, 25)], [("alpha", "A", "A-1", 45)]))
                    self.assertEqual(self.status()["generation"], first["generation"] + 1)
                finally:
                    self.state, self.anchor, self.ledger = original

    def test_pending_with_database_older_than_both_ends_remains_blocked(self):
        self.init_pair()
        initial = self.ledger.read_bytes()
        self.report(self.reserve(project="beta", task="D", attempt="D-1", units=20))
        self.break_publication("before_committed")
        pending = self.status(4, "pending")
        self.ledger.write_bytes(initial)
        stable = self.payloads(self.state, self.anchor)
        self.assert_refused(self.checkpoint("reconcile-pending", pin=pending["checkpoint_sha256"]))
        self.assert_refused(self.reserve())
        self.assertEqual(self.payloads(self.state, self.anchor), stable)


    def test_explicit_reconcile_pin_and_checkpoint_flags_are_required_once(self):
        for result in (self.checkpoint("reconcile-pending"), self.checkpoint("status", pin="0" * 64),
                       self.cli("budget-checkpoint", "init", "--state-dir", self.state,
                                "--checkpoint-dir", self.anchor, "--checkpoint-dir", self.anchor),
                       self.cli(*self.reserve_args(), "--checkpoint-dir", self.anchor),
                       self.cli("recommend", "routine", "--policy", self.root / "missing.json",
                                "--checkpoint-dir", self.anchor)):
            self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertEqual(self.payloads(self.state, self.anchor), {})

    def test_pending_blocks_previously_reserved_send_until_explicit_reconciliation(self):
        self.init_pair()
        project = self.directory("project")
        code, _ = self.rehearsal(project, "init", "--budget-dir", self.state,
                                 "--budget-project", "alpha", "--budget-checkpoint-dir", self.anchor)
        self.assertEqual(code, 0)
        code, _ = self.rehearsal(project, "submit", "A", "--interrupt-after-ready")
        self.assertEqual(code, 75)
        self.assertEqual(self.budget()[0], [(70, 25)])
        self.assertEqual(self.receiver(project), [])
        # Another legitimate debit reaches SQLite but not the final committed
        # checkpoint. The already-reserved alpha A remains exact yet may not send.
        self.break_publication("before_committed", project="beta", task="D", attempt="D-1", units=20)
        pending = self.status(4, "pending")
        stable = self.payloads(self.state, self.anchor)
        code, report = self.rehearsal(project, "submit", "A")
        self.assertEqual((code, report["status"], report["reason"], report["submissions"]),
                         (4, "unknown", "budget_unconfirmed", 0))
        self.assertEqual(self.receiver(project), [])
        self.assertEqual(self.payloads(self.state, self.anchor), stable)
        before = self.ledger.read_bytes()
        self.report(self.checkpoint("reconcile-pending", pin=pending["checkpoint_sha256"]))
        self.assertEqual(self.ledger.read_bytes(), before)
        code, report = self.rehearsal(project, "submit", "A")
        self.assertEqual((code, report["status"], report["submissions"]), (0, "accepted", 1))
        self.assertEqual(self.receiver(project), [("A", "A-1", 1)])
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(self.budget(), ([(70, 5)], [("alpha", "A", "A-1", 45), ("beta", "D", "D-1", 20)]))

    def test_checkpoint_lock_covers_local_send_commit_and_is_released_before_receiver(self):
        self.init_pair()
        project = self.directory("project")
        self.assertEqual(self.rehearsal(project, "init", "--budget-dir", self.state,
                                        "--budget-project", "alpha", "--budget-checkpoint-dir", self.anchor)[0], 0)
        self.assertEqual(self.rehearsal(project, "submit", "A", "--interrupt-after-ready")[0], 75)
        before = self.payloads(self.state, self.anchor)
        # Observe the actual existing coordinator transition, not a substitute
        # proof or synthetic lock. The rival process only tries the checkpoint lock.
        script = r"""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from rehearse_coordinator_restart import Fixture, main
project, checkpoint = Path(sys.argv[2]), Path(sys.argv[3])
root = Path(sys.argv[1]).parent
connect = sqlite3.connect
observations = {}
def lock_state():
    probe = (
        "import sys; from pathlib import Path; from project_controller.history_lock import history_lock\n"
        "try:\n with history_lock(Path(sys.argv[1]), timeout=0.10): print('available')\n"
        "except TimeoutError: print('held')"
    )
    result = subprocess.run([sys.executable, "-B", "-c", probe, str(checkpoint)],
                            cwd=root, capture_output=True, check=True, timeout=10)
    return result.stdout.decode("ascii").strip()
class Coordinator(sqlite3.Connection):
    boundary = False
    def execute(self, sql, parameters=()):
        result = super().execute(sql, parameters)
        if sql.startswith("UPDATE attempts SET state='dispatch_started'"):
            self.boundary = True
        return result
    def commit(self):
        if self.boundary:
            observations["at_commit"] = lock_state()
            self.boundary = False
        return super().commit()
def observe_connect(location, *args, **kwargs):
    if "coordinator.sqlite3" in str(location):
        kwargs["factory"] = Coordinator
    return connect(location, *args, **kwargs)
original_submit = Fixture.submit_fake
def submit_after_lock(self, ticket, generation):
    observations["at_receiver"] = lock_state()
    return original_submit(self, ticket, generation)
sqlite3.connect = observe_connect
Fixture.submit_fake = submit_after_lock
sys.argv = ["rehearsal", "--directory", str(project), "submit", "A"]
code = main()
print(json.dumps(observations))
raise SystemExit(code)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(EXAMPLE.parent),
                                 str(project), str(self.checkpoint_file())], cwd=ROOT,
                                capture_output=True, check=False, timeout=15)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        raw_report, raw_observations = result.stdout.splitlines()
        report, observations = json.loads(raw_report), json.loads(raw_observations)
        self.assertEqual((report["status"], report["submissions"]), ("accepted", 1))
        self.assertEqual(observations, {"at_commit": "held", "at_receiver": "available"})
        self.assertEqual(self.payloads(self.state, self.anchor), before)


    def test_inflight_legacy_write_observes_new_protected_marker_before_reporting_success(self):
        for applied in (False, True):
            with self.subTest(commit_already_happened=applied), tempfile.TemporaryDirectory() as work:
                state, anchor = Path(work) / "budget", Path(work) / "checkpoint"
                state.mkdir(mode=0o700)
                anchor.mkdir(mode=0o700)
                self._legacy_marker_race(state, anchor, applied)

    def _legacy_marker_race(self, state, anchor, applied):
        from project_controller import budget_checkpoint, budget_ledger

        init_ready, writer_boundary, marker_published = Event(), Event(), Event()
        create_manifest = budget_checkpoint.create_manifest
        persist = budget_ledger._persist
        connect = sqlite3.connect
        ledger = state / "budget-reservations-v1.sqlite3"

        def wait(event):
            if not event.wait(timeout=5):
                raise RuntimeError("Race fixture did not reach its selected boundary.")

        def paused_initializer(pair):
            # Real init already checked all paths were absent. Pause it
            # immediately before its exclusive publication.
            init_ready.set()
            wait(writer_boundary)
            result = create_manifest(pair)
            marker_published.set()
            return result

        def observe_boundary():
            writer_boundary.set()
            wait(marker_published)

        def observed_persist(db, request, balances):
            persist(db, request, balances)
            if not applied:
                observe_boundary()

        class ObservedConnection(sqlite3.Connection):
            def commit(self):
                super().commit()
                if applied:
                    observe_boundary()

        def observed_connect(location, *args, **kwargs):
            if "budget-reservations-v1.sqlite3" in str(location):
                kwargs["factory"] = ObservedConnection
            return connect(location, *args, **kwargs)

        request = budget_ledger.Reservation("alpha", "A", "rehearsal", "A-1", 45,
                                            budget_ledger.scoped_budgets("alpha", "A", "rehearsal", (70, 70, 70)))
        with (patch.object(budget_checkpoint, "create_manifest", paused_initializer),
              patch.object(budget_ledger, "_persist", observed_persist),
              patch.object(sqlite3, "connect", observed_connect),
              ThreadPoolExecutor(max_workers=2) as pool):
            initialized = pool.submit(budget_ledger.initialize_protected, str(state), str(anchor))
            wait(init_ready)
            legacy = pool.submit(budget_ledger.reserve_locally, str(state), request)
            # The competing legacy writer has already created SQLite.
            # Protected initialization must not replace it; its marker stays.
            with self.assertRaises(FileExistsError):
                initialized.result(timeout=15)
            with self.assertRaises(ValueError):
                legacy.result(timeout=15)
        self.assertTrue((state / budget_checkpoint.MANIFEST_NAME).is_file())
        self.assertEqual(list(anchor.glob("*.json")), [])
        with closing(connect(f"{ledger.as_uri()}?mode=ro", uri=True)) as db:
            if applied:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
                self.assertEqual(db.execute("SELECT project, task, attempt, units FROM reservations").fetchall(),
                                 [("alpha", "A", "A-1", 45)])
            else:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
                self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])
        stable = self.payloads(state, anchor)
        self.assert_refused(self.reserve(state=state, anchor=None))
        self.assert_refused(self.reserve(state=state, anchor=anchor))
        self.assert_refused(self.checkpoint("init", state=state, anchor=anchor))
        self.assertEqual(self.payloads(state, anchor), stable)

    def test_partial_protected_initialization_never_restarts_or_downgrades(self):
        script = """
import os
import sys
from project_controller import budget_checkpoint
from project_controller.__main__ import main
stage = sys.argv[1]
if stage == "after_manifest":
    original = budget_checkpoint.create_manifest
    def stopped(pair):
        original(pair)
        os._exit(73)
    budget_checkpoint.create_manifest = stopped
else:
    def stopped(*args, **kwargs):
        os._exit(73)
    budget_checkpoint.create_checkpoint = stopped
sys.argv = ["project-controller", *sys.argv[2:]]
raise SystemExit(main())
"""
        for stage, database_created in (("after_manifest", False), ("before_initial_checkpoint", True)):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as work:
                state, anchor = Path(work) / "budget", Path(work) / "checkpoint"
                state.mkdir(mode=0o700)
                anchor.mkdir(mode=0o700)
                result = subprocess.run([sys.executable, "-B", "-c", script, stage, "budget-checkpoint", "init",
                                         "--state-dir", str(state), "--checkpoint-dir", str(anchor)],
                                        cwd=ROOT, capture_output=True, check=False, timeout=15)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (73, b"", b""))
                self.assertEqual(len(list(state.glob("*.json"))), 1)
                self.assertEqual(list(anchor.glob("*.json")), [])
                ledger = state / "budget-reservations-v1.sqlite3"
                self.assertEqual(ledger.exists(), database_created)
                stable = self.payloads(state, anchor)
                self.assert_refused(self.checkpoint("init", state=state, anchor=anchor))
                self.assert_refused(self.checkpoint("status", state=state, anchor=anchor))
                self.assert_refused(self.reserve(state=state, anchor=None))
                self.assert_refused(self.reserve(state=state, anchor=anchor))
                self.assertEqual(self.payloads(state, anchor), stable)
                self.assertEqual(ledger.exists(), database_created)
