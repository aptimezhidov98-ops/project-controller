"""Screen request handling without a display or the network."""

import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from project_controller.beginner_check import CheckView
from project_controller.beginner_screen import (
    ScreenRequest,
    bind_paste,
    link_from_clipboard,
)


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
