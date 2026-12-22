"""One fixed offline task in the default workspace, with no executable text field."""

from __future__ import annotations

from collections.abc import Callable
from queue import Empty, SimpleQueue
from threading import Thread
from typing import TYPE_CHECKING

from .practice_launcher import PracticePreview, PracticeResult

if TYPE_CHECKING:
    import tkinter
    from tkinter import ttk

    from .practice_launcher import _PracticeLauncher

_TITLES = {"A": "A · Проверить учебное изменение", "D": "D · Проверить независимый пример"}
_NOT_RUN = "Не запускалось"
_RUNNING = "Выполняется локальная учебная проба"
_RECEIVED = "Ответ получен, проверка не выполнена"
_UNKNOWN = "Исход не подтверждён"
_UNAVAILABLE = "Описание недоступно. Проверьте, что архив исходников распакован полностью."
_NO_MODELS = "Свои поручения и настоящий Codex пока недоступны."


class WorkspaceSession:
    """One explicit dispatch per window. Unknown and stale replies never reopen it."""

    def __init__(self) -> None:
        self.previews: dict[str, PracticePreview] = {}
        self.selected = "A"
        self.started: str | None = None
        self.pending = False
        self.result: PracticeResult | None = None
        self._invalidated = False

    def set_previews(self, previews: tuple[PracticePreview, PracticePreview] | None) -> None:
        self.previews = {item.task: item for item in previews} if previews else {}

    def select(self, task: str) -> bool:
        if self.started is not None and task != self.started:
            self.invalidate()
            return False
        self.selected = task
        return task in _TITLES

    @property
    def can_send(self) -> bool:
        return self.started is None and self.selected in self.previews

    @property
    def status(self) -> str:
        if self.started is None:
            return _NOT_RUN
        if self._invalidated:
            return _UNKNOWN
        if self.pending:
            return _RUNNING
        return _RECEIVED if self.result is not None else _UNKNOWN

    def start(self) -> str | None:
        if not self.can_send:
            return None
        self.started = self.selected
        self.pending = True
        return self.started

    def finish(self, result: PracticeResult | None) -> None:
        if not self.pending:
            return
        self.pending = False
        if not self._invalidated and result is not None and result.task == self.started:
            self.result = result

    def invalidate(self) -> None:
        if self.started is not None:
            self._invalidated = True
            self.result = None


def _replace_text(widget: tkinter.Text, text: str) -> None:
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", text)
    widget.configure(state="disabled")


def _text_panel(tk, ttk, parent, *, width: int) -> tkinter.Text:
    parent.rowconfigure(0, weight=1)
    parent.columnconfigure(0, weight=1)
    style = ttk.Style(parent)
    text = tk.Text(parent, wrap="word", state="disabled", font="TkDefaultFont", width=width,
                   height=8, padx=10, pady=10)
    # Match the current theme's text field where it supplies concrete colors.
    for option in ("background", "foreground"):
        color = style.lookup("TEntry", "fieldbackground" if option == "background" else option)
        if color:
            text.configure(**{option: color})
    scroll = ttk.Scrollbar(parent, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=scroll.set)
    text.grid(row=0, column=0, sticky="nsew")
    scroll.grid(row=0, column=1, sticky="ns")
    return text


