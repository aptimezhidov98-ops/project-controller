"""Public offline practice subprocess and one-send workspace contracts."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from project_controller import practice_launcher as launcher
from project_controller.codex_probe_transport import probe_workspace

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "examples" / "rehearse_coordinator_screen.py"


class WorkspaceProtocolTests(unittest.TestCase):
    def child(self, *args):
        return subprocess.run([sys.executable, "-E", "-s", "-B", str(SCRIPT), *args],
                              cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=100)

    def test_describe_is_headless_and_reports_exact_conditional_budgets(self):
        response = self.child("--describe")
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertEqual(json.loads(response.stdout), {"schema_version": 1, "tasks": [
            {"task": "A", "units": 45, "limit": 70}, {"task": "D", "units": 20, "limit": 70},
        ]})

    def test_fixed_runner_reports_real_fixture_evidence_for_both_tasks(self):
        transport = launcher.practice_launcher()
        self.assertIsNotNone(transport)
        previews = transport.describe()
        self.assertEqual([(p.task, p.units, p.limit) for p in previews], [("A", 45, 70), ("D", 20, 70)])
        for task in ("A", "D"):
            result = transport.run(task)
            self.assertIsNotNone(result)
            self.assertEqual((result.task, result.attempt, result.submissions), (task, f"{task}-1", 1))
            self.assertRegex(result.revision, r"^[0-9a-f]{64}$")
            self.assertEqual(result.sample, f"import decimal  # fixture {task}")

    def test_bad_arguments_are_rejected_without_opening_a_window(self):
        for args in (("--run", "B"), ("--run", "../file"), ("--describe", "--run", "A"),
                     ("--codex-replay", "--describe")):
            with self.subTest(args=args):
                self.assertEqual(self.child(*args).returncode, 2)

    def test_fixed_transport_does_not_forward_secrets_or_arbitrary_arguments(self):
        transport = launcher.practice_launcher()
        with (patch.dict(launcher.os.environ, {
            "PYTHONPATH": "injected", "OPENAI_API_KEY": "secret", "CODEX_HOME": "secret",
            "GH_TOKEN": "secret", "PROJECT_CONTROLLER_GITHUB_CLIENT_ID": "secret",
        }), patch.object(launcher, "bounded_output", return_value=Mock(data=b"{}", exit_code=0)) as run):
            self.assertIsNone(transport.run("../file"))
            self.assertIsNone(transport.run("B"))
            run.assert_not_called()
            self.assertIsNone(transport.run("D"))
        argv = run.call_args.args[0]
        self.assertEqual(argv, [sys.executable, "-E", "-s", "-B", str(SCRIPT), "--run", "D"])
        self.assertEqual(run.call_args.kwargs["cwd"], ROOT)
        self.assertLessEqual(run.call_args.kwargs["limit"], 8192)
        for key in ("PYTHONPATH", "OPENAI_API_KEY", "CODEX_HOME", "GH_TOKEN", "PROJECT_CONTROLLER_GITHUB_CLIENT_ID"):
            self.assertNotIn(key, run.call_args.kwargs["env"])
        self.assertFalse(run.call_args.kwargs.get("merge_error", False))

    def test_invalid_or_unattributed_reply_is_not_a_result_even_with_exit_zero(self):
        base = {"schema_version": 1, "status": "result_received", "authorization": "not_evaluated",
                "task": "A", "attempt": "A-1", "submissions": 1, "revision": "a" * 64,
                "sample": "import decimal  # fixture A"}
        bad = [b"", b"not JSON", b"{}\n{}", b" " * 9000, b'{"status":1,"status":2}']
        for field, value in (("task", "D"), ("attempt", "old"), ("submissions", True),
                             ("submissions", 2), ("revision", "invalid"), ("sample", "PRIVATE"),
                             ("authorization", "evaluated"), ("status", "unknown"), ("schema_version", True)):
            bad.append(json.dumps({**base, field: value}).encode())
        transport = launcher.practice_launcher()
        for data in bad:
            with self.subTest(data=data[:100]), patch.object(
                    launcher, "bounded_output", return_value=Mock(data=data, exit_code=0)) as run:
                self.assertIsNone(transport.run("A"))
                run.assert_called_once()
        with patch.object(launcher, "bounded_output", return_value=Mock(
                data=json.dumps(base).encode(), exit_code=1)):
            self.assertIsNone(transport.run("A"))
        with patch.object(launcher, "bounded_output", side_effect=subprocess.TimeoutExpired("fixture", 1)) as run:
            self.assertIsNone(transport.run("A"))
            run.assert_called_once()

    def _run_oversized_trial(self):
        with probe_workspace() as directory:
            examples = directory / "examples"
            examples.mkdir()
            for filename in launcher._REQUIRED:
                (examples / filename).touch()
            (examples / launcher._ENTRY).write_text(
                "import sys; sys.stderr.write('PRIVATE'); sys.stdout.write('x' * 10000)", encoding="utf-8")
            transport = launcher._PracticeLauncher(examples, sys.executable)
            self.assertIsNone(transport.run("A"))

    def test_real_transport_discards_oversized_stdout_and_stderr(self):
        self._run_oversized_trial()

    def test_sharing_delay_after_reaped_trial_retries_cleanup_not_the_child(self):
        # Reproduce the Windows error at the disposal boundary on any host; do
        # not claim this identifies the process that held the directory in CI.
        children = []
        popen = subprocess.Popen
        real_cleanup = tempfile.TemporaryDirectory.cleanup
        attempts = 0

        def start(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child

        def delayed_cleanup(directory):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                self.assertEqual(len(children), 1)
                child = children.pop()
                self.assertIsNotNone(child.returncode, "child must be reaped before removing its working directory")
                self.assertTrue(child.stdout.closed)
                del child
                error = PermissionError("fixture: temporary sharing violation")
                error.winerror = 32
                raise error
            return real_cleanup(directory)

        with (patch.object(subprocess, "Popen", side_effect=start) as launched,
              patch.object(tempfile.TemporaryDirectory, "cleanup", delayed_cleanup)):
            self._run_oversized_trial()
        self.assertGreaterEqual(attempts, 2)
        launched.assert_called_once()

    def test_previews_must_be_complete_and_exact(self):
        transport = launcher.practice_launcher()
        for tasks in ([], [{"task": "A", "units": 45, "limit": 70}],
                      [{"task": "A", "units": True, "limit": 70}, {"task": "D", "units": 20, "limit": 70}],
                      [{"task": "A", "units": 45, "limit": 70}, {"task": "A", "units": 45, "limit": 70}]):
            with self.subTest(tasks=tasks), patch.object(launcher, "bounded_output", return_value=Mock(
                    data=json.dumps({"schema_version": 1, "tasks": tasks}).encode(), exit_code=0)):
                self.assertIsNone(transport.describe())


class WorkspaceSessionTests(unittest.TestCase):
    def session(self):
        from project_controller.workspace_screen import WorkspaceSession

        session = WorkspaceSession()
        session.set_previews((launcher.PracticePreview("A", 45, 70), launcher.PracticePreview("D", 20, 70)))
        return session

    def test_one_click_freezes_selection_and_produces_unreviewed_result(self):
        session = self.session()
        self.assertEqual(session.status, "Не запускалось")
        self.assertTrue(session.select("D"))
        self.assertEqual(session.start(), "D")
        self.assertEqual(session.status, "Выполняется локальная учебная проба")
        self.assertIsNone(session.start())
        result = launcher.PracticeResult("D", "D-1", 1, "a" * 64, "import decimal  # fixture D")
        session.finish(result)
        self.assertEqual(session.status, "Ответ получен, проверка не выполнена")
        self.assertEqual(session.result, result)
        self.assertIsNone(session.start())

    def test_late_answer_after_selection_change_or_close_is_unknown(self):
        for invalidate in (lambda s: s.select("D"), lambda s: s.invalidate()):
            session = self.session()
            self.assertEqual(session.start(), "A")
            invalidate(session)
            session.finish(launcher.PracticeResult("A", "A-1", 1, "a" * 64, "import decimal  # fixture A"))
            self.assertEqual(session.status, "Исход не подтверждён")
            self.assertIsNone(session.result)
            self.assertIsNone(session.start())

    def test_unavailable_preview_cannot_send_and_wrong_result_is_unknown(self):
        from project_controller.workspace_screen import WorkspaceSession

        session = WorkspaceSession()
        self.assertIsNone(session.start())
        session = self.session()
        self.assertFalse(session.select("B"))
        self.assertIsNone(session.start())
        self.assertTrue(session.select("A"))
        session.start()
        session.finish(launcher.PracticeResult("D", "D-1", 1, "a" * 64, "import decimal  # fixture D"))
        self.assertEqual(session.status, "Исход не подтверждён")
        self.assertIsNone(session.start())
