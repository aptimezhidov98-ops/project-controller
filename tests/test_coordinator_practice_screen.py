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

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
sys.path.insert(0, str(EXAMPLES))
try:
    from rehearse_coordinator_screen import (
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


# Run the real fixed fixture operation, then damage only its returned bytes.
# This works against either subprocess.run or the bounded Popen transport.
_DAMAGE_RECEIPT = """import json, subprocess, sys
mode, *argv = sys.argv[1:]
reply = subprocess.run(argv, capture_output=True, check=False, timeout=25)
data = reply.stdout
if reply.returncode == 0:
    if mode == 'duplicate':
        data = b'{"status":"unknown",' + data.lstrip()[1:]
    elif mode == 'oversized':
        data += b' ' * 100000
    elif mode == 'nan':
        data = b'{"untrusted":NaN,' + data.lstrip()[1:]
    elif mode == 'depth':
        data = b'{"untrusted":' + b'[' * 32 + b'0' + b']' * 32 + b',' + data.lstrip()[1:]
    elif mode == 'array':
        data = b'[' + data.strip() + b']'
    elif mode == 'wrong_task':
        report = json.loads(data)
        report['task'] = 'D'
        data = json.dumps(report).encode()
    elif mode == 'wrong_revision':
        report = json.loads(data)
        report['revision'] = '0' * 64
        data = json.dumps(report).encode()
sys.stdout.buffer.write(data)
raise SystemExit(4 if mode == "nonzero" else reply.returncode)
"""


class NestedReceiptTests(unittest.TestCase):
    def damage(self, phase, mode):
        original = subprocess.Popen
        operations = []
        directories = []

        def intercept(argv, *args, **kwargs):
            pos = argv.index("--directory")
            operation = argv[pos + 2]
            operations.append(operation)
            directories.append(Path(argv[pos + 1]))
            if operation == phase:
                argv = [sys.executable, "-E", "-s", "-B", "-c", _DAMAGE_RECEIPT, mode, *argv]
            return original(argv, *args, **kwargs)

        return patch("rehearse_coordinator_screen.subprocess.Popen", side_effect=intercept), operations, directories

    def test_headless_run_does_not_republish_contradictory_or_unbounded_evidence(self):
        for phase, mode in (("submit", "duplicate"), ("complete", "duplicate"),
                            ("complete", "oversized"), ("complete", "nan"),
                            ("complete", "depth"), ("complete", "array"),
                            ("complete", "wrong_task"), ("complete", "wrong_revision"),
                            ("complete", "nonzero")):
            with self.subTest(phase=phase, mode=mode):
                damaged, operations, directories = self.damage(phase, mode)
                with damaged, patch("sys.stdout", new_callable=io.StringIO) as stdout:
                    main(["--run", "A"])
                report = json.loads(stdout.getvalue())
                self.assertEqual(report["status"], "unknown")
                self.assertEqual(report["sample"], "")
                self.assertIsNone(report["revision"])
                self.assertEqual(operations, ["init", "submit"] if phase == "submit" else
                                 ["init", "submit", "complete"])
                self.assertTrue(all(not directory.parent.exists() for directory in directories))

    def test_standalone_runner_shares_the_strict_nested_boundary(self):
        for mode in ("duplicate", "oversized", "nan"):
            with self.subTest(mode=mode):
                damaged, operations, directories = self.damage("complete", mode)
                with damaged:
                    result = run_practice("A")
                self.assertEqual(result.status, "unknown")
                self.assertEqual(result.sample, "")
                self.assertEqual(operations, ["init", "submit", "complete"])
                self.assertTrue(all(not directory.parent.exists() for directory in directories))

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
