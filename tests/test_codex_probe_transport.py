"""No test starts Codex; only fixed subprocess arguments and a tiny Python child."""

import os
import subprocess
import sys
import unittest
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from queue import Queue
from threading import Event
from unittest.mock import Mock, patch

from project_controller.codex_connection_probe import PROBE_REQUEST, ProbeOutput
from project_controller.codex_probe_transport import (
    WindowsProbeTransport,
    _read_pipe,
    bounded_output,
    probe_workspace,
    subscription_environment,
)


class ProbeTransportTests(unittest.TestCase):
    def setUp(self):
        workspace = probe_workspace()
        self.root = workspace.__enter__()
        self.addCleanup(workspace.__exit__, None, None, None)
        self.binary = self.root / "codex.exe"
        self.launch = Mock(return_value=ProbeOutput(b"Logged in using ChatGPT\r\n", 0))
        self.transport = WindowsProbeTransport(self.binary, self.root, self.root, runner=self.launch)

    def test_environment_clears_provider_and_key_overrides(self):
        env = subscription_environment(self.root, {
            "Path": "test", "oPeNaI_ApI_kEy": "no", "CODEX_HOME": "no",
            "AZURE_OPENAI_API_KEY": "no", "OPENAI_BASE_URL": "no",
        })
        self.assertEqual(env, {"Path": "test", "CODEX_HOME": str(self.root)})

    def test_only_exact_chatgpt_auth_is_accepted(self):
        self.assertTrue(self.transport.uses_subscription())
        args = self.launch.call_args.args[0]
        self.assertEqual(args[0], str(self.binary))
        self.assertEqual(args[-2:], ["login", "status"])
        for data, code in ((b"API key configured", 0), (b"Logged in using ChatGPT", 1),
                           (b"Not Logged in using ChatGPT", 0)):
            self.launch.return_value = ProbeOutput(data, code)
            self.assertFalse(self.transport.uses_subscription())

    def test_subscription_policy_and_store_are_fixed_for_both_invocations(self):
        self.transport.uses_subscription()
        self.transport.submit(PROBE_REQUEST)
        login, execute = self.launch.call_args_list
        for invocation in (login, execute):
            self.assertIn('forced_login_method="chatgpt"', invocation.args[0])
            self.assertIn('cli_auth_credentials_store="file"', invocation.args[0])
            self.assertEqual(invocation.kwargs["env"]["CODEX_HOME"], str(self.root))

    def test_digest_and_uses_are_inside_same_executable_lock(self):
        phases = []

        @contextmanager
        def lock(_path):
            phases.append("acquired")
            yield
            phases.append("released")

        def validation(path):
            self.assertEqual(path, self.binary)
            phases.append("validated")
            return True

        with (
            patch("project_controller.codex_probe_transport.lock_executable_path", lock),
            patch("project_controller.codex_probe_transport._known_binary", validation),
            self.transport.verified() as verified,
        ):
            self.assertTrue(verified)
            self.transport.uses_subscription()
            self.transport.submit(PROBE_REQUEST)
            phases.append("used")
        self.assertEqual(phases, ["acquired", "validated", "used", "released"])

    def test_login_starts_authentication_without_dispatch_or_credential_parameters(self):
        self.launch.side_effect = [ProbeOutput(b"", 0), ProbeOutput(b"Logged in using ChatGPT\n", 0)]
        self.assertTrue(self.transport.sign_in())
        login, status = self.launch.call_args_list
        self.assertEqual(login.args[0][-1:], ["login"])
        self.assertEqual(status.args[0][-2:], ["login", "status"])
        for invocation in (login, status):
            self.assertIn('forced_login_method="chatgpt"', invocation.args[0])
            self.assertNotIn("exec", invocation.args[0])
            self.assertEqual(invocation.kwargs["env"]["CODEX_HOME"], str(self.root))
        self.assertEqual(self.launch.call_count, 2)

    def test_submit_fixes_sandbox_prompt_and_stream_format(self):
        self.transport.submit(PROBE_REQUEST)
        args = self.launch.call_args.args[0]
        self.assertEqual(args[0], str(self.binary))
        self.assertEqual(args[-1], PROBE_REQUEST)
        self.assertIn("--json", args)
        self.assertIn("--ephemeral", args)
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)
        self.assertFalse(self.launch.call_args.kwargs["merge_error"])
        self.assertEqual(self.launch.call_count, 1)

    def test_never_passes_arbitrary_prompt_to_process(self):
        with self.assertRaises(ValueError):
            self.transport.submit("read a local file")
        self.launch.assert_not_called()

    def test_parent_is_not_notified_until_reader_closes_pipe(self):
        pipe = BytesIO(b"12345")
        class ClosureCheck(Queue):
            def put(self, value, *args, **kwargs):
                if not pipe.closed:
                    raise AssertionError("Reader published bytes while the pipe was still open.")
                return super().put(value, *args, **kwargs)

        replies = ClosureCheck()
        _read_pipe(Mock(stdout=pipe), 5, replies)
        self.assertEqual(replies.get_nowait(), b"12345")

    def test_workspace_retries_only_temporary_sharing_violation(self):
        locked = PermissionError("test sharing violation")
        locked.winerror = 32
        denied = PermissionError("test access denied")
        denied.winerror = 5
        with patch("project_controller.codex_probe_transport.TemporaryDirectory") as factory:
            cleanup = factory.return_value.cleanup
            cleanup.side_effect = [locked, None]
            with probe_workspace(self.root):
                pass
            self.assertEqual(cleanup.call_count, 2)
            cleanup.reset_mock()
            cleanup.side_effect = denied
            with self.assertRaises(PermissionError), probe_workspace(self.root):
                pass
            cleanup.assert_called_once_with()

    def test_persistent_workspace_sharing_violation_surfaces_at_deadline(self):
        locked = PermissionError("fixture: persistent sharing violation")
        locked.winerror = 32
        with (patch("project_controller.codex_probe_transport.TemporaryDirectory") as factory,
              patch("project_controller.codex_probe_transport.monotonic", side_effect=[10, 10.5, 11]),
              patch("project_controller.codex_probe_transport.sleep") as delay):
            cleanup = factory.return_value.cleanup
            cleanup.side_effect = locked
            with self.assertRaises(PermissionError) as failure, probe_workspace(self.root):
                pass
            self.assertIs(failure.exception, locked)
            self.assertEqual(cleanup.call_count, 2)
            delay.assert_called_once_with(0.05)

    def test_bounded_process_captures_success_and_refuses_overflow(self):
        with patch.dict(os.environ, {}, clear=False):
            env = dict(os.environ)
        command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'12345')"]
        self.assertEqual(bounded_output(command, cwd=self.root, env=env, limit=5, timeout=5),
                         ProbeOutput(b"12345", 0))
        with self.assertRaises(OSError):
            bounded_output(command, cwd=self.root, env=env, limit=4, timeout=5)

    def test_cancelled_check_does_not_start_a_subprocess(self):
        stop = Event()
        stop.set()
        with (patch("project_controller.codex_probe_transport.subprocess.Popen") as popen,
              self.assertRaises(OSError)):
            bounded_output([sys.executable], cwd=self.root, env=dict(os.environ),
                           limit=32, timeout=1, cancel=stop)
        popen.assert_not_called()

    def test_closed_stdout_does_not_allow_wait_to_swallow_deadline(self):
        expired = subprocess.TimeoutExpired("fixture", 1)
        child = Mock(stdout=BytesIO(b"ok"))
        child.poll.return_value = None
        child.wait.side_effect = [expired, 0]
        with (patch("project_controller.codex_probe_transport.subprocess.Popen", return_value=child),
              patch("project_controller.codex_probe_transport._wait_slice",
                    side_effect=[1, 1, expired, AssertionError("deadline was swallowed")]),
              self.assertRaises(subprocess.TimeoutExpired)):
            bounded_output([sys.executable], cwd=self.root, env={}, limit=32, timeout=1)
        child.kill.assert_called_once()
        self.assertEqual(child.wait.call_count, 2)

    def test_real_child_closing_its_stdout_is_still_killed_and_reaped(self):
        # The outside timeout keeps this regression finite even if the inner
        # deadline is accidentally swallowed again. No Codex or network.
        script = """import os, subprocess, sys
from pathlib import Path
from unittest.mock import patch
from project_controller.codex_probe_transport import bounded_output
children = []
popen = subprocess.Popen
def capture(*args, **kwargs):
    child = popen(*args, **kwargs)
    children.append(child)
    return child
with patch('project_controller.codex_probe_transport.subprocess.Popen', side_effect=capture):
    try:
        bounded_output([sys.executable, '-c', 'import os,time; os.close(1); time.sleep(3)'],
                       cwd=Path(sys.argv[1]), env=dict(os.environ), limit=32, timeout=0.5)
    except subprocess.TimeoutExpired:
        assert len(children) == 1 and children[0].poll() is not None
    else:
        raise AssertionError('missing deadline')
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.root)],
                                cwd=Path(__file__).resolve().parents[1], capture_output=True,
                                timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bounded_process_stops_on_timeout(self):
        command = [sys.executable, "-c", "import time; time.sleep(20)"]
        with self.assertRaises(subprocess.TimeoutExpired):
            bounded_output(command, cwd=self.root, env=dict(os.environ), limit=32, timeout=0.1)
