"""Local visual editor for declared dependency graphs, without execution controls."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import CancelledError
from functools import partial
from pathlib import Path
from threading import Event
from typing import TypeVar

from .automation_draft import MAX_DRAFT_BYTES, AutomationError, AutomationNode
from .automation_editor import EditorDraft, EditorPreview
from .automation_simulation import SimulationRow
from .workspace_presentation import scroll_surface
from .workspace_store import Project, WorkspaceError

_T = TypeVar("_T")
_STATES = {"hypothetical_only": "Условный шаг", "blocked": "Ожидает", "skipped_condition": "Пропущен"}
_COLORS = {"hypothetical_only": "#d8eaf8", "blocked": "#f8e6c6", "skipped_condition": "#e4e6e9"}
_REASONS = {
    "renderer_not_connected": "Рендерер не подключён",
    "not_implemented": "Операция пока не реализована",
    "unsupported_operation_version": "Версия операции не поддерживается",
    "input_version_unknown": "Версия материала неизвестна",
    "task_input_version_unknown": "Версия входа задачи неизвестна",
    "material_rights_unconfirmed": "Права на материал не подтверждены",
    "expected_output_not_observed": "Ожидаемый выход не наблюдался",
    "dependency_not_simulated": "Предшественник не имеет условного шага",
    "condition_unknown": "Условие неизвестно",
    "condition_false": "Условие ложно",
}


def _text(field, value: str) -> None:
    field.configure(state="normal")
    field.delete("1.0", "end")
    field.insert("1.0", value)
    field.configure(state="disabled")


def _focus_next(event, *, forward: bool) -> str:
    target = event.widget.tk_focusNext() if forward else event.widget.tk_focusPrev()
    target.focus_set()
    return "break"


def _text_tab_order(widget) -> None:
    widget.bind("<Tab>", partial(_focus_next, forward=True))
    widget.bind("<Shift-Tab>", partial(_focus_next, forward=False))


def _worker_call(work: Callable[[Event], _T], token: Event) -> _T | None:
    try:
        return work(token)
    except CancelledError:
        return None
    except AutomationError as error:
        raise WorkspaceError(str(error)) from error
    except OSError as error:
        raise WorkspaceError("Файл недоступен или новое имя уже занято.") from error


def _details(node: AutomationNode, row: SimulationRow) -> str:
    operation = node.operation
    task = operation.task
    condition = (
        "Не задано"
        if row.condition_name is None
        else (
            row.condition_name
            + ": "
            + ("неизвестно" if row.condition_value is None else "истина" if row.condition_value else "ложь")
        )
    )
    lines = [
        f"{task.id} · {task.goal}",
        f"Операция: {operation.operation}/v{operation.version} · роль: {task.role}",
        f"Состояние: {_STATES[row.state]}",
        "Предшественники: " + (", ".join(task.depends_on) or "нет"),
        "Условие: " + condition,
        f"Повторы: {row.repeats}; интервал: {row.interval_seconds if row.interval_seconds is not None else 'не задан'} с (объявление)",
        "Цена неизвестна. Фактические входы не наблюдались. Фактический результат отсутствует.",
        "Полномочия и наличие исполнителя не подтверждены этой симуляцией.",
        f"Объявленные ограничения: срок {operation.deadline_seconds if operation.deadline_seconds is not None else 'не задан'} с; "
        f"память {operation.memory_limit_bytes if operation.memory_limit_bytes is not None else 'не задана'} байт.",
    ]
    if row.blockers:
        lines.extend("Причина: " + _REASONS.get(reason, reason) for reason in row.blockers)
    for key in row.blocked_by:
        lines.append("Ожидает предшественника: " + key)
    for path in row.expected_inputs:
        lines.append("Ожидаемый, но не наблюдавшийся вход: " + path)
    for material in operation.materials:
        version = "объявлена" if material.sha256 is not None and material.size_bytes is not None else "неизвестна"
        lines.append(f"Вход: {material.path} ({material.format}); версия {version}; права: {material.rights}")
    lines.append(
        f"Ожидаемый выход: {operation.output.path} ({operation.output.format}), до {operation.output.max_bytes} байт"
    )
    lines.append("Критерии приёмки:\n" + "\n".join(task.criteria))
    return "\n".join(lines)


def draw_graph(canvas, preview: EditorPreview) -> None:
    canvas.delete("all")
    positions = {node.task_id: (20 + 190 * node.level, 20 + 86 * node.slot) for node in preview.nodes}
    for node in preview.nodes:
        x, y = positions[node.task_id]
        for parent in node.depends_on:
            px, py = positions[parent]
            middle = px + 158
            canvas.create_line(
                px + 145, py + 30, middle, py + 30, middle, y + 30, x, y + 30, arrow="last", fill="#465b70", width=2
            )
    states = {row.task_id: row.state for row in preview.report.rows}
    for node in preview.nodes:
        x, y = positions[node.task_id]
        state = states[node.task_id]
        canvas.create_rectangle(x, y, x + 145, y + 60, fill=_COLORS[state], outline="#465b70")
        canvas.create_text(x + 72, y + 17, text=node.task_id, width=138, fill="#202936")
        canvas.create_text(x + 72, y + 44, text=_STATES[state], width=138, fill="#202936")
    width = max((x + 165 for x, _ in positions.values()), default=1)
    height = max((y + 80 for _, y in positions.values()), default=1)
    canvas.configure(scrollregion=(0, 0, width, height))


class AutomationEditorWindow:
    """One selected project and immutable scope per opened draft, with cancellable preview."""

    def __init__(
        self,
        tk,
        ttk,
        root,
        project: Project,
        workspace: Path,
        *,
        start: Callable[..., None],
        current: Callable[[], bool],
        changed: Callable[[], None],
        closed: Callable[[], None],
        ready: Callable[[], bool] = lambda: True,
        choose_import: Callable[[], str] | None = None,
        discard: Callable[[], bool] | None = None,
    ):
        self.project, self.workspace = project, workspace
        self.start, self.current, self.changed, self.closed, self.ready = start, current, changed, closed, ready
        self.choose_import = choose_import or self._choose_import
        self.discard = discard or self._discard
        self.editor: EditorDraft | None = None
        self.preview_result: EditorPreview | None = None
        self.pending: Event | None = None
        self._closed = False
        self.window = tk.Toplevel(root)
        self.window.title("Визуальная схема · " + Path(project.path).name)
        self.window.transient(root)
        self.window.geometry("980x690")
        self.window.protocol("WM_DELETE_WINDOW", self.request_close)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(0, weight=1)
        self.open_name, self.new_name, self.parents = (tk.StringVar(master=self.window) for _ in range(3))
        self.status = tk.StringVar(master=self.window, value="Сначала выберите область и черновик.")
        frame, body, _ = scroll_surface(tk, ttk, self.window)
        frame.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        self._build_selection(tk, ttk, body)
        self._build_graph(tk, ttk, body)
        self._build_actions(tk, ttk, body)
        self.refresh()
        self.scope.focus_set()

    def _build_selection(self, tk, ttk, body) -> None:
        frame = ttk.Frame(body, padding=8)
        frame.grid(row=0, column=0, sticky="ew")
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text=f"Проект: {self.project.path}\nID: {self.project.id}", wraplength=800).grid(
            row=0, column=0, columnspan=3, sticky="w"
        )
        ttk.Label(frame, text="Только симуляция — не запуск, не допуск и не фактический результат.").grid(
            row=1, column=0, columnspan=3, sticky="w"
        )
        ttk.Label(
            frame,
            text="Разрешённые относительные метки файлов (по одной на строку).\n"
            "Укажите самостоятельно, не из открываемого черновика.",
            justify="left",
        ).grid(row=2, column=0, columnspan=3, sticky="w")
        self.scope = tk.Text(frame, height=3, width=58, wrap="none", takefocus=True)
        self.scope.grid(row=3, column=0, columnspan=3, sticky="ew")
        _text_tab_order(self.scope)
        ttk.Label(frame, text="Имя сохранённого черновика").grid(row=4, column=0, sticky="w")
        self.name_entry = ttk.Entry(frame, textvariable=self.open_name)
        self.name_entry.grid(row=4, column=1, sticky="ew")
        self.open_button = ttk.Button(frame, text="Открыть", command=self.open_private)
        self.open_button.grid(row=4, column=2, sticky="ew")
        self.import_button = ttk.Button(frame, text="Импортировать описание из файла проекта", command=self.import_file)
        self.import_button.grid(row=5, column=0, columnspan=2, sticky="w", pady=3)
        self.reset_button = ttk.Button(frame, text="Другой черновик", command=self.reset)
        self.reset_button.grid(row=5, column=2, sticky="ew")

    def _build_graph(self, tk, ttk, body) -> None:
        frame = ttk.Frame(body, padding=8)
        frame.grid(row=1, column=0, sticky="ew")
        frame.columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(frame, width=820, height=210, background="white", takefocus=False)
        self.canvas.grid(row=0, column=0, sticky="ew")
        vertical = ttk.Scrollbar(frame, orient="vertical", command=self.canvas.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=self.canvas.xview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        ttk.Label(frame, text="Список задач в порядке зависимостей (стрелки клавиатуры — выбор; детали ниже)").grid(
            row=2, column=0, sticky="w"
        )
        self.tree = ttk.Treeview(frame, columns=("state", "parents", "repeat"), selectmode="browse", height=5)
        for column, title, width in (
            ("#0", "Задача", 110),
            ("state", "Состояние", 145),
            ("parents", "Предшественники", 220),
            ("repeat", "Повторы", 75),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=3, column=0, sticky="ew")
        scroll.grid(row=3, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self.select_node)

    def _build_actions(self, tk, ttk, body) -> None:
        frame = ttk.Frame(body, padding=8)
        frame.grid(row=2, column=0, sticky="ew")
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text="Предшественники (ID через запятую)").grid(row=0, column=0, sticky="w")
        self.parent_entry = ttk.Entry(frame, textvariable=self.parents)
        self.parent_entry.grid(row=0, column=1, sticky="ew")
        self.parent_entry.bind("<Return>", self.apply_keyboard)
        self.apply_button = ttk.Button(frame, text="Применить связи", command=self.apply_dependencies)
        self.apply_button.grid(row=0, column=2, sticky="ew")
        self.details = tk.Text(frame, height=8, width=70, wrap="word", state="disabled", takefocus=True)
        self.details.grid(row=1, column=0, columnspan=3, sticky="ew", pady=4)
        _text_tab_order(self.details)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=scroll.set)
        scroll.grid(row=1, column=3, sticky="ns")
        self.preview_button = ttk.Button(frame, text="Симуляция / повторить", command=self.run_preview)
        self.preview_button.grid(row=2, column=0, sticky="ew")
        self.cancel_button = ttk.Button(frame, text="Остановить", command=self.cancel)
        self.cancel_button.grid(row=2, column=2, sticky="ew")
        ttk.Label(frame, text="Новое имя (без замены исходного)").grid(row=3, column=0, sticky="w")
        self.new_entry = ttk.Entry(frame, textvariable=self.new_name)
        self.new_entry.grid(row=3, column=1, sticky="ew")
        self.save_button = ttk.Button(frame, text="Сохранить копию", command=self.save_copy)
        self.save_button.grid(row=3, column=2, sticky="ew")
        ttk.Label(frame, textvariable=self.status, wraplength=800, justify="left").grid(
            row=4, column=0, columnspan=3, sticky="ew", pady=6
        )

    def _choose_import(self) -> str:
        from tkinter import filedialog

        path = filedialog.askopenfilename(
            parent=self.window,
            initialdir=self.project.path,
            title="Выберите JSON-описание внутри проекта",
            filetypes=(("JSON", "*.json"),),
        )
        return path if isinstance(path, str) else ""

    def _discard(self) -> bool:
        from tkinter import messagebox

        return messagebox.askyesno(
            "Несохранённые связи", "Отбросить несохранённые правки? Исходный файл не изменится.", parent=self.window
        )

    def _live(self) -> bool:
        return not self._closed and self.current()

    def _idle(self) -> bool:
        return self._live() and self.pending is None and self.ready()

    def refresh(self) -> None:
        if self._closed:
            return
        idle = self._idle()
        opened = self.editor is not None
        editing = idle and opened and self.preview_result is not None and bool(self.tree.selection())
        for control in (self.scope, self.name_entry, self.open_button, self.import_button):
            control.configure(state="normal" if idle and not opened else "disabled")
        for control in (self.preview_button, self.reset_button, self.new_entry, self.save_button):
            control.configure(state="normal" if idle and opened else "disabled")
        for control in (self.parent_entry, self.apply_button):
            control.configure(state="normal" if editing else "disabled")
        self.cancel_button.configure(state="normal" if self.pending is not None else "disabled")

    def focus(self) -> None:
        if self._live():
            self.window.lift()
            (self.tree if self.editor is not None else self.scope).focus_set()

    def _scope(self) -> tuple[str, ...]:
        raw = self.scope.get("1.0", "end-1c")
        if not raw or len(raw) > MAX_DRAFT_BYTES or len(raw.encode("utf-8")) > MAX_DRAFT_BYTES:
            raise AutomationError("Укажите независимый ограниченный список меток.")
        return tuple(raw.splitlines())

    def _take_job(self, token: Event) -> bool:
        if self.pending is token and self._live():
            self.pending = None
            return True
        return False

    def _cancelled_preview(self) -> None:
        self._clear_preview()
        self.status.set("Симуляция остановлена, условные шаги не сохранены. Можно повторить.")

    def _finished(self, token: Event, complete: Callable[[_T], None], preview: bool, value: _T | None) -> None:
        if self._take_job(token):
            if preview and token.is_set():
                self._cancelled_preview()
            elif value is None:
                self.status.set("Отменено до сохранения. Исходный черновик сохранён.")
            else:
                # A confirmed postpublication save must not disappear on a late cancel.
                complete(value)
            self.refresh()
        self.changed()

    def _failed(self, token: Event, reason: str) -> None:
        if self._take_job(token):
            # The old display cannot prove that the source is still current.
            self._clear_preview()
            self.status.set("Не удалось подтвердить операцию. " + reason)
            self.refresh()
        self.changed()

    def _job(self, work: Callable[[Event], _T], complete: Callable[[_T], None], *, preview: bool = True) -> None:
        if not self._idle():
            return
        token = Event()
        self.pending = token
        self.status.set("Проверяю локальный черновик…")
        self.refresh()
        self.start(
            partial(_worker_call, work, token),
            partial(self._finished, token, complete, preview),
            failure=partial(self._failed, token),
        )

    def _open(self, *, name: str | None = None, path: str | None = None) -> None:
        if not self._idle() or self.editor is not None:
            return
        try:
            allowed = self._scope()
        except (AutomationError, UnicodeError) as error:
            self.status.set(str(error))
            return

        def work(cancel: Event) -> tuple[EditorDraft, EditorPreview]:
            if cancel.is_set():
                raise CancelledError
            editor = (
                EditorDraft.open(self.project, self.workspace, allowed, name)
                if name is not None
                else EditorDraft.import_file(self.project, self.workspace, allowed, path or "")
            )
            return editor, editor.preview(cancel)

        self._job(work, self._adopt)

    def open_private(self) -> None:
        self._open(name=self.open_name.get())

    def import_file(self) -> None:
        if self._idle() and self.editor is None:
            try:
                path = self.choose_import()
            except (OSError, RuntimeError):
                self.status.set("Не удалось открыть выбор файла.")
                return
            if path:
                self._open(path=path)

    def _clear_preview(self) -> None:
        self.preview_result = None
        self.canvas.delete("all")
        self.tree.delete(*self.tree.get_children())
        self.parents.set("")
        _text(self.details, "Нет текущей симуляции. Повторите проверку черновика.")

    def _adopt(self, value: tuple[EditorDraft, EditorPreview]) -> None:
        editor, preview = value
        if preview.report.status == "cancelled":
            self._cancelled_preview()
            return
        selected = self.tree.selection()
        self.editor, self.preview_result = editor, preview
        self.open_name.set(editor.draft.name)
        self.tree.delete(*self.tree.get_children())
        nodes = {node.task_id: node for node in preview.nodes}
        for row in preview.report.rows:
            self.tree.insert(
                "",
                "end",
                iid=row.task_id,
                text=row.task_id,
                values=(_STATES[row.state], ", ".join(nodes[row.task_id].depends_on), row.repeats),
            )
        draw_graph(self.canvas, preview)
        if preview.nodes:
            key = selected[0] if selected and selected[0] in nodes else preview.nodes[0].task_id
            self.tree.selection_set(key)
            self.tree.focus(key)
            self.select_node()
        source = (
            "Первое наблюдение, не ранее закреплённая версия."
            if preview.source_pin_status == "observed_only"
            else "Источник совпадает с закреплёнными байтами."
        )
        self.status.set(
            f"Черновик {editor.draft.name}: {len(preview.report.steps)} условных шагов. "
            "Ничего не выполнено. Источник повторно сверен. " + source
        )

    def select_node(self, _event=None) -> None:
        selection = self.tree.selection()
        if self.editor is None or self.preview_result is None or not selection:
            self.parents.set("")
            _text(self.details, "Выберите задачу.")
        else:
            key = selection[0]
            node = next((item for item in self.editor.draft.nodes if item.operation.task.id == key), None)
            row = next((item for item in self.preview_result.report.rows if item.task_id == key), None)
            if node is not None and row is not None:
                self.parents.set(", ".join(node.operation.task.depends_on))
                _text(self.details, _details(node, row))
        self.refresh()

    def _preview(self, editor: EditorDraft) -> None:
        self._job(lambda token: (editor, editor.preview(token)), self._adopt)

    def run_preview(self) -> None:
        if self.editor is not None:
            self._preview(self.editor)

    def apply_keyboard(self, _event=None) -> str:
        self.apply_dependencies()
        return "break"

    def apply_dependencies(self) -> None:
        selected = self.tree.selection()
        if not self._idle() or self.editor is None or self.preview_result is None or not selected:
            return
        raw = self.parents.get()
        try:
            if len(raw) > 4096:
                raise AutomationError("Слишком длинный список предшественников.")
            parents = tuple(part.strip() for part in raw.split(",")) if raw.strip() else ()
            amended = self.editor.edit_dependencies(selected[0], parents)
        except AutomationError as error:
            self.status.set("Изменение не принято. " + str(error))
            return
        self._preview(amended)

    def save_copy(self) -> None:
        if self.editor is not None:
            editor, name = self.editor, self.new_name.get()
            self._job(lambda token: editor.save_as(name, cancel=token), self._saved, preview=False)

    def _saved(self, editor: EditorDraft) -> None:
        self.editor = editor
        self.open_name.set(editor.draft.name)
        self.new_name.set("")
        self._clear_preview()
        self.status.set(f"Копия {editor.draft.name} сохранена. Исходный файл не изменён. Повторите симуляцию.")

    def cancel(self) -> None:
        if self.pending is not None:
            self.pending.set()
            self.status.set("Отмена запрошена; ожидаю подтверждения окончания локальной операции.")

    def can_leave(self) -> bool:
        if self.pending is not None:
            self.cancel()
            return False
        return self.editor is None or self.editor.draft == self.editor.source.draft or self.discard()

    def reset(self) -> None:
        if self._idle() and self.can_leave():
            self.editor = None
            self._clear_preview()
            self.open_name.set("")
            self.new_name.set("")
            self.status.set("Выберите область и другой черновик.")
            self.refresh()

    def request_close(self) -> None:
        if self.can_leave():
            self.invalidate()

    def invalidate(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.pending is not None:
            self.pending.set()
            self.pending = None
        self.window.destroy()
        self.closed()
