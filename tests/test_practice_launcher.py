"""Check the offline practice launch boundary without opening a display."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from project_controller import practice_launcher as launcher


class PracticeLauncherTests(unittest.TestCase):
    def test_incomplete_or_frozen_copy_does_not_offer_practice(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            examples = root / "examples"
            examples.mkdir()
            with patch.object(launcher, "__file__", str(root / "project_controller" / "practice_launcher.py")):
                self.assertIsNone(launcher.practice_launcher())
                for filename in launcher._REQUIRED:
                    (examples / filename).touch()
                self.assertIsNotNone(launcher.practice_launcher())
                with patch.object(sys, "frozen", True, create=True):
                    self.assertIsNone(launcher.practice_launcher())

    def test_click_launches_only_fixed_rehearsal_and_suppresses_duplicate(self):
        root = Mock()
        opens = launcher._PracticeLauncher(Path("/app source/examples"), sys.executable)
        child = Mock()
        child.poll.return_value = None
        with (patch.dict(launcher.os.environ, {"PYTHONPATH": "elsewhere", "OPENAI_API_KEY": "test-key"}),
              patch.object(launcher.subprocess, "Popen", return_value=child) as popen):
            opens(root)
            opens(root)
        popen.assert_called_once()
        (argv,), kwargs = popen.call_args
        self.assertEqual(argv[:-1], [sys.executable, "-E", "-s", "-B"])
        self.assertEqual(Path(argv[-1]), opens.examples / launcher._ENTRY)
        self.assertEqual(kwargs["cwd"], opens.examples.parent)
        self.assertNotIn("PYTHONPATH", kwargs["env"])
        self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
        root.after.assert_called_once()

    def test_exited_process_reports_failure_and_can_be_reopened(self):
        root = Mock()
        opens = launcher._PracticeLauncher(Path("/app/examples"), sys.executable)
        failed, finished = Mock(), Mock()
        failed.poll.return_value = 1
        finished.poll.return_value = 0
        with (patch.object(launcher.subprocess, "Popen", side_effect=[failed, finished]) as popen,
              patch.object(opens, "_show_failure") as show):
            opens(root)
            opens(root)
        show.assert_called_once_with(root)
        self.assertEqual(popen.call_count, 2)
