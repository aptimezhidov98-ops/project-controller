"""The documented offline quick-start really works from a fresh directory."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class OfflineRehearsalExampleTests(unittest.TestCase):
    def test_example_reopens_the_journal_and_separates_ready_from_blocked(self):
        repository = Path(__file__).resolve().parents[1]
        example = repository / "examples" / "rehearse_local_recovery.py"
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-B", str(example)], cwd=directory,
                                    capture_output=True, timeout=20, check=False)
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(result.stdout.decode("utf-8").splitlines(), [
            "plan: {'A': 'assigned', 'B': 'blocked', 'D': 'ready'}",
            "journal: unknown",
            "reopened: result_received simulated | alignment: match | B: blocked | prepare: ['D']",
            "different expected attempt: {'status': 'stale', 'reason': 'attempt_mismatch'}",
        ])
