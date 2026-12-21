"""Open the installed source tree's fixed offline rehearsal, without a terminal."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import tkinter

_ENTRY = "rehearse_coordinator_screen.py"
_REQUIRED = (_ENTRY, "rehearse_coordinator_restart.py", "rehearse_offline_coordinator.py",
             "rehearse_codex_receipt.py")
_FAILURE = "Не удалось открыть учебную пробу. Проверьте, что архив приложения распакован полностью."
_DESKTOP_ENV = frozenset({
    "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "LOCALAPPDATA",
    "DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "LANG", "LC_ALL", "LC_CTYPE",
})


def _desktop_env() -> dict[str, str]:
    # The simulation needs display and temporary-directory settings, not provider credentials.
    return {**{key: value for key, value in os.environ.items() if key.upper() in _DESKTOP_ENV},
            "PYTHONNOUSERSITE": "1"}



class _PracticeLauncher:
    def __init__(self, examples: Path, interpreter: str) -> None:
        self.examples = examples
        self.interpreter = interpreter
        self.process: subprocess.Popen[bytes] | None = None

    def __call__(self, root: tkinter.Tk) -> None:
        if self.process is not None and self.process.poll() is None:
            return
        try:
            self.process = subprocess.Popen(
                [self.interpreter, "-E", "-s", "-B", str(self.examples / _ENTRY)],
                cwd=self.examples.parent,
                env=_desktop_env(),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            self.process = None
            self._show_failure(root)
            return
        process = self.process
        self._watch(root, process)

    def _watch(self, root: tkinter.Tk, process: subprocess.Popen[bytes]) -> None:
        if process is not self.process:
            return
        rc = process.poll()
        if rc is None:
            root.after(250, self._watch, root, process)
        elif rc != 0:
            self._show_failure(root)

    @staticmethod
    def _show_failure(root: tkinter.Tk) -> None:
        from tkinter import messagebox

        messagebox.showerror("Учебная проба без Codex", _FAILURE, parent=root)


def practice_launcher() -> Callable[[tkinter.Tk], None] | None:
    """Only a complete source ZIP includes the standalone example and a Python interpreter."""
    if getattr(sys, "frozen", False) or not sys.executable:
        return None
    examples = Path(__file__).resolve().parents[1] / "examples"
    if not all((examples / filename).is_file() for filename in _REQUIRED):
        return None
    return _PracticeLauncher(examples, sys.executable)
