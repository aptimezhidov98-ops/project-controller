"""Default offline workspace and the separate read-only GitHub screen."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from queue import Empty, Queue
from threading import Thread
from typing import TYPE_CHECKING

from .beginner_auth_read import authenticated_check
from .beginner_check import CheckView, check, parse_public_link
from .beginner_signin import SignInController, SignInRequest
from .device_signin import DeviceSignIn
from .practice_launcher import practice_launcher
from .project_workspace import ProjectWorkspace, configure_workspace_styles
from .workspace_screen import WorkspaceScreen

if TYPE_CHECKING:
    import tkinter
    from tkinter import ttk as widgets

_PRODUCT = "Project Controller"
_WINDOWS_V_KEY = 0x56
_TK_CONTROL = 0x04
# Tk reports Shift and Alt separately on Windows; AltGr can also set Control.
_TK_OTHER_MODIFIERS = 0x01 | 0x08 | 0x10000 | 0x20000
_UNCONFIRMED = CheckView(
    "Не удалось подтвердить",
    "Проверка не завершилась. Попробуйте снова. Это не означает, что сборка сломана.",
    "",
)


def _about_text(version: tuple[int, int, int, str, int], frozen: object) -> str:
    """Describe only this process, without inferring the release, installer or archive."""
    major, minor, micro, level, serial = version
    suffix = "" if level == "final" else {"alpha": "a", "beta": "b", "candidate": "rc"}[level] + str(serial)
    if frozen is True:
        launch = "Запуск: упакованное приложение."
    elif frozen is False:
        launch = "Запуск: через Python (упаковка не заявлена)."
    else:
        launch = "Способ запуска не определён."
    return (f"Версия {_PRODUCT}: сборка не сообщает.\n"
            f"Python: {major}.{minor}.{micro}{suffix}\n{launch}")


def _show_about(root: tkinter.Tk) -> None:
    from tkinter import messagebox

    messagebox.showinfo("О программе", _about_text(sys.version_info, getattr(sys, "frozen", False)), parent=root)


def link_from_clipboard(read_text):
    """Read once on explicit paste, then use the same local link validation."""
    text = read_text()
    return text.strip() if isinstance(text, str) and parse_public_link(text) is not None else None


def bind_paste(entry, paste, *, windows):
    """Make Windows Ctrl+V independent of the character in the active layout."""
    entry.bind("<<Paste>>", paste)
    if not windows:
        entry.bind("<Control-v>", paste)
        return

    def control_key(event):
        # Tk's Windows KeyPress keycode contains the Win32 virtual key.
        if (event.keycode == _WINDOWS_V_KEY
                and event.state & (_TK_CONTROL | _TK_OTHER_MODIFIERS) == _TK_CONTROL):
            return paste(event)
        return None

    entry.bind("<Control-KeyPress>", control_key)


class ScreenRequest:
    """Keep Tk on the main thread; at most one network check is in flight."""

    def __init__(self, checker: Callable[[str], CheckView] = check, *,
                 finished: Callable[[], None] | None = None):
        self._checker = checker
        self._finished = finished
        self._results: Queue[CheckView] = Queue()
        self.running = False
        self._discard = False

    def start(self, link: str, *, checker: Callable[[str], CheckView] | None = None) -> bool:
        if self.running:
            return False
        self.running = True
        self._discard = False
        try:
            Thread(target=self._run, args=(link, checker if checker is not None else self._checker), daemon=True).start()
        except RuntimeError:
            self._results.put(_UNCONFIRMED)
        return True

    def _run(self, link, checker):
        try:
            view = checker(link)
        except Exception:  # noqa: BLE001 - a worker failure must release the screen, not look like success.
            view = _UNCONFIRMED
        self._results.put(view)
        if self._finished is not None:
            self._finished()

    def invalidate(self):
        self._discard = True

    def result(self) -> CheckView | None:
        try:
            view = self._results.get_nowait()
        except Empty:
            return None
        self.running = False
        return None if self._discard else view


@dataclass(frozen=True)
class _SignInWidgets:
    button: widgets.Button
    status: tkinter.StringVar

    def render(self, message: str, action: str) -> None:
        self.status.set(message)
        self.button.configure(text=action)


@dataclass(frozen=True)
class _Window:
    root: tkinter.Tk
    notebook: widgets.Notebook
    help_button: widgets.Button
    projects: widgets.Frame
    github: widgets.Frame
    header: widgets.Frame
    projects_button: widgets.Button
    github_button: widgets.Button
    link: tkinter.StringVar
    entry: widgets.Entry
    paste_button: widgets.Button
    check_button: widgets.Button
    title: tkinter.StringVar
    message: tkinter.StringVar
    details_button: widgets.Button
    details: tkinter.Text
    sign_in: _SignInWidgets | None


    def hide_details(self) -> None:
        self.details.grid_remove()
        self.details_button.configure(text="Подробности")

    def toggle_details(self) -> None:
        if self.details.winfo_ismapped():
            self.hide_details()
        else:
            self.details.grid()
            self.details_button.configure(text="Скрыть подробности")

    def show(self, result: CheckView) -> None:
        self.title.set(result.title)
        self.message.set(result.message)
        self.hide_details()
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", result.details)
        self.details.configure(state="disabled")
        if result.details:
            self.details_button.grid()
        else:
            self.details_button.grid_remove()

def _build_sign_in_widgets(tk, ttk, frame) -> _SignInWidgets:
    status = tk.StringVar(value="Проверка без входа")
    row = ttk.Frame(frame)
    row.grid(row=9, column=0, sticky="ew", pady=(8, 0))
    button = ttk.Button(row, text="Подключить GitHub")
    button.grid(row=0, column=0, sticky="w")
    ttk.Label(row, textvariable=status, wraplength=320).grid(row=0, column=1, sticky="w", padx=(8, 0))
    return _SignInWidgets(button, status)


def _build_window(
    tk, ttk, *, sign_in_enabled: bool, codex_opener: Callable[[tkinter.Tk], None] | None = None,
) -> _Window:
    root = tk.Tk()
    root.title(_PRODUCT)
    root.minsize(610, 500)
    root.geometry("1040x620")
    root.columnconfigure(0, weight=1)
    root.rowconfigure(2, weight=1)
    configure_workspace_styles(ttk, root)
    header = ttk.Frame(root, style="ProjectHeader.TFrame", padding=("12p", "7p"))
    header.grid(row=0, column=0, sticky="ew")
    header.columnconfigure(3, weight=1)
    brand = ttk.Label(header, text=_PRODUCT, style="ProjectHeader.TLabel")
    brand.grid(row=0, column=0, sticky="w", padx=(0, 12))
    projects_button = ttk.Button(header, text="Все проекты", style="ProjectNav.TButton")
    projects_button.grid(row=0, column=1, padx=4)
    github_button = ttk.Button(header, text="Проверить сборку GitHub", style="ProjectNav.TButton")
    github_button.grid(row=0, column=2, padx=4)
    help_button = ttk.Button(header, text="Помощь", style="ProjectNav.TButton")
    help_button.grid(row=0, column=4, sticky="e")
    def resize_header(event):
        requested = sum(widget.winfo_reqwidth() for widget in (brand, projects_button, github_button, help_button))
        narrow = event.width < requested + 48
        projects_button.grid(row=1 if narrow else 0, column=0 if narrow else 1, sticky="w")
        github_button.grid(row=1 if narrow else 0, column=1 if narrow else 2, sticky="w",
                           columnspan=2 if narrow else 1)
    header.bind("<Configure>", resize_header)
    ttk.Label(root, text="Локальные данные · ручная работа · модели не подключены",
              style="ProjectBanner.TLabel").grid(row=1, column=0, sticky="ew")
    notebook = ttk.Notebook(root, style="ProjectHidden.TNotebook", takefocus=False)
    notebook.grid(row=2, column=0, sticky="nsew")
    projects = ttk.Frame(notebook, style="ProjectPaper.TFrame")
    frame = ttk.Frame(notebook, padding=24)
    notebook.add(projects, text="Проекты")
    notebook.add(frame, text="GitHub")
    notebook.select(projects)
    # The header is the only mode switch; notebook traversal must not bypass the guard.
    for event in ("<Control-Tab>", "<Control-Shift-Tab>", "<Left>", "<Right>"):
        notebook.bind(event, lambda _event: "break")
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(8, weight=1)
    style = ttk.Style(root)
    style.configure("Heading.TLabel", font=("TkDefaultFont", 17, "bold"))
    style.configure("Status.TLabel", font=("TkDefaultFont", 12, "bold"))

    ttk.Label(frame, text="Проверка сборки GitHub", style="Heading.TLabel").grid(
        row=0, column=0, sticky="w", pady=(0, 7),
    )
    ttk.Label(frame, text="Скопируйте ссылку с GitHub и нажмите «Вставить ссылку».",
              wraplength=480).grid(row=1, column=0, sticky="w", pady=(0, 15))
    ttk.Label(frame, text="Ссылка на GitHub").grid(row=2, column=0, sticky="w", pady=(0, 4))

    link = tk.StringVar()
    link_row = ttk.Frame(frame)
    link_row.grid(row=3, column=0, sticky="ew")
    link_row.columnconfigure(0, weight=1)
    entry = ttk.Entry(link_row, textvariable=link, width=30)
    entry.grid(row=0, column=0, sticky="ew")
    paste_button = ttk.Button(link_row, text="Вставить ссылку")
    paste_button.grid(row=0, column=1, padx=(8, 0), sticky="e")
    button = ttk.Button(frame, text="Проверить сборку", state="disabled")
    button.grid(row=4, column=0, sticky="w", pady=(12, 16))

    title = tk.StringVar(value="Готово к проверке")
    message = tk.StringVar(value="Программа только читает результаты. Она ничего не меняет на GitHub.")
    ttk.Label(frame, textvariable=title, style="Status.TLabel").grid(row=5, column=0, sticky="w")
    summary = ttk.Label(frame, textvariable=message, wraplength=480, justify="left")
    summary.grid(row=6, column=0, sticky="w", pady=(5, 10))
    frame.bind("<Configure>", lambda event: summary.configure(wraplength=max(350, event.width - 48)))

    details_button = ttk.Button(frame, text="Подробности")
    details_button.grid(row=7, column=0, sticky="w")
    details = tk.Text(frame, height=6, wrap="word", state="disabled")
    details.grid(row=8, column=0, sticky="nsew", pady=(8, 0))
    details.grid_remove()
    details_button.grid_remove()

    sign_in = _build_sign_in_widgets(tk, ttk, frame) if sign_in_enabled else None
    if codex_opener is not None:
        probe = ttk.Button(frame, text="Проверить связь с Codex", command=partial(codex_opener, root))
        probe.grid(row=10, column=0, sticky="w", pady=(8, 0))
    return _Window(root, notebook, help_button, projects, frame, header, projects_button, github_button,
                   link, entry, paste_button, button, title, message, details_button, details, sign_in)



class _ScreenController:
    """Bind widgets to the check and optional sign-in on Tk's main thread."""

    def __init__(self, view: _Window, clipboard_error: type[Exception], client_id: str | None):
        self.view = view
        self._clipboard_error = clipboard_error
        self._check = ScreenRequest()
        self._codex_open = False
        self.workspace: WorkspaceScreen | None = None
        self.projects: ProjectWorkspace | None = None
        self.auth: SignInController | None = (
            SignInController(partial(SignInRequest, partial(DeviceSignIn, client_id)),
                             self.later, view.sign_in.render, self.refresh)
            if view.sign_in is not None and client_id else None
        )

    def bind(self, *, windows: bool) -> None:
        view = self.view
        if view.sign_in is not None:
            view.sign_in.button.configure(command=self.connect)
        view.root.protocol("WM_DELETE_WINDOW", self.close)
        view.link.trace_add("write", self.input_changed)
        view.details_button.configure(command=view.toggle_details)
        view.paste_button.configure(command=self.paste)
        view.check_button.configure(command=self.start)
        bind_paste(view.entry, self.paste, windows=windows)
        view.entry.bind("<Return>", self.start)

    def later(self, callback: Callable[[], None]) -> None:
        self.view.root.after(100, callback)

    @property
    def signing_in(self) -> bool:
        return self.auth is not None and self.auth.in_progress

    def refresh(self) -> None:
        view = self.view
        can_check = view.link.get().strip() and not self._check.running and not self.signing_in
        view.check_button.configure(state="normal" if can_check else "disabled")
        if view.sign_in is not None:
            view.sign_in.button.configure(state="disabled" if self._check.running else "normal")

    def paste(self, _event=None) -> str:
        view = self.view
        try:
            copied_link = link_from_clipboard(view.root.clipboard_get)
        except self._clipboard_error:
            copied_link = None
        if copied_link is None:
            if not self._check.running:
                self.view.show(CheckView("В буфере нет подходящей ссылки",
                                    "Скопируйте адрес публичного проекта или изменения на GitHub и попробуйте снова.", ""))
        else:
            view.link.set(copied_link)
            view.entry.icursor("end")
        view.entry.focus_set()
        return "break"

    def input_changed(self, *_args) -> None:
        self._check.invalidate()
        if self._check.running:
            result = CheckView("Ссылка изменилась",
                               "Дождитесь окончания предыдущей проверки и нажмите кнопку снова.", "")
        else:
            result = CheckView("Готово к проверке", "Программа только читает результаты.", "")
        self.view.show(result)
        self.refresh()

    def poll(self) -> None:
        result = self._check.result()
        if self._check.running:
            self.later(self.poll)
            return
        if result is None:
            result = CheckView("Готово к проверке", "Проверьте новую ссылку, нажав кнопку.", "")
        elif result.reconnect and self.auth is not None:
            self.auth.expire()
        self.view.show(result)
        self.refresh()

    def start(self, _event=None) -> None:
        link = self.view.link.get()
        if self.signing_in or not link.strip():
            return
        token = self.auth.token if self.auth is not None else None
        checker = partial(authenticated_check, token=token) if token is not None else None
        if self._check.start(link, checker=checker):
            self.view.show(CheckView("Проверяю сборку", "Жду ответ GitHub. Окно можно закрыть.", ""))
            self.refresh()
            self.later(self.poll)

    def connect(self) -> None:
        if self.auth is not None:
            self.auth.toggle(check_running=self._check.running)

    def open_codex(self, opener: Callable[[tkinter.Tk], None]) -> None:
        if self._codex_open:
            return
        self._codex_open = True
        try:
            opener(self.view.root)
        finally:
            self._codex_open = False

    def close(self) -> None:
        if self._codex_open:
            return
        if self.projects is not None and not self.projects.request_close(self.close):
            return
        if self.auth is not None:
            self.auth.clear()
        self._check.invalidate()
        if self.workspace is not None and self.workspace.defer_close(self.close):
            # Tk stays alive to reap the offline worker. No further UI actions or stale replies.
            self.view.root.withdraw()
            return
        self.view.root.destroy()