class WorkspaceScreen:
    """Tk view of the offline session. Worker processes never access Tk or OAuth."""

    def __init__(self, tk, ttk, parent: ttk.Frame, launcher: _PracticeLauncher | None) -> None:
        self.parent = parent
        self.launcher = launcher
        self.session = WorkspaceSession()
        self.selection = tk.StringVar(value="A")
        self.status = tk.StringVar(value=_NOT_RUN)
        self.preparing = launcher is not None
        self._descriptions: SimpleQueue[tuple[PracticePreview, PracticePreview] | None] = SimpleQueue()
        self._replies: SimpleQueue[PracticeResult | None] = SimpleQueue()
        self._close_after: Callable[[], None] | None = None
        self._wide = True
        self._show_details = True

        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(2, weight=1)
        heading = ttk.Frame(parent)
        heading.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        heading.columnconfigure(0, weight=1)
        ttk.Label(heading, text="Рабочее пространство", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        self.toggle = ttk.Button(heading, text="Скрыть сведения", command=self.toggle_details)
        self.toggle.grid(row=0, column=1, sticky="e")
        self.banner = ttk.Label(parent, text="УЧЕБНЫЙ РЕЖИМ — без сети и моделей. " + _NO_MODELS, justify="left")
        self.banner.grid(row=1, column=0, sticky="ew", pady=(0, 12))

        self.body = ttk.Frame(parent)
        self.body.grid(row=2, column=0, sticky="nsew")
        self.body.rowconfigure(0, weight=1)
        self.body.columnconfigure(1, weight=1)
        self.sidebar = ttk.Frame(self.body, padding=(0, 0, 12, 0))
        self.sidebar.grid(row=0, column=0, sticky="nsw")
        ttk.Label(self.sidebar, text="Учебный проект", style="Status.TLabel").grid(sticky="w")
        ttk.Label(self.sidebar, text="Поручения").grid(sticky="w", pady=(14, 6))
        self.choices = [
            ttk.Radiobutton(self.sidebar, variable=self.selection, value=task, text=title)
            for task, title in (("A", "A · Учебное изменение"), ("D", "D · Независимый пример"))
        ]
        for button in self.choices:
            button.grid(sticky="w", pady=4)

        self.center = ttk.Frame(self.body)
        self.center.grid(row=0, column=1, sticky="nsew")
        self.center.columnconfigure(0, weight=1)
        self.center.rowconfigure(1, weight=1)
        ttk.Label(self.center, text="Общение с помощником", style="Status.TLabel").grid(row=0, column=0, sticky="w")
        conversation = ttk.Frame(self.center)
        conversation.grid(row=1, column=0, sticky="nsew", pady=(8, 8))
        self.transcript = _text_panel(tk, ttk, conversation, width=1)
        self.indicator = ttk.Label(self.center, textvariable=self.status, style="Status.TLabel", justify="left")
        self.indicator.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        self.send = ttk.Button(self.center, text="Отправить учебному помощнику", command=self.start, state="disabled")
        self.send.grid(row=3, column=0, sticky="w")
        self.send.bind("<Return>", self._enter_send)
        self.center.bind("<Configure>", self._wrap_indicator)

        self.details = ttk.Frame(self.body, padding=(12, 0, 0, 0))
        self.details.grid(row=0, column=2, sticky="nsew")
        self.details.columnconfigure(0, weight=1)
        self.details.rowconfigure(1, weight=1)
        ttk.Label(self.details, text="Статус · Файлы · Лимиты", style="Status.TLabel").grid(row=0, column=0, sticky="w")
        details_text = ttk.Frame(self.details)
        details_text.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        self.inspector = _text_panel(tk, ttk, details_text, width=28)

        self.selection.trace_add("write", self.selection_changed)
        self.body.bind("<Configure>", self._resize)
        self.render()
        if launcher is not None:
            self._start_description()

    def _wrap_indicator(self, event) -> None:
        self.indicator.configure(wraplength=max(1, event.width))

    def _resize(self, event) -> None:
        self.banner.configure(wraplength=max(1, event.width))
        # Requested widths follow the system font and theme, not a hard-coded DPI.
        wide = event.width >= self.sidebar.winfo_reqwidth() + self.details.winfo_reqwidth() + self.send.winfo_reqwidth()
        if wide != self._wide:
            self._wide = wide
            self._show_details = wide
            self._layout_details()

    def toggle_details(self) -> None:
        self._show_details = not self._show_details
        self._layout_details()

    def _layout_details(self) -> None:
        self.toggle.configure(text="Скрыть сведения" if self._show_details else "Показать сведения")
        if not self._show_details:
            self.details.grid_remove()
            self.center.grid()
        elif self._wide:
            self.center.grid()
            self.details.grid(column=2)
        else:
            # On narrow windows the inspector can be opened in place of the conversation.
            self.center.grid_remove()
            self.details.grid(column=1)

    def _start_description(self) -> None:
        try:
            Thread(target=self._describe, daemon=False).start()
        except RuntimeError:
            self._descriptions.put(None)
        self.parent.after(100, self.poll_description)

    def _describe(self) -> None:
        try:
            reply = self.launcher.describe() if self.launcher is not None else None
        except Exception:  # noqa: BLE001 - never expose internal worker diagnostics.
            reply = None
        self._descriptions.put(reply)

    def poll_description(self) -> None:
        try:
            previews = self._descriptions.get_nowait()
        except Empty:
            self.parent.after(100, self.poll_description)
            return
        self.preparing = False
        self.session.set_previews(previews)
        self.render()

    def selection_changed(self, *_args) -> None:
        self.session.select(self.selection.get())
        self.render()

    def _enter_send(self, _event) -> str:
        if self.send.focus_get() == self.send:
            self.start()
        return "break"

    def start(self) -> None:
        if self.launcher is None:
            return
        task = self.session.start()
        if task is None:
            return
        self.render()
        try:
            Thread(target=self._run, args=(task,), daemon=False).start()
        except RuntimeError:
            self._replies.put(None)
        self.parent.after(100, self.poll_reply)

    def _run(self, task: str) -> None:
        try:
            reply = self.launcher.run(task) if self.launcher is not None else None
        except Exception:  # noqa: BLE001 - worker crash is unknown, not a retry or a result.
            reply = None
        self._replies.put(reply)

    def poll_reply(self) -> None:
        try:
            reply = self._replies.get_nowait()
        except Empty:
            self.parent.after(100, self.poll_reply)
            return
        self.session.finish(reply)
        self.render()
        if self._close_after is not None:
            self._close_after()

    def defer_close(self, close: Callable[[], None]) -> bool:
        if not self.session.pending:
            return False
        self._close_after = close
        self.session.invalidate()
        self.render()
        return True

    def render(self) -> None:
        session = self.session
        self.status.set(session.status)
        self.send.configure(state="normal" if session.can_send else "disabled")
        for choice in self.choices:
            choice.configure(state="normal" if session.started is None else "disabled")
        preview = session.previews.get(session.selected)
        _replace_text(self.transcript, self._conversation(preview))
        budget = f"{preview.units} из {preview.limit} условных единиц" if preview is not None else "Не подтверждён"
        details = (f"СТАТУС\n{session.status}\n\n"
                   "ФАЙЛЫ\nФайлы пользователя не открыты. Только временные учебные данные.\n\n"
                   f"ЛИМИТЫ\n{budget}\nРеальных списаний: 0\n")
        if session.result is not None:
            details += f"\nПОПЫТКА\n{session.result.attempt}\nОтправок: {session.result.submissions}"
        _replace_text(self.inspector, details)

    def _conversation(self, preview: PracticePreview | None) -> str:
        session = self.session
        if preview is None:
            return "Получаю описание учебных поручений…" if self.preparing else _UNAVAILABLE
        task = preview.task
        request = (f"Вы · Поручение {task}-1\n{_TITLES[task]}.\n\n"
                   "Получатель: подставной помощник на этом компьютере.\n"
                   f"Данные: код задачи {task}, версия учебных данных, номер попытки {task}-1. "
                   "Личные файлы, ссылки и токены не передаются.\n"
                   f"Условный лимит: {preview.units} из {preview.limit} для задачи, проекта и периода.\n"
                   "Реальных списаний: 0.\n")
        if session.status == _NOT_RUN:
            return request + "\nЧерновик, не отправлено. Нажмите кнопку отправки, чтобы начать."
        if session.status == _RUNNING:
            return request + "\nЗапуск запрошен. Ожидаю локальный учебный ответ."
        if session.result is not None:
            return (request + "\nУчебный помощник · Ответ\n"
                    f"{session.result.sample}\n\n{_RECEIVED}.\n"
                    "Следующий шаг: независимая проверка результата. В этой пробе она не выполняется. "
                    "Для другой пробы откройте приложение заново.")
        suffix = "Закрываю после окончания локального процесса." if self._close_after else "Автоматического повтора нет."
        return request + f"\n{_UNKNOWN}. {suffix}\nДля другой пробы откройте приложение заново."
