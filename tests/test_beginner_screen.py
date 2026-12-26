"""Screen request handling without a display or the network."""

import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from project_controller.beginner_check import CheckView
from project_controller.beginner_screen import (
    ScreenRequest,
    _about_text,
    _build_window,
    _PracticeNavigation,
    _ScreenController,
    _show_window,
    bind_paste,
    link_from_clipboard,
)
from project_controller.workspace_presentation import hint_button


def _ttk():
    widgets = Mock()
    widgets.Style.return_value.theme_names.return_value = ("clam",)
    widgets.Style.return_value.element_names.return_value = ()
    return widgets


class BeginnerScreenTests(unittest.TestCase):
    def test_windows_paste_uses_virtual_key_not_layout_and_does_not_consume_other_keys(self):
        handlers = {}
        calls = []

        def paste(event):
            calls.append(event)
            return "break"

        bind_paste(SimpleNamespace(bind=handlers.__setitem__), paste, windows=True)
        handler = handlers["<Control-KeyPress>"]
        for symbol in ("v", "Cyrillic_em", "??"):
            event = SimpleNamespace(keycode=0x56, state=0x04, keysym=symbol)
            self.assertEqual(handler(event), "break")
        for keycode, state in ((0x41, 0x04), (0x56, 0), (0x56, 0x05), (0x56, 0x20004)):
            self.assertIsNone(handler(SimpleNamespace(keycode=keycode, state=state)))
        self.assertEqual(len(calls), 3)
        self.assertIs(handlers["<<Paste>>"], paste)

    def test_paste_reads_only_once_and_only_returns_supported_links(self):
        calls = []

        def clipboard():
            calls.append("read")
            return " https://github.com/owner/repo/pull/42\r\n"

        self.assertEqual(link_from_clipboard(clipboard), "https://github.com/owner/repo/pull/42")
        self.assertEqual(calls, ["read"])

    def test_empty_or_other_clipboard_text_does_not_replace_link(self):
        for value in ("", "private text", "https://github.com/owner/repo?secret=value",
                      "https://github.com.example/owner/repo", "https://github.com/owner/..",
                      "https://github.com/a/b\nhttps://github.com/c/d"):
            with self.subTest(value=value):
                self.assertIsNone(link_from_clipboard(lambda value=value: value))

    def test_windows_launcher_imports_without_writing_to_the_project(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "Folder with spaces"
            shutil.copytree(project / "project_controller", copy / "project_controller",
                            ignore=shutil.ignore_patterns("__pycache__"))
            launcher = copy / "Project Controller.pyw"
            shutil.copyfile(project / launcher.name, launcher)
            result = subprocess.run(
                [sys.executable, "-c",
                 ("import runpy, sys; sys.dont_write_bytecode = False; "
                  "runpy.run_path(sys.argv[1], run_name='launch_contract')"), str(launcher)],
                cwd=copy, capture_output=True, check=False, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(copy.rglob("*.pyc")), [])

    def test_request_runs_off_main_thread_and_rejects_duplicate_click(self):
        release = threading.Event()
        began = threading.Event()
        completed = threading.Event()
        self.addCleanup(release.set)
        main = threading.get_ident()
        calls = []
        expected = CheckView("Проверки прошли", "Подробности ниже.", "fixture")

        def checker(link):
            calls.append((link, threading.get_ident()))
            began.set()
            release.wait(5)
            return expected

        request = ScreenRequest(checker, finished=completed.set)
        self.assertTrue(request.start("https://github.com/owner/repo"))
        self.assertTrue(began.wait(5))
        self.assertIsNone(request.result())
        self.assertFalse(request.start("https://github.com/owner/other"))
        release.set()
        self.assertTrue(completed.wait(5))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "https://github.com/owner/repo")
        self.assertNotEqual(calls[0][1], main)
        self.assertEqual(request.result(), expected)
        self.assertIsNone(request.result())

    def test_unexpected_error_is_not_shown_or_mislabeled_as_passed(self):
        completed = threading.Event()

        def checker(_link):
            raise RuntimeError("PRIVATE_DIAGNOSTIC")

        request = ScreenRequest(checker, finished=completed.set)
        self.assertTrue(request.start("https://github.com/owner/repo"))
        self.assertTrue(completed.wait(5))
        result = request.result()
        self.assertEqual(result.title, "Не удалось подтвердить")
        self.assertNotIn("PRIVATE_DIAGNOSTIC", repr(result))

    def test_editing_input_discards_old_result_even_if_it_arrives_late(self):
        release = threading.Event()
        completed = threading.Event()
        self.addCleanup(release.set)

        def checker(link):
            release.wait(5)
            return CheckView("Проверки прошли", link, "")

        request = ScreenRequest(checker, finished=completed.set)
        self.assertTrue(request.start("old"))
        request.invalidate()
        release.set()
        self.assertTrue(completed.wait(5))
        self.assertIsNone(request.result())
        self.assertFalse(request.running)

        completed.clear()
        self.assertTrue(request.start("new"))
        self.assertTrue(completed.wait(5))
        self.assertEqual(request.result().message, "new")


    def test_anonymous_layout_has_no_auth_button_and_reconnect_message_is_safe(self):
        tk, ttk = Mock(), _ttk()
        tk.StringVar.side_effect = lambda **_kwargs: Mock()
        ttk.Button.side_effect = lambda *_args, **_kwargs: Mock()
        view = _build_window(tk, ttk, sign_in_enabled=False)
        self.assertIsNone(view.sign_in)
        self.assertNotIn("Подключить GitHub", [call.kwargs["text"] for call in ttk.Button.call_args_list])
        controller = _ScreenController(view, RuntimeError, None)
        controller.bind(windows=False)
        self.assertIsNone(controller.auth)
        controller._check = Mock(running=False)
        view.link.get.return_value = "https://github.com/owner/repo"
        controller._check.result.return_value = CheckView("Подключение истекло", "Снова без входа.", "", True)
        controller.poll()
        view.title.set.assert_called_once_with("Подключение истекло")
        view.check_button.configure.assert_called_with(state="normal")

    def test_about_describes_runtime_not_release_or_portable_installation(self):
        for frozen, launch in ((False, "Запуск: через Python (упаковка не заявлена)."),
                               (True, "Запуск: упакованное приложение."),
                               ("unknown", "Способ запуска не определён.")):
            with self.subTest(frozen=frozen):
                self.assertEqual(_about_text((3, 12, 3, "final", 0), frozen),
                                 f"Версия Project Controller: сборка не сообщает.\nPython: 3.12.3\n{launch}")
        for level, suffix in (("alpha", "a"), ("beta", "b"), ("candidate", "rc")):
            with self.subTest(level=level):
                self.assertIn(f"Python: 3.15.0{suffix}2\n",
                              _about_text((3, 15, 0, level, 2), False))

    def test_about_is_opened_explicitly_in_the_current_workspace(self):
        tk, ttk, messages = Mock(), _ttk(), Mock()
        marker = "/not-a-version-or-path-to-display"
        with (patch.dict(sys.modules, {"tkinter": SimpleNamespace(messagebox=messages)}),
              patch.object(sys, "frozen", marker, create=True)):
            view = _build_window(tk, ttk, sign_in_enabled=False)
            messages.showinfo.assert_not_called()
            self.assertNotIn("О программе", [c.kwargs.get("text") for c in ttk.Button.call_args_list])
            nav = _PracticeNavigation(tk, ttk, _ScreenController(view, RuntimeError, None), Mock())
            nav.show_help()
            buttons = [c for c in ttk.Button.call_args_list if c.kwargs.get("text") == "О программе"]
            self.assertEqual(len(buttons), 1)
            buttons[0].kwargs["command"]()
        messages.showinfo.assert_called_once()
        title, text = messages.showinfo.call_args.args
        self.assertEqual(title, "О программе")
        self.assertIs(messages.showinfo.call_args.kwargs["parent"], view.root)
        current = sys.version_info
        self.assertIn(f"Python: {current.major}.{current.minor}.{current.micro}", text)
        self.assertIn("Способ запуска не определён", text)
        self.assertIn("Версия Project Controller: сборка не сообщает", text)
        self.assertNotIn(marker, text)
        self.assertIs(buttons[0].kwargs["takefocus"], True)
        with patch.dict(sys.modules, {"tkinter": SimpleNamespace(messagebox=messages)}):
            for flag in (True, False):
                with self.subTest(frozen=flag), patch.object(sys, "frozen", flag, create=True):
                    buttons[0].kwargs["command"]()
                    messages.showinfo.assert_called_with("О программе", _about_text(sys.version_info, flag),
                                                         parent=view.root)

    def test_connection_button_is_separate_and_only_opens_on_click(self):
        tk, ttk, opener = Mock(), _ttk(), Mock()
        view = _build_window(tk, ttk, sign_in_enabled=False, codex_opener=opener)
        opener.assert_not_called()
        call, = [c for c in ttk.Button.call_args_list if c.kwargs["text"] == "Проверить связь с Codex"]
        call.kwargs["command"]()
        opener.assert_called_once_with(view.root)

    def test_question_hint_supports_focus_hover_click_enter_and_escape(self):
        tk, ttk, messages = Mock(), _ttk(), Mock()
        tk.Toplevel.side_effect = lambda *a, **k: Mock()
        with patch.dict(sys.modules, {"tkinter": SimpleNamespace(messagebox=messages)}):
            button = hint_button(tk, ttk, Mock(), Mock(), "Термин", "Пояснение")
            button.winfo_rootx.return_value = 10
            button.winfo_rooty.return_value = 20
            button.winfo_height.return_value = 20
            handlers = {c.args[0]: c.args[1] for c in button.bind.call_args_list}
            handlers["<Enter>"]()
            handlers["<FocusIn>"]()
            tk.Toplevel.assert_called_once()
            messages.showinfo.assert_not_called()
            self.assertEqual(handlers["<Escape>"](), "break")
            handlers["<FocusIn>"]()
            handlers["<Return>"]()
            messages.showinfo.assert_called_once()
            ttk.Button.call_args.kwargs["command"]()
            self.assertEqual(messages.showinfo.call_count, 2)

    def test_header_routes_use_existing_navigation_guard(self):
        tk, ttk, projects = Mock(), _ttk(), Mock()
        ttk.Frame.side_effect = lambda *a, **k: Mock()
        ttk.Button.side_effect = lambda *a, **k: Mock()
        view = _build_window(tk, ttk, sign_in_enabled=False)
        controller = _ScreenController(view, RuntimeError, None)
        nav = _PracticeNavigation(tk, ttk, controller, projects)
        self.assertIn("Все проекты", [c.kwargs.get("text") for c in ttk.Button.call_args_list])
        self.assertIn("Проверить сборку GitHub", [c.kwargs.get("text") for c in ttk.Button.call_args_list])
        nav.request_github()
        view.notebook.select.assert_called_once_with(view.projects)
        pending = projects.request_navigation.call_args.args[0]
        pending()
        view.notebook.select.assert_called_with(view.github)
        nav.request_index()
        projects.open_index.assert_not_called()
        projects.request_navigation.call_args.args[0]()
        projects.open_index.assert_called_once_with()
        view.notebook.select.assert_called_with(view.projects)
        view.notebook.enable_traversal.assert_not_called()

    def test_help_requires_explicit_guarded_entry_and_returns_to_same_projects(self):
        tk, ttk, opener = Mock(TclError=RuntimeError), _ttk(), Mock()
        ttk.Frame.side_effect = lambda *a, **k: Mock()
        buttons = {}

        def button(parent, **options):
            widget = Mock()
            if "command" in options:
                widget.configure(command=options["command"])
            buttons[options["text"]] = widget
            return widget

        def click(text):
            buttons[text].configure.call_args.kwargs["command"]()

        ttk.Button.side_effect = button
        with (patch("project_controller.beginner_screen.practice_launcher", return_value=opener) as factory,
              patch("project_controller.beginner_screen.WorkspaceScreen") as workspace,
              patch("project_controller.beginner_screen.ProjectWorkspace") as projects):
            _show_window(tk, ttk)
            idle = []
            tk.Tk.return_value.after_idle.side_effect = idle.append
            notebook = ttk.Notebook.return_value
            tabs = notebook.add.call_args_list
            self.assertEqual([c.kwargs["text"] for c in tabs], ["Проекты", "GitHub"])
            first = tabs[0].args[0]
            self.assertIs(projects.call_args.args[2], first)
            notebook.select.return_value = str(first)
            notebook.select.assert_called_once_with(first)
            factory.assert_not_called()
            click("Помощь")
            click("Закрыть")
            workspace.assert_not_called()
            projects.return_value.request_navigation.assert_not_called()
            click("Помощь")
            click("Попробовать на примере")
            workspace.assert_not_called()
            factory.assert_not_called()
            # A blocked navigation has no side effects; permission can also arrive
            # asynchronously after an explicit local save.
            approved = projects.return_value.request_navigation.call_args.args[0]
            approved()
            workspace.assert_called_once()
            click("Вернуться к моим проектам")
            notebook.select.assert_called_with(first)
            while idle:
                idle.pop(0)()
            self.assertTrue(projects.return_value.focus_workspace.called)
            projects.return_value.request_navigation.side_effect = lambda action: action()
            click("Помощь")
            click("Попробовать на примере")
            workspace.assert_called_once()
            factory.assert_called_once()
            opener.assert_not_called()
            projects.assert_called_once()
            self.assertIn("Вставить ссылку", buttons)
            self.assertIn("Проверить сборку", buttons)

    def test_help_cancel_and_async_entry_restore_focus_without_stranding_modal_dialog(self):
        tk, ttk, opener = Mock(), _ttk(), Mock()
        tk.Toplevel.side_effect = lambda *a, **k: Mock()
        ttk.Frame.side_effect = lambda *a, **k: Mock()
        ttk.Button.side_effect = lambda *a, **k: Mock()
        projects = Mock()
        view = _build_window(tk, ttk, sign_in_enabled=False)
        view.notebook.select.return_value = str(view.projects)
        controller = _ScreenController(view, RuntimeError, None)
        nav = _PracticeNavigation(tk, ttk, controller, projects)
        idle = []
        view.root.after_idle.side_effect = idle.append

        def drain_idle():
            while idle:
                idle.pop(0)()

        # The real guard rejects a cancelled request by not invoking its callback.
        nav.show_help()
        nav.request_example()
        projects.focus_workspace.assert_not_called()
        drain_idle()
        projects.focus_workspace.assert_called_once_with()
        view.help_button.focus_set.assert_not_called()

        # A local save can complete while the owner has reopened Help. Only the
        # original permission may open the example, and no modal may remain.
        nav.show_help()
        nav.request_example()
        pending = projects.request_navigation.call_args.args[0]
        nav.show_help()
        second = nav.dialog
        projects.focus_workspace.reset_mock()
        with (patch("project_controller.beginner_screen.practice_launcher", return_value=opener),
              patch("project_controller.beginner_screen.WorkspaceScreen") as workspace):
            pending()
            drain_idle()
            second.destroy.assert_called_once()
            self.assertIsNone(nav.dialog)
            workspace.assert_called_once()
            projects.focus_workspace.assert_not_called()
            view.help_button.focus_set.assert_not_called()
            nav.return_to_projects()
            projects.focus_workspace.assert_not_called()
            # Tk maps the selected notebook page at idle, not inside grid().
            drain_idle()
            projects.focus_workspace.assert_called_once_with()
            opener.assert_not_called()

    def test_cancelled_project_close_does_not_clear_github_or_destroy_window(self):
        tk, ttk = Mock(), _ttk()
        view = _build_window(tk, ttk, sign_in_enabled=True)
        controller = _ScreenController(view, RuntimeError, "test-client")
        controller.auth = Mock()
        controller.projects = Mock()
        controller.projects.request_close.return_value = False
        controller._check = Mock()
        controller.close()
        controller.auth.clear.assert_not_called()
        controller._check.invalidate.assert_not_called()
        view.root.destroy.assert_not_called()

    def test_closing_workspace_while_pending_immediately_forgets_github_auth(self):
        tk, ttk = Mock(), _ttk()
        view = _build_window(tk, ttk, sign_in_enabled=True)
        controller = _ScreenController(view, RuntimeError, "test-client")
        controller.auth = Mock()
        controller.workspace = Mock()
        controller.workspace.defer_close.return_value = True
        controller._check = Mock()
        controller.close()
        controller.auth.clear.assert_called_once()
        controller._check.invalidate.assert_called_once()
        view.root.withdraw.assert_called_once()
        view.root.destroy.assert_not_called()

    def test_authentication_checker_captures_token_when_check_begins(self):
        tk, ttk = Mock(), _ttk()
        view = _build_window(tk, ttk, sign_in_enabled=True)
        controller = _ScreenController(view, RuntimeError, "test-client")
        self.assertIsNotNone(controller.auth)
        view.link.get.return_value = "https://github.com/owner/repo"
        controller.auth.token = "initial"
        controller._check = Mock(running=False)
        with patch("project_controller.beginner_screen.authenticated_check") as check:
            controller.start()
            checker = controller._check.start.call_args.kwargs["checker"]
            controller.auth.token = "new"
            checker(view.link.get())
        check.assert_called_once_with("https://github.com/owner/repo", token="initial")
