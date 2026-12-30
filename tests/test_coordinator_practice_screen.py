"""Acceptance checks for the standalone, offline beginner rehearsal."""

import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from project_controller.codex_probe_transport import ProbeOutput, bounded_output
from project_controller.json_input import decode_local_json

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
sys.path.insert(0, str(EXAMPLES))
try:
    from rehearse_coordinator_screen import (
        Fixture,
        Outcome,
        PracticeSession,
        _show_window,
        codex_preview,
        main,
        preview_task,
        run_codex_practice,
        run_practice,
    )
finally:
    sys.path.remove(str(EXAMPLES))


class PracticeScreenTests(unittest.TestCase):
    def test_preview_is_local_and_explains_the_recipient_data_and_limits(self):
        with patch("rehearse_coordinator_screen._command", side_effect=AssertionError("preview started work")):
            first = preview_task("A")
            second = preview_task("D")
        self.assertNotEqual(first.title, second.title)
        self.assertIn("Подставной", first.recipient)
        self.assertIn("номер попытки", first.data)
        self.assertIn("45 из 70", first.budget)
        self.assertIn("20 из 70", second.budget)
        self.assertIn("Реальная оплата: 0", first.budget)

    def test_headless_description_does_not_create_a_project_or_launch_a_process(self):
        with (patch("rehearse_coordinator_screen.tempfile.TemporaryDirectory",
                    side_effect=AssertionError("created project")),
              patch("rehearse_coordinator_screen._command", side_effect=AssertionError("launched process")),
              patch("sys.stdout", new_callable=io.StringIO) as stdout):
            main(["--describe"])
        self.assertEqual(json.loads(stdout.getvalue())["tasks"], [
            {"task": "A", "units": 45, "limit": 70}, {"task": "D", "units": 20, "limit": 70},
        ])

    def test_exact_offline_coordinator_produces_a_result_but_does_not_review(self):
        for task in ("A", "D"):
            with self.subTest(task=task):
                result = run_practice(task)
                self.assertEqual((result.task, result.attempt, result.submissions), (task, f"{task}-1", 1))
                self.assertEqual(result.status, "result_received")
                self.assertIn("не проверен", result.message)
                self.assertIn(f"import decimal  # fixture {task}", result.sample)
                self.assertIn("в этой пробе ревью не выполняется", result.next_step.lower())

    def test_only_one_click_claims_the_session_and_freezes_the_task(self):
        session = PracticeSession()
        self.assertEqual(session.start("D"), "D")
        self.assertIsNone(session.start("D"))
        self.assertIsNone(session.start("A"))
        self.assertEqual(session.task, "D")

    def test_codex_replay_is_opt_in_and_displays_only_a_synthetic_result(self):
        with patch("rehearse_coordinator_screen._show_window") as window:
            main([])
            main(["--codex-replay"])
        self.assertEqual([call.kwargs for call in window.call_args_list],
                         [{"codex_replay": False}, {"codex_replay": True}])
        before = codex_preview()
        self.assertIn("не подключён", before.recipient)
        self.assertIn("120 × 3", before.data)
        after = run_codex_practice("A")
        self.assertEqual((after.status, after.sample), ("result_received", "Результат: 360."))
        self.assertIn("не проверен", after.message)
        self.assertIn("не запускался", after.next_step)

    def test_window_preview_and_second_click_do_not_start_extra_runs(self):
        for status, expected in (("result_received", "Проба завершена"), ("unknown", "Результат не подтверждён")):
            for codex_replay in (False, True):
                with self.subTest(status=status, codex_replay=codex_replay):
                    self._assert_window(status, expected, codex_replay)

    def _assert_window(self, status, expected, codex_replay):
        class Variable:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        root = Mock()
        callbacks = []
        root.after.side_effect = lambda _, callback: callbacks.append(callback)
        widgets = SimpleNamespace(
            Button=Mock(return_value=Mock()), Frame=Mock(side_effect=lambda *a, **k: Mock()),
            Label=Mock(return_value=Mock()),
            Radiobutton=Mock(side_effect=lambda *a, **k: Mock()), Separator=Mock(return_value=Mock()),
        )
        fake_tk = SimpleNamespace(Tk=Mock(return_value=root), StringVar=Variable, ttk=widgets)

        def inline_thread(*, target, args, daemon):
            return SimpleNamespace(start=lambda: target(*args))

        task = "A" if codex_replay else "D"
        sample = Outcome(status, "Учебный результат", "Дальше: проверить", task, f"{task}-1", 1)
        with (patch.dict(sys.modules, {"tkinter": fake_tk}),
              patch("rehearse_coordinator_screen.Thread", side_effect=inline_thread),
              patch("rehearse_coordinator_screen.run_practice", return_value=sample) as local_runner,
              patch("rehearse_coordinator_screen.run_codex_practice", return_value=sample) as codex_runner):
            run, unused = (codex_runner, local_runner) if codex_replay else (local_runner, codex_runner)
            _show_window(codex_replay=codex_replay)
            root.mainloop.assert_called_once()
            run.assert_not_called()
            self.assertEqual(widgets.Radiobutton.call_count, 1 if codex_replay else 2)
            choice = widgets.Radiobutton.call_args_list[-1].kwargs
            choice["variable"].set(choice["value"])
            choice["command"]()
            run.assert_not_called()
            click = widgets.Button.call_args.kwargs["command"]
            status_labels = [call.kwargs["textvariable"] for call in widgets.Label.call_args_list
                             if call.args[0] is widgets.Button.call_args.args[0] and "textvariable" in call.kwargs]
            self.assertEqual(len(status_labels), 1, "The button needs a visible adjacent status")
            indicator = status_labels[0]
            self.assertEqual(indicator.get(), "Готово к запуску")
            click()
            self.assertEqual(indicator.get(), "Проба идёт…")
            click()
            run.assert_called_once_with(task)
            unused.assert_not_called()
            widgets.Button.return_value.state.assert_called_once_with(["disabled"])
            close = root.protocol.call_args.args[1]
            close()
            root.destroy.assert_not_called()
            self.assertEqual(len(callbacks), 1)
            callbacks.pop()()
            self.assertEqual(indicator.get(), expected)
            close()
            root.destroy.assert_called_once()
        visible = [call.kwargs["textvariable"].get() for call in widgets.Label.call_args_list
                   if "textvariable" in call.kwargs]
        self.assertIn("Учебный результат", visible)
        self.assertIn("Дальше: проверить", visible)
        markers = ("не подключён", "120 × 3") if codex_replay else ("D-1", "20 из 70")
        self.assertTrue(any(all(marker in value for marker in markers) for value in visible))

    def test_bad_selection_never_starts_subprocess_or_consumes_the_session(self):
        session = PracticeSession()
        with patch("rehearse_coordinator_screen._command", side_effect=AssertionError("bad task ran")):
            with self.assertRaises(ValueError):
                run_practice("../other-project")
            with self.assertRaises(ValueError):
                session.start("B")
        self.assertEqual(session.start("A"), "A")

    def test_missing_revision_is_not_evidence_of_a_completed_attempt(self):
        def report(status):
            return {"status": status, "authorization": "not_evaluated", "task": "A",
                    "attempt": "A-1", "submissions": 1}

        with patch("rehearse_coordinator_screen._command", side_effect=[
            report("initialized"), report("accepted"), report("result_received"),
        ]):
            self.assertEqual(run_practice("A").status, "unknown")

    def test_unconfirmed_receipt_is_not_rendered_as_a_success_or_retried(self):
        with patch("rehearse_coordinator_screen._command", side_effect=[
            {"status": "initialized", "authorization": "not_evaluated"},
            {"status": "unknown", "task": "A", "attempt": "A-1", "submissions": 0,
             "authorization": "not_evaluated"},
        ]) as commands:
            result = run_practice("A")
        self.assertEqual(result.status, "unknown")
        self.assertIn("не подтверждён", result.message)
        self.assertEqual(commands.call_count, 2)


