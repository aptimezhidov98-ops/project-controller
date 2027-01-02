"""Quiescent recovery across actual local stores; only disposable synthetic data."""

import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from examples import rehearse_cross_storage as rehearsal
from project_controller.git_change_inventory import _environment, _find_git


class RehearsalGitIsolationTests(unittest.TestCase):
    def test_inherited_git_location_and_configuration_cannot_redirect_fixture(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            alternate, designated, template = (root / name for name in ("alternate", "designated", "template"))
            for path in (alternate, designated, template):
                path.mkdir(mode=0o700)
            git = _find_git(root)
            # Establish the alternate only in our own disposable directory.
            subprocess.run([git, "init", "-q", "--template="], cwd=alternate, env=_environment(),
                           check=True, timeout=15, stdin=subprocess.DEVNULL)
            subprocess.run([git, "config", "user.name", "Unchanged alternate"], cwd=alternate,
                           env=_environment(), check=True, timeout=15, stdin=subprocess.DEVNULL)
            (template / "unexpected-template-marker").write_bytes(b"not a hook")
            config = root / "global-config"
            config.write_text('[init]\n\ttemplateDir = "' + template.as_posix() + '"\n', encoding="utf-8")
            original = rehearsal.capture(alternate)
            # This is deliberately limited to two disposable synthetic repos.
            with patch.dict(os.environ, {"GIT_DIR": str(alternate / ".git"), "GIT_WORK_TREE": str(alternate),
                                         "GIT_CONFIG_GLOBAL": str(config), "GIT_TEMPLATE_DIR": str(template),
                                         "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.autocrlf",
                                         "GIT_CONFIG_VALUE_0": "true"}):
                fixture = rehearsal.seed(designated)
                repo = designated / "project"
                self.assertEqual(Path(fixture.project.path), repo)
                self.assertEqual(rehearsal.capture(alternate), original)
                self.assertTrue((repo / ".git" / "config").is_file())
                self.assertEqual(rehearsal._git(repo, "config", "--local", "user.name"), "Recovery fixture")
                self.assertFalse((repo / ".git" / "unexpected-template-marker").exists())
                self.assertEqual(rehearsal._git(repo, "config", "--get", "core.hooksPath"), os.devnull)
                self.assertEqual(rehearsal._git(repo, "config", "--get", "core.autocrlf"), "false")


class CrossStorageRehearsalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.fixture = rehearsal.seed(self.root)
        self.source = self.fixture.source
        self.backup = self.root / "backup"
        self.restored = self.root / "restored"
        self.pin = rehearsal.capture(self.source, omit_receiver=True)
        self.original = rehearsal.capture(self.source)
        self.known = rehearsal.observe(self.source, self.fixture.project, self.fixture.ticket)
        self.assertEqual(self.known["balance"], [[70, 25]])
        self.assertEqual(self.known["reservations"], [["rehearsal", "A", "A-1", "rehearsal", 45]])
        self.assertEqual(self.known["attempt"][0], "dispatch_started")
        self.assertEqual(self.known["claim_state"], "active")
        self.assertEqual(self.known["checkpoint"]["status"], "committed")
        self.assertEqual(self.known["map"].get("current"), True)
        self.assertEqual({row["id"]: row["stage"] for row in self.known["plan"]["tasks"]},
                         {"A": "assigned", "B": "blocked", "C": "blocked", "D": "assigned"})
        self.assertEqual([row[3] for row in self.known["facts"]], ["budget_reserved", "prepared", "reserved"])
        self.assertEqual(rehearsal.reconcile(self.fixture, self.known)["status"], "accepted")
        self.assertEqual(rehearsal.capture(self.source), self.original)

    def publish(self):
        rehearsal.copy_bundle(self.source, self.backup, self.pin, omit_receiver=True)
        self.assertEqual(rehearsal.capture(self.backup), self.pin)
        self.assertFalse((self.backup / "coordinator" / "fake.sqlite3").exists())

    def test_exact_snapshot_restored_without_rolling_back_live_receiver_or_admission(self):
        self.publish()
        # The independent fake receives a result after the local cut. Its history
        # must stay newer than the copied coordinator; never restore the fake.
        independent = rehearsal.accept_independent(self.fixture)
        self.assertEqual((independent["status"], independent["submissions"]), ("accepted", 1))
        late = rehearsal.complete(self.fixture)
        self.assertEqual(late["status"], "result_received")
        live = rehearsal.capture(self.source)
        self.assertNotEqual(live, self.original)
        before_receiver = rehearsal.receiver_rows(self.fixture)
        self.assertEqual([len(rows) for rows in before_receiver], [2, 5])
        self.assertEqual([row[0] for row in before_receiver[0]], ["A", "D"])
        with closing(sqlite3.connect((self.source / "budget/budget-reservations-v1.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT remaining FROM budgets WHERE kind='period'").fetchall(), [(5,)])
        rehearsal.copy_bundle(self.backup, self.restored, self.pin)
        observed = rehearsal.observe(self.restored, self.fixture.project, self.fixture.ticket)
        self.assertEqual(observed["workspace"], self.known["workspace"])
        for field in ("plan", "balance", "reservations", "stored_binding", "attempt", "facts", "claim_state"):
            self.assertEqual(observed[field], self.known[field], field)
        self.assertNotEqual(observed["claim_registry"], self.known["claim_registry"])
        self.assertEqual(observed["checkpoint"]["status"], "unconfirmed")
        self.assertEqual(observed["map"], {"status": "unconfirmed_receipt"})
        self.assertEqual(observed["reserve"]["returncode"], 1)
        self.assertEqual(observed["reserve"]["stdout"], "")
        self.assertEqual(observed["checkpoint"]["authorization"], "not_evaluated")
        self.assertEqual(rehearsal.reject_relocated_claim(self.fixture, self.restored)["reason"],
                         "reservation_binding_conflict")
        # A stale generation cannot turn unrelated history into a received result.
        stale = {**observed, "attempt": [observed["attempt"][0], "different-generation"]}
        self.assertEqual(rehearsal.reconcile(self.fixture, stale)["status"], "unknown")
        result = rehearsal.reconcile(self.fixture, observed)
        self.assertEqual(result["status"], "result_received")
        self.assertEqual(result["next_action"], "review_result")
        self.assertEqual(result["authorization"], "not_evaluated")
        self.assertEqual(rehearsal.receiver_rows(self.fixture), before_receiver)
        self.assertEqual(rehearsal.capture(self.source), live)
        self.assertEqual(rehearsal.capture(self.backup), self.pin)
        self.assertEqual(rehearsal.capture(self.restored), self.pin)

    def test_invalid_prior_snapshot_and_incomplete_parts_are_not_published(self):
        self.publish()
        path = self.backup / "workspace" / "workspace.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE messages SET body='valid but no longer verified'")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        altered = rehearsal.capture(self.backup)
        with self.assertRaises(ValueError):
            rehearsal.copy_bundle(self.backup, self.restored, self.pin)
        self.assertFalse(self.restored.exists())
        self.assertEqual(rehearsal.capture(self.backup), altered)
        self.assertEqual(rehearsal.capture(self.source), self.original)
        # An independently valid SQLite file is insufficient without the other
        # store's external checkpoint, even if its own schema is unchanged.
        shutil.copyfile(self.source / "workspace" / "workspace.sqlite3", path)
        self.assertEqual(rehearsal.capture(self.backup), self.pin)
        checkpoint = self.backup / "checkpoint" / "budget-checkpoint-v1.json"
        checkpoint.unlink()
        with self.assertRaises(ValueError):
            rehearsal.copy_bundle(self.backup, self.restored, self.pin)
        self.assertFalse(self.restored.exists())

    def test_failed_or_changed_copy_preserves_source_and_prior_destination(self):
        self.publish()
        with self.assertRaises(ValueError):
            rehearsal.copy_bundle(self.source, self.backup, self.pin, omit_receiver=True)
        self.assertEqual(rehearsal.capture(self.backup), self.pin)
        copytree = shutil.copytree

        def changed(*args, **kwargs):
            copied = Path(copytree(*args, **kwargs))
            if (copied / "coordinator" / "plan.json").exists():
                (copied / "coordinator" / "plan.json").write_bytes(b"{}")
            return copied

        with patch.object(rehearsal.shutil, "copytree", side_effect=changed), self.assertRaises(ValueError):
            rehearsal.copy_bundle(self.backup, self.restored, self.pin)
        self.assertFalse(self.restored.exists())
        self.assertEqual(rehearsal.capture(self.backup), self.pin)
        self.assertEqual(rehearsal.capture(self.source), self.original)


if __name__ == "__main__":
    unittest.main()
