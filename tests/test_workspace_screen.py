"""Drive the actual workspace widget commands without requiring a display."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from project_controller.practice_launcher import PracticePreview, PracticeResult
from project_controller.workspace_screen import WorkspaceScreen


class Variable:
    def __init__(self, value=""):
        self.value = value
        self.trace = None

    def set(self, value):
        self.value = value
        if self.trace is not None:
            self.trace()

    def get(self):
        return self.value

    def trace_add(self, _mode, callback):
        self.trace = callback


class WorkspaceScreenTests(unittest.TestCase):
    def make_workspace(self, transport):
        parent = Mock()
        callbacks = []
        parent.after.side_effect = lambda _, callback: callbacks.append(callback)
        tk = SimpleNamespace(StringVar=Variable, Text=Mock(side_effect=lambda *a, **k: Mock()))
        ttk = SimpleNamespace(**{name: Mock(side_effect=lambda *a, **k: Mock()) for name in
                                 ("Button", "Frame", "Label", "Radiobutton", "Scrollbar", "Style")})

        def defer_thread(*, target, args=(), daemon):
            return SimpleNamespace(start=lambda: target(*args))

        thread = patch("project_controller.workspace_screen.Thread", side_effect=defer_thread)
        thread.start()
        self.addCleanup(thread.stop)
        screen = WorkspaceScreen(tk, ttk, parent, transport)
        return screen, callbacks, ttk

    def transport(self):
        return Mock(
            describe=Mock(return_value=(PracticePreview("A", 45, 70), PracticePreview("D", 20, 70))),
            run=Mock(return_value=PracticeResult("D", "D-1", 1, "a" * 64, "import decimal  # fixture D")),
        )

    def test_visible_preview_send_status_and_response_from_the_fixed_task(self):
        transport = self.transport()
        screen, callbacks, ttk = self.make_workspace(transport)
        transport.run.assert_not_called()
        self.assertIsNone(screen.session.start())  # no dispatch before async description
        callbacks.pop()()
        screen.selection.set("D")
        preview = screen.transcript.insert.call_args.args[1]
        for marker in ("D-1", "20 из 70", "Черновик, не отправлено", "Личные файлы, ссылки и токены"):
            self.assertIn(marker, preview)
        self.assertEqual(screen.status.get(), "Не запускалось")
        self.assertIn("Реальных списаний: 0", screen.inspector.insert.call_args.args[1])
        click = next(call.kwargs["command"] for call in ttk.Button.call_args_list
                     if call.kwargs.get("text") == "Отправить учебному помощнику")
        screen.send.focus_get.return_value = object()
        screen._enter_send(None)
        transport.run.assert_not_called()
        click()
        self.assertEqual(screen.status.get(), "Выполняется локальная учебная проба")
        click()
        transport.run.assert_called_once_with("D")
        callbacks.pop()()
        self.assertEqual(screen.status.get(), "Ответ получен, проверка не выполнена")
        transcript = screen.transcript.insert.call_args.args[1]
        self.assertIn("import decimal  # fixture D", transcript)
        self.assertIn("Следующий шаг: независимая проверка", transcript)
        self.assertIn("Отправок: 1", screen.inspector.insert.call_args.args[1])
        click()
        transport.run.assert_called_once_with("D")

    def test_close_while_running_discards_response_and_waits_for_worker_receipt(self):
        transport = self.transport()
        screen, callbacks, _ = self.make_workspace(transport)
        callbacks.pop()()
        screen.selection.set("D")
        screen.start()
        closed = Mock()
        self.assertTrue(screen.defer_close(closed))
        closed.assert_not_called()
        self.assertEqual(screen.status.get(), "Исход не подтверждён")
        callbacks.pop()()
        closed.assert_called_once()
        self.assertNotIn("import decimal", screen.transcript.insert.call_args.args[1])
        self.assertFalse(screen.session.pending)
        self.assertFalse(screen.defer_close(closed))

    def test_unknown_or_stale_reply_never_enables_a_second_send(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                transport = self.transport()
                if not stale:
                    transport.run.side_effect = RuntimeError("PRIVATE_DIAGNOSTIC")
                screen, callbacks, _ = self.make_workspace(transport)
                callbacks.pop()()
                screen.selection.set("D")
                screen.start()
                if stale:
                    screen.selection.set("A")
                    screen.selection.set("D")
                callbacks.pop()()
                self.assertEqual(screen.status.get(), "Исход не подтверждён")
                text = screen.transcript.insert.call_args.args[1]
                self.assertNotIn("PRIVATE_DIAGNOSTIC", text)
                self.assertNotIn("import decimal", text)
                self.assertIn("Автоматического повтора нет", text)
                screen.start()
                transport.run.assert_called_once_with("D")

    def test_incomplete_source_keeps_github_available_but_never_enables_send(self):
        screen, callbacks, _ = self.make_workspace(None)
        self.assertEqual(callbacks, [])
        self.assertIn("Описание недоступно", screen.transcript.insert.call_args.args[1])
        screen.start()
        self.assertEqual(screen.status.get(), "Не запускалось")
        screen.send.configure.assert_called_with(state="disabled")

    def test_narrow_layout_collapses_inspector_and_can_return_to_conversation(self):
        screen, _, _ = self.make_workspace(None)
        for widget, width in ((screen.sidebar, 200), (screen.details, 280), (screen.send, 250)):
            widget.winfo_reqwidth.return_value = width
        screen._resize(SimpleNamespace(width=600))
        screen.details.grid_remove.assert_called_once()
        screen.toggle_details()
        screen.center.grid_remove.assert_called_once()
        screen.details.grid.assert_called_with(column=1)
        screen.toggle_details()
        screen.center.grid.assert_called_with()
        screen._resize(SimpleNamespace(width=1100))
        screen.details.grid.assert_called_with(column=2)