# Capture a successful real local run before testing damaged receipts. A child
# failure must never count as evidence that a specific malformed reply was rejected.
_PHASES = ("init", "submit", "complete")
_REPLAY = """import sys
payload = bytes.fromhex(sys.argv[1]) + b' ' * int(sys.argv[2])
sys.stdout.buffer.write(payload)
raise SystemExit(int(sys.argv[3]))
"""


def _damaged(data, mode):
    if mode == "duplicate":
        return b'{"status":"unknown",' + data.lstrip()[1:]
    if mode == "nan":
        return b'{"untrusted":NaN,' + data.lstrip()[1:]
    if mode == "depth":
        return b'{"untrusted":' + b'[' * 32 + b'0' + b']' * 32 + b',' + data.lstrip()[1:]
    if mode == "array":
        return b'[' + data.strip() + b']'
    if mode in ("wrong_task", "wrong_revision"):
        report = json.loads(data)
        if mode == "wrong_task":
            report["task"] = "D"
        else:
            report["revision"] = "0" * 64
        return json.dumps(report).encode()
    if mode in ("clean", "nonzero", "oversized"):
        return data
    raise AssertionError("Unknown receipt test case")


def _checked_output(phase, argv, options, *, exit_code=0, oversized=False):
    """Report only the phase and failure category, never arguments or reply contents."""
    try:
        reply = bounded_output(argv, **options)
    except subprocess.TimeoutExpired:
        raise AssertionError(f"{phase}: child timed out") from None
    except OSError as error:
        if oversized and str(error) == "Response exceeded the local limit.":
            raise
        raise AssertionError(f"{phase}: transport failure, errno={error.errno}, "
                             f"winerror={getattr(error, 'winerror', None)}") from None
    except (RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise AssertionError(f"{phase}: transport failure, {type(error).__name__}") from None
    if oversized:
        raise AssertionError(f"{phase}: oversized output did not trigger the transport limit")
    if reply.exit_code != exit_code:
        raise AssertionError(f"{phase}: expected exit {exit_code}, got {reply.exit_code}")
    return reply


class NestedReceiptTests(unittest.TestCase):
    def capture(self):
        replies = {}
        expected = dict(zip(_PHASES, ("initialized", "accepted", "result_received")))

        def record(argv, **options):
            phase = argv[argv.index("--directory") + 2]
            self.assertNotIn(phase, replies)
            reply = _checked_output(phase, argv, options)
            try:
                payload = decode_local_json(reply.data, max_depth=2)
            except ValueError:
                self.fail(f"{phase}: invalid setup JSON")
            if not isinstance(payload, dict) or payload.get("status") != expected[phase]:
                self.fail(f"{phase}: unexpected setup report")
            replies[phase] = reply
            return reply

        with patch("rehearse_coordinator_screen.bounded_output", side_effect=record):
            result = run_practice("A")
        self.assertEqual(tuple(replies), _PHASES)
        self.assertEqual(result.status, "result_received", "Real practice setup did not complete")
        return replies, result.sample

    def replay(self, captured, phase, mode, *, headless):
        replies, sample = captured
        operations = []
        directories = []
        delivered = False

        def intercept(argv, **options):
            nonlocal delivered
            pos = argv.index("--directory")
            operation = argv[pos + 2]
            directory = Path(argv[pos + 1])
            operations.append(operation)
            directories.append(directory)
            if operation == "init":
                # Keep the final file check live so a missing sample cannot mask acceptance.
                Fixture(directory).candidate("A").write_bytes(sample.encode("utf-8"))
            if operation != phase:
                return replies[operation]
            data = _damaged(replies[operation].data, mode)
            code = 4 if mode == "nonzero" else 0
            padding = 100000 if mode == "oversized" else 0
            command = [sys.executable, "-E", "-s", "-B", "-c", _REPLAY, data.hex(), str(padding), str(code)]
            try:
                reply = _checked_output(operation, command, options, exit_code=code, oversized=bool(padding))
            except OSError:
                # Only the verified size violation escapes _checked_output.
                delivered = True
                raise
            self.assertTrue(reply.data == data, "Unexpected bytes at the decoder boundary")
            delivered = True
            return reply

        with patch("rehearse_coordinator_screen.bounded_output", side_effect=intercept):
            if headless:
                with patch("sys.stdout", new_callable=io.StringIO) as stdout:
                    main(["--run", "A"])
                report = json.loads(stdout.getvalue())
                status, received = report["status"], report["sample"]
                if mode != "clean":
                    self.assertIsNone(report["revision"])
            else:
                result = run_practice("A")
                status, received = result.status, result.sample
        self.assertTrue(delivered, f"{phase}: intended receipt condition was not exercised")
        self.assertEqual(tuple(operations), _PHASES[:2] if phase == "submit" else _PHASES)
        self.assertTrue(all(not directory.parent.exists() for directory in directories))
        self.assertEqual((status, received), ("result_received", sample) if mode == "clean" else ("unknown", ""))

    def test_headless_run_does_not_republish_contradictory_or_unbounded_evidence(self):
        captured = self.capture()
        self.replay(captured, "complete", "clean", headless=True)
        for phase, mode in (("submit", "duplicate"), ("complete", "duplicate"),
                            ("complete", "oversized"), ("complete", "nan"),
                            ("complete", "depth"), ("complete", "array"),
                            ("complete", "wrong_task"), ("complete", "wrong_revision"),
                            ("complete", "nonzero")):
            with self.subTest(phase=phase, mode=mode):
                self.replay(captured, phase, mode, headless=True)

    def test_standalone_runner_shares_the_strict_nested_boundary(self):
        captured = self.capture()
        self.replay(captured, "complete", "clean", headless=False)
        for mode in ("duplicate", "oversized", "nan"):
            with self.subTest(mode=mode):
                self.replay(captured, "complete", mode, headless=False)

    def test_setup_failure_is_attributed_before_any_damage(self):
        for fault, reason in ((ProbeOutput(b"private", 7), "expected exit 0, got 7"),
                              (ProbeOutput(b"{}", 0), "unexpected setup report"),
                              (ProbeOutput(b"private", 0), "invalid setup JSON"),
                              (subprocess.TimeoutExpired("private", 30), "child timed out"),
                              (PermissionError(13, "private"), "transport failure")):
            with self.subTest(reason=reason), patch.object(sys.modules[__name__], "bounded_output",
                    side_effect=[fault]) as call, self.assertRaisesRegex(AssertionError, "^init: " + reason) as caught:
                self.capture()
            call.assert_called_once()
            self.assertNotIn("private", str(caught.exception))

    def test_failed_damage_process_cannot_pass_as_a_rejected_receipt(self):
        with (patch.object(sys.modules[__name__], "bounded_output", return_value=ProbeOutput(b"", 7)),
              self.assertRaisesRegex(AssertionError, "^complete: expected exit 0, got 7")):
            _checked_output("complete", [], {})

    def test_standalone_nested_process_uses_only_offline_environment(self):
        original = subprocess.Popen
        calls = []

        def observe(argv, *args, **kwargs):
            calls.append((argv, kwargs))
            return original(argv, *args, **kwargs)

        secrets = {"OPENAI_API_KEY": "fixture-secret", "GH_TOKEN": "fixture-secret",
                   "PYTHONPATH": "fixture-path", "CODEX_HOME": "fixture-profile",
                   "PROJECT_CONTROLLER_GITHUB_CLIENT_ID": "fixture-client"}
        with (patch.dict(os.environ, secrets),
              patch("rehearse_coordinator_screen.subprocess.Popen", side_effect=observe)):
            result = run_practice("A")
        self.assertEqual(result.status, "result_received")
        self.assertEqual(len(calls), 3)
        for argv, kwargs in calls:
            self.assertEqual(argv[1:4], ["-E", "-s", "-B"])
            self.assertEqual(kwargs["cwd"], EXAMPLES.parent)
            self.assertIn("env", kwargs)
            self.assertTrue(set(secrets).isdisjoint(kwargs["env"]))
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
