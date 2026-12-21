"""Approval and preparation paths don't use any real Codex account."""

import os
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from project_controller.codex_probe_dialog import prepare_and_check


class CodexProbeDialogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_denial_creates_no_files_and_does_not_find_transport(self):
        with patch("project_controller.codex_probe_dialog.WindowsProbeTransport.from_installation") as probe:
            self.assertEqual(prepare_and_check(self.root, Event(), confirmed=False), "confirmation_required")
        probe.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_supported_binary_is_needed_before_dispatch(self):
        with patch("project_controller.codex_probe_dialog.WindowsProbeTransport.from_installation",
                   return_value=None):
            self.assertEqual(prepare_and_check(self.root, Event(), confirmed=True), "unavailable")

    def test_explicit_login_never_consumes_or_dispatches_a_probe(self):
        with patch("project_controller.codex_probe_dialog.WindowsProbeTransport.from_installation") as factory:
            transport = factory.return_value
            transport.verified.return_value.__enter__.return_value = True
            transport.sign_in.return_value = True
            self.assertEqual(prepare_and_check(self.root, Event(), confirmed=False, sign_in=True), "signed_in")
        transport.sign_in.assert_called_once_with()
        transport.submit.assert_not_called()
        self.assertFalse((self.root / "Project Controller" / "codex-connection-test" /
                          "codex-connection-started").exists())

    def test_shared_auth_file_is_rejected_without_inspecting_its_contents(self):
        profile = self.root / "Project Controller" / "codex-connection-test" / "codex-profile"
        profile.mkdir(parents=True)
        other = self.root / "other.json"
        other.write_text("test data", encoding="utf-8")
        os.link(other, profile / "auth.json")
        with patch("project_controller.codex_probe_dialog.WindowsProbeTransport.from_installation") as factory:
            self.assertEqual(prepare_and_check(self.root, Event(), confirmed=False, sign_in=True), "unknown")
        factory.assert_not_called()
        self.assertEqual(other.read_text(encoding="utf-8"), "test data")

    def test_login_does_not_touch_the_existing_custom_profile(self):
        profile = self.root / "Project Controller" / "codex-connection-test" / "codex-profile"
        profile.mkdir(parents=True)
        with (
            patch.dict(os.environ, {"CODEX_HOME": str(profile)}),
            patch("project_controller.codex_probe_dialog.WindowsProbeTransport.from_installation") as factory,
        ):
            self.assertEqual(prepare_and_check(self.root, Event(), confirmed=False, sign_in=True), "unknown")
        factory.assert_not_called()

    def test_two_windows_cannot_start_login_and_dispatch_together(self):
        path = self.root / "Project Controller" / "codex-connection-test"
        path.mkdir(parents=True)
        from project_controller.history_lock import history_lock

        with (
            history_lock(path / "profile"),
            patch("project_controller.codex_probe_dialog.WindowsProbeTransport.from_installation") as factory,
        ):
            self.assertEqual(prepare_and_check(self.root, Event(), confirmed=True), "unknown")
        factory.assert_not_called()

    def test_already_started_does_not_check_codex_again(self):
        path = self.root / "Project Controller" / "codex-connection-test"
        path.mkdir(parents=True)
        (path / "codex-connection-started").mkdir()
        with patch("project_controller.codex_probe_dialog.WindowsProbeTransport.from_installation") as probe:
            self.assertEqual(prepare_and_check(self.root, Event(), confirmed=True), "already_started")
        probe.assert_not_called()

    def test_redirected_state_directory_is_refused(self):
        real_folder = self.root / "Project Controller"
        real_folder.mkdir()
        with (
            patch("project_controller.codex_probe_dialog._local_directory",
                  side_effect=lambda path: path != real_folder),
            patch("project_controller.codex_probe_dialog.WindowsProbeTransport.from_installation") as probe,
        ):
            self.assertEqual(prepare_and_check(self.root, Event(), confirmed=True), "unknown")
        probe.assert_not_called()
        self.assertEqual(list(real_folder.iterdir()), [])