class _PracticeNavigation:
    """The example is not a notebook tab. Only a confirmed Help action can show it."""

    def __init__(self, tk, ttk, controller: _ScreenController, projects: ProjectWorkspace) -> None:
        self.tk, self.ttk = tk, ttk
        self.controller, self.projects = controller, projects
        self.view = controller.view
        self.dialog: tkinter.Toplevel | None = None
        self.example: widgets.Frame | None = None
        self.back: widgets.Button | None = None
        self._showing_example = False

    def request_index(self) -> None:
        self.projects.request_navigation(self.show_index)

    def show_index(self) -> None:
        self._dismiss_help()
        self.projects.open_index()
        self.view.notebook.select(self.view.projects)
        self.view.root.after_idle(self._restore_focus)

    def request_github(self) -> None:
        self.projects.request_navigation(self.show_github)

    def show_github(self) -> None:
        self._dismiss_help()
        self.view.notebook.select(self.view.github)
        self.view.root.after_idle(self._restore_github_focus)

    def _restore_github_focus(self) -> None:
        if not self._showing_example and self.dialog is None and self.view.notebook.select() == str(self.view.github):
            self.view.entry.focus_set()

    def show_help(self) -> None:
        if self._showing_example:
            return
        if self.dialog is not None:
            self.dialog.lift()
            return
        dialog = self.dialog = self.tk.Toplevel(self.view.root)
        dialog.title("Помощь")
        dialog.transient(self.view.root)
        body = self.ttk.Frame(dialog, padding=16)
        body.grid(sticky="nsew")
        self.ttk.Label(body, text="Познакомьтесь с ручным циклом на учебных данных.",
                       wraplength=320, justify="left").grid(sticky="w", columnspan=2)
        enter = self.ttk.Button(body, text="Попробовать на примере", command=self.request_example)
        enter.grid(row=1, column=0, sticky="w", pady=(12, 0))
        self.ttk.Button(body, text="О программе", takefocus=True, command=self.show_about).grid(
            row=2, column=0, sticky="w", pady=6)
        self.ttk.Button(body, text="Закрыть", command=self.close_help).grid(row=1, column=1, padx=6, pady=(12, 0))
        dialog.protocol("WM_DELETE_WINDOW", self.close_help)
        dialog.bind("<Escape>", lambda _event: self.close_help())
        dialog.grab_set()
        enter.focus_set()

    def _dismiss_help(self) -> None:
        if self.dialog is not None:
            self.dialog.destroy()
            self.dialog = None

    def _restore_focus(self) -> None:
        # A save can finish (or Help can reopen) before the deferred Tk callback.
        if self._showing_example or self.dialog is not None:
            return
        if self.view.notebook.select() == str(self.view.projects):
            self.projects.focus_workspace()
        else:
            self.view.help_button.focus_set()

    def show_about(self) -> None:
        self._dismiss_help()
        _show_about(self.view.root)
        self.view.root.after_idle(self._restore_focus)

    def close_help(self) -> None:
        self._dismiss_help()
        self.view.root.after_idle(self._restore_focus)

    def request_example(self) -> None:
        self._dismiss_help()
        self.projects.request_navigation(self.show_example)
        self.view.root.after_idle(self._restore_focus)

    def show_example(self) -> None:
        self._showing_example = True
        # While an async save was being confirmed, the owner may have opened
        # Help again. Release that dialog and its grab before showing the example.
        self._dismiss_help()
        if self.example is None:
            self.example = self.ttk.Frame(self.view.root, padding=8)
            self.example.columnconfigure(0, weight=1)
            self.example.rowconfigure(1, weight=1)
            self.back = self.ttk.Button(self.example, text="Вернуться к моим проектам", command=self.return_to_projects)
            self.back.grid(row=0, column=0, sticky="w", pady=(0, 6))
            area = self.ttk.Frame(self.example)
            area.grid(row=1, column=0, sticky="nsew")
            self.controller.workspace = WorkspaceScreen(self.tk, self.ttk, area, practice_launcher())
        self.view.notebook.grid_remove()
        self.view.header.grid_remove()
        self.example.grid(row=2, column=0, sticky="nsew")
        if self.back is not None:
            self.back.focus_set()

    def return_to_projects(self) -> None:
        self._showing_example = False
        if self.example is not None:
            self.example.grid_remove()
        self.view.notebook.grid()
        self.view.notebook.select(self.view.projects)
        self.view.header.grid()
        # Tk lays out the selected notebook page at idle; only then test
        # whether its previously focused control is mapped.
        self.view.root.after_idle(self._restore_focus)


