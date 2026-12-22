"""Access only the installed source tree's fixed offline rehearsal."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .codex_probe_transport import bounded_output
from .json_input import decode_local_json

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


def practice_environment() -> dict[str, str]:
    """Allow only local display/temp settings for either process boundary."""
    return {**{key: value for key, value in os.environ.items() if key.upper() in _DESKTOP_ENV},
            "PYTHONNOUSERSITE": "1"}


# Pin the supported fixture projection; unexpected budget changes must disable dispatch.
_TASKS = {"A": 45, "D": 20}
_LIMIT = 70
_RESPONSE_LIMIT = 8192
_REVISION = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class PracticePreview:
    task: str
    units: int
    limit: int


@dataclass(frozen=True)
class PracticeResult:
    task: str
    attempt: str
    submissions: int
    revision: str
    sample: str


def _preview(value: object, task: str) -> PracticePreview | None:
    if not isinstance(value, dict) or set(value) != {"task", "units", "limit"}:
        return None
    units, limit = value["units"], value["limit"]
    if (value["task"] != task or type(units) is not int or units != _TASKS[task]
            or type(limit) is not int or limit != _LIMIT):
        return None
    return PracticePreview(task, units, limit)


def _result(value: dict[str, object], task: str) -> PracticeResult | None:
    if set(value) != {"schema_version", "status", "authorization", "task", "attempt",
                      "submissions", "revision", "sample"}:
        return None
    attempt, revision, sample, submissions = (value["attempt"], value["revision"],
                                              value["sample"], value["submissions"])
    if (value["status"] != "result_received" or value["authorization"] != "not_evaluated"
            or value["task"] != task or not isinstance(attempt, str) or attempt != f"{task}-1"
            or type(submissions) is not int or submissions != 1
            or not isinstance(revision, str) or not _REVISION.fullmatch(revision)
            or not isinstance(sample, str) or sample != f"import decimal  # fixture {task}"):
        return None
    return PracticeResult(task, attempt, submissions, revision, sample)


class _PracticeLauncher:
    def __init__(self, examples: Path, interpreter: str) -> None:
        self.examples = examples
        self.interpreter = interpreter
        self.process: subprocess.Popen[bytes] | None = None

    def describe(self) -> tuple[PracticePreview, PracticePreview] | None:
        value = self._request(None)
        if value is None or set(value) != {"schema_version", "tasks"}:
            return None
        tasks = value["tasks"]
        if not isinstance(tasks, list) or len(tasks) != 2:
            return None
        first, second = _preview(tasks[0], "A"), _preview(tasks[1], "D")
        return (first, second) if first is not None and second is not None else None

    def run(self, task: str) -> PracticeResult | None:
        # Never pass UI text, paths, flags, credentials, or arbitrary arguments.
        if task not in _TASKS:
            return None
        value = self._request(task)
        return _result(value, task) if value is not None else None

    def _request(self, task: str | None) -> dict[str, object] | None:
        if task is not None and task not in _TASKS:
            return None
        args = ["--describe"] if task is None else ["--run", task]
        try:
            if not all((self.examples / filename).is_file() for filename in _REQUIRED):
                return None
            # Reuse the bounded local process collector only, not the Codex adapter.
            reply = bounded_output(
                [self.interpreter, "-E", "-s", "-B", str(self.examples / _ENTRY), *args],
                cwd=self.examples.parent, env=practice_environment(), limit=_RESPONSE_LIMIT,
                timeout=10 if task is None else 100,
            )
            if reply.exit_code != 0 or len(reply.data) > _RESPONSE_LIMIT:
                return None
            value = decode_local_json(reply.data, max_depth=4)
        except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
            return None
        if not isinstance(value, dict) or type(value.get("schema_version")) is not int or value["schema_version"] != 1:
            return None
        return value

    def __call__(self, root: tkinter.Tk) -> None:
        if self.process is not None and self.process.poll() is None:
            return
        try:
            self.process = subprocess.Popen(
                [self.interpreter, "-E", "-s", "-B", str(self.examples / _ENTRY)],
                cwd=self.examples.parent,
                env=practice_environment(),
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


def practice_launcher() -> _PracticeLauncher | None:
    """Only a complete source ZIP includes the standalone example and a Python interpreter."""
    if getattr(sys, "frozen", False) or not sys.executable:
        return None
    examples = Path(__file__).resolve().parents[1] / "examples"
    if not all((examples / filename).is_file() for filename in _REQUIRED):
        return None
    return _PracticeLauncher(examples, sys.executable)
