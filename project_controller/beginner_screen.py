"""One read-only GitHub check per click, with a responsive Tk screen."""

import os
import sys
import webbrowser
from queue import Empty, Queue
from threading import Thread

from .beginner_auth_read import authenticated_check
from .beginner_check import CheckView, check, parse_public_link
from .beginner_signin import SignInRequest
from .device_signin import DeviceSignIn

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

    def __init__(self, checker=check, *, finished=None):
        self._checker = checker
        self._finished = finished
        self._results = Queue()
        self.running = False
        self._discard = False

    def start(self, link, *, checker=None):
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

    def result(self):
        try:
            view = self._results.get_nowait()
        except Empty:
            return None
        self.running = False
        return None if self._discard else view


def _show_window(tk, ttk, *, client_id=None):
    root = tk.Tk()
    root.title(_PRODUCT)
    root.minsize(430, 340)
    root.geometry("570x465")
    root.columnconfigure(0, weight=1)
    root.rowconfigure(0, weight=1)

    frame = ttk.Frame(root, padding=24)
    frame.grid(row=0, column=0, sticky="nsew")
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

    request = ScreenRequest()
    token = None
    signing_in = None
    sign_in_status = tk.StringVar(value="Проверка без входа")
    connect_button = None
    if client_id:
        sign_in_row = ttk.Frame(frame)
        sign_in_row.grid(row=9, column=0, sticky="ew", pady=(8, 0))
        connect_button = ttk.Button(sign_in_row, text="Подключить GitHub")
        connect_button.grid(row=0, column=0, sticky="w")
        ttk.Label(sign_in_row, textvariable=sign_in_status, wraplength=320).grid(
            row=0, column=1, sticky="w", padx=(8, 0),
        )

    def hide_details():
        details.grid_remove()
        details_button.configure(text="Подробности")

    def toggle_details():
        if details.winfo_ismapped():
            hide_details()
        else:
            details.grid()
            details_button.configure(text="Скрыть подробности")

    def show(view):
        title.set(view.title)
        message.set(view.message)
        hide_details()
        details.configure(state="normal")
        details.delete("1.0", "end")
        details.insert("1.0", view.details)
        details.configure(state="disabled")
        if view.details:
            details_button.grid()
        else:
            details_button.grid_remove()

    def refresh_button():
        can_check = link.get().strip() and not request.running and signing_in is None
        button.configure(state="normal" if can_check else "disabled")
        if connect_button is not None:
            connect_button.configure(state="disabled" if request.running else "normal")

    def paste(_event=None):
        try:
            copied_link = link_from_clipboard(root.clipboard_get)
        except tk.TclError:
            copied_link = None
        if copied_link is None:
            if not request.running:
                show(CheckView("В буфере нет подходящей ссылки",
                               "Скопируйте адрес публичного проекта или изменения на GitHub и попробуйте снова.", ""))
        else:
            link.set(copied_link)
            entry.icursor("end")
        entry.focus_set()
        return "break"

    def input_changed(*_args):
        request.invalidate()
        if request.running:
            show(CheckView("Ссылка изменилась", "Дождитесь окончания предыдущей проверки и нажмите кнопку снова.", ""))
        else:
            show(CheckView("Готово к проверке", "Программа только читает результаты.", ""))
        refresh_button()

    def poll():
        nonlocal token
        view = request.result()
        if request.running:
            root.after(100, poll)
            return
        if view is not None:
            if view.reconnect:
                token = None
                sign_in_status.set("Подключение истекло")
                connect_button.configure(text="Подключить GitHub")
            show(view)
        else:
            show(CheckView("Готово к проверке", "Проверьте новую ссылку, нажав кнопку.", ""))
        refresh_button()

    def start(_event=None):
        session_token = token
        checker = None
        if session_token is not None:
            checker = lambda url: authenticated_check(url, session_token)
        if signing_in is None and link.get().strip() and request.start(link.get(), checker=checker):
            show(CheckView("Проверяю сборку", "Жду ответ GitHub. Окно можно закрыть.", ""))
            refresh_button()
            root.after(100, poll)

    def clear_connection():
        nonlocal signing_in, token
        if signing_in is not None:
            signing_in.cancel()
            signing_in = None
        token = None
        sign_in_status.set("Проверка без входа")
        connect_button.configure(text="Подключить GitHub")
        refresh_button()

    def poll_sign_in(current):
        nonlocal signing_in, token
        if signing_in is not current:
            return
        try:
            event, value = current.events.get_nowait()
        except Empty:
            root.after(100, poll_sign_in, current)
            return
        if event == "code":
            code, page = value
            sign_in_status.set(f"Введи код {code} на github.com/login/device")
            try:
                webbrowser.open(page)
            except (OSError, webbrowser.Error):
                pass  # The displayed official address can also be opened manually.
            root.after(100, poll_sign_in, current)
        elif event == "connected":
            signing_in = None
            token = value
            sign_in_status.set("GitHub подключён · только чтение")
            connect_button.configure(text="Отключить GitHub")
            refresh_button()
        else:
            clear_connection()
            sign_in_status.set("Не удалось подключиться. Попробуй снова или проверь без входа.")

    def connect():
        nonlocal signing_in
        if request.running:
            return
        if signing_in is not None or token is not None:
            clear_connection()
            return
        current = SignInRequest(lambda: DeviceSignIn(client_id))
        signing_in = current
        sign_in_status.set("Запрашиваю код на GitHub")
        connect_button.configure(text="Отменить вход")
        current.start()
        refresh_button()
        root.after(100, poll_sign_in, current)

    def close():
        if connect_button is not None:
            clear_connection()
        root.destroy()

    if connect_button is not None:
        connect_button.configure(command=connect)
    root.protocol("WM_DELETE_WINDOW", close)
    link.trace_add("write", input_changed)
    details_button.configure(command=toggle_details)
    paste_button.configure(command=paste)
    button.configure(command=start)
    bind_paste(entry, paste, windows=sys.platform == "win32")
    entry.bind("<Return>", start)
    entry.focus_set()
    root.mainloop()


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