def _show_window(tk, ttk, *, client_id: str | None = None) -> None:
    def open_probe(_root: tkinter.Tk) -> None:
        from .codex_probe_dialog import show_codex_probe

        controller.open_codex(partial(show_codex_probe, tk, ttk))

    windows = sys.platform == "win32"
    view = _build_window(tk, ttk, sign_in_enabled=bool(client_id),
                         codex_opener=open_probe if windows else None)
    controller = _ScreenController(view, tk.TclError, client_id)
    controller.projects = ProjectWorkspace(tk, ttk, view.projects, view.root)

    navigation = _PracticeNavigation(tk, ttk, controller, controller.projects)
    view.help_button.configure(command=navigation.show_help)
    view.projects_button.configure(command=navigation.request_index)
    view.github_button.configure(command=navigation.request_github)
    controller.bind(windows=windows)
    view.root.mainloop()

def _startup_error():
    message = "Не удалось открыть окно Project Controller. Нужен Python 3.10 или новее с поддержкой Tcl/Tk."
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, _PRODUCT, 0x10)
    elif sys.stderr is not None:
        print(message, file=sys.stderr)


def main():
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        _startup_error()
        return 1
    try:
        _show_window(tk, ttk, client_id=os.environ.get("PROJECT_CONTROLLER_GITHUB_CLIENT_ID"))
    except tk.TclError:
        _startup_error()
        return 1
    return 0
