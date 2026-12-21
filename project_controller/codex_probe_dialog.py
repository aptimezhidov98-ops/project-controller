"""A Windows-only, manually confirmed Codex connection check for the beginner screen."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from queue import Empty, SimpleQueue
from subprocess import SubprocessError
from threading import Event, Thread
from typing import Literal

from .codex_connection_probe import ProbeStatus, check_connection
from .codex_probe_transport import WindowsProbeTransport
from .history_lock import history_lock
from .local_file import validate_local_path
from .windows_probe_pin import lock_directory_path

_DialogStatus = ProbeStatus | Literal["unavailable", "signed_in"]
_MESSAGES: dict[_DialogStatus, str] = {
    "confirmation_required": "Проверьте лимит подписки и подтвердите запуск.",
    "already_started": "Пробное задание уже запускалось. Повтор отключён.",
    "subscription_unconfirmed": "Вход через подписку ChatGPT не подтверждён. Задание не отправлено.",
    "unknown": "Ответ не подтверждён. Если отправка началась, повтор отключён.",
    "connected": "Codex вернул ответ 360. Связь подтверждена; это не независимое ревью.",
    "unavailable": "Проверка недоступна для этой установки Codex.",
    "signed_in": "Вход через подписку подтверждён. Задание ещё не отправлено.",
}


def _local_directory(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _prepare_directory(appdata: Path, *, sign_in: bool) -> tuple[Path, Path] | _DialogStatus:
    validate_local_path(str(appdata))
    if not appdata.is_absolute() or not _local_directory(appdata):
        return "unknown"
    app = appdata / "Project Controller"
    attempt = app / "codex-connection-test"
    for directory in (app, attempt):
        directory.mkdir(exist_ok=True)
        if not _local_directory(directory):
            return "unknown"
    marker = attempt / "codex-connection-started"
    if not sign_in and (marker.exists() or marker.is_symlink()):
        return "already_started"
    codex_home = attempt / "codex-profile"
    codex_home.mkdir(exist_ok=True)
    if not _local_directory(codex_home):
        return "unknown"
    return attempt, codex_home


def _validate_profile(path: Path) -> None:
    configured = os.environ.get("CODEX_HOME")
    originals = [Path.home() / ".codex"]
    if configured:
        originals.append(Path(configured))
    if path.resolve() in {item.resolve() for item in originals}:
        raise OSError("The probe must not use the normal Codex profile.")
    # Do not let a config file alter provider settings or intercept sign-in.
    config = path / "config.toml"
    if config.exists() or config.is_symlink():
        raise OSError("Unexpected probe profile configuration.")
    try:
        info = (path / "auth.json").lstat()
    except FileNotFoundError:
        return
    alias = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or alias:
        raise OSError("Shared or redirected probe credentials.")


def _with_profile(
    attempt: Path, codex_home: Path, cancel: Event, *, sign_in: bool,
) -> _DialogStatus:
    directories = lock_directory_path(codex_home) if sys.platform == "win32" else nullcontext()
    with directories:
        sidecars = attempt / ".locks"
        sidecars.mkdir(exist_ok=True)
        if not _local_directory(sidecars):
            return "unknown"
        with history_lock(attempt / "profile", create_parents=False):
            _validate_profile(codex_home)
            return _with_transport(attempt, codex_home, cancel, sign_in=sign_in)


def _with_transport(
    attempt: Path, codex_home: Path, cancel: Event, *, sign_in: bool,
) -> _DialogStatus:
    with tempfile.TemporaryDirectory(prefix="workspace-", dir=attempt) as path:
        transport = WindowsProbeTransport.from_installation(Path(path), codex_home, cancel)
        if transport is None:
            return "unavailable"
        with transport.verified() as verified:
            if not verified:
                return "unavailable"
            if sign_in:
                return "signed_in" if transport.sign_in() else "subscription_unconfirmed"
            return check_connection(attempt, transport, confirmed=True)


def prepare_and_check(
    appdata: Path, cancel: Event, *, confirmed: bool, sign_in: bool = False,
) -> _DialogStatus:
    if not sign_in and confirmed is not True:
        return "confirmation_required"
    try:
        prepared = _prepare_directory(appdata, sign_in=sign_in)
        if isinstance(prepared, str):
            return prepared
        attempt, codex_home = prepared
        return _with_profile(attempt, codex_home, cancel, sign_in=sign_in)
    except (OSError, ValueError, SubprocessError):
        return "unknown"


class _ConnectionDialog:
    def __init__(self, tk, ttk, root):
        self.window = tk.Toplevel(root)
        self.window.title("Проверка связи с Codex")
        self.window.transient(root)
        self.window.columnconfigure(0, weight=1)
        self.cancel = Event()
        self.status = tk.StringVar(value="Ничего не отправлено.")
        self.approved = tk.BooleanVar(value=False)
        self.result: SimpleQueue[_DialogStatus] = SimpleQueue()
        self.running = False
        self.signing_in = False

        frame = ttk.Frame(self.window, padding=18)
        frame.grid(sticky="nsew")
        ttk.Label(frame, wraplength=480, text=(
            "Одно задание: вычислить 120 × 3. Проект не подключается. Codex запускается в обычной Windows "
            "в режиме чтения; это не запрещает чтение всех остальных папок. Проба может уменьшить лимит "
            "Codex. Для проверки требуется отдельный вход; обычный вход Codex не изменится. "
            "В случае сбоя отправка автоматически не повторяется."
        )).grid(sticky="w", pady=(0, 10))
        ttk.Checkbutton(frame, variable=self.approved,
                        text="Лимит подписки есть, платный перерасход выключен.").grid(sticky="w")
        controls = ttk.Frame(frame)
        controls.grid(sticky="w", pady=8)
        self.start_button = ttk.Button(controls, text="Отправить одно задание", command=self.start)
        self.start_button.grid(row=0, column=0)
        self.signin_button = ttk.Button(controls, text="Войти через ChatGPT", command=self.sign_in)
        self.signin_button.grid(row=0, column=1, padx=(8, 0))
        self.close_button = ttk.Button(controls, text="Закрыть", command=self.close)
        self.close_button.grid(row=0, column=2, padx=(8, 0))
        ttk.Label(frame, textvariable=self.status, wraplength=480).grid(sticky="w")
        self.window.protocol("WM_DELETE_WINDOW", self.close)

    def start(self) -> None:
        if self.running:
            return
        if not self.approved.get():
            self.status.set(_MESSAGES["confirmation_required"])
            return
        self._start_worker(sign_in=False)

    def sign_in(self) -> None:
        if not self.running:
            self._start_worker(sign_in=True)

    def _start_worker(self, *, sign_in: bool) -> None:
        appdata = os.environ.get("LOCALAPPDATA")
        if not appdata:
            self.status.set(_MESSAGES["unavailable"])
            return
        self.running = True
        self.signing_in = sign_in
        self.cancel.clear()
        self.start_button.configure(state="disabled")
        self.signin_button.configure(state="disabled")
        self.close_button.configure(text="Остановить")
        self.status.set("Завершите вход в браузере…" if sign_in else "Проверяю связь…")
        try:
            Thread(target=self._probe, args=(Path(appdata), sign_in), daemon=False).start()
        except RuntimeError:
            self.result.put("unknown")
        self.window.after(100, self.poll)

    def _probe(self, appdata: Path, sign_in: bool) -> None:
        self.result.put(prepare_and_check(appdata, self.cancel, confirmed=not sign_in, sign_in=sign_in))

    def poll(self) -> None:
        try:
            outcome = self.result.get_nowait()
        except Empty:
            self.window.after(100, self.poll)
            return
        self.running = False
        self.close_button.configure(text="Закрыть", state="normal")
        if self.signing_in or outcome == "subscription_unconfirmed":
            self.signin_button.configure(state="normal")
            self.start_button.configure(state="normal")
        if self.cancel.is_set() and outcome not in ("connected", "signed_in"):
            self.status.set("Локальная проверка остановлена. Если запрос уже ушёл, он не будет повторён.")
        else:
            self.status.set(_MESSAGES[outcome])

    def close(self) -> None:
        if self.running:
            self.cancel.set()
            self.close_button.configure(state="disabled")
            self.status.set("Останавливаю локальную проверку…")
        else:
            self.window.destroy()


def show_codex_probe(tk, ttk, root) -> None:
    dialog = _ConnectionDialog(tk, ttk, root)
    dialog.window.grab_set()
    root.wait_window(dialog.window)
