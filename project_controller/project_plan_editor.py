"""Modal, definitions-only task form. Explicit save, no model or source scan."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from .plan_authoring import (
    PlanDraft,
    TaskDefinition,
    serialize_plan,
    validate_definition,
)
from .project_plan_view import PlanObservation, PlanViewError
from .task_plan import MAX_TASKS
from .workspace_store import Project

if TYPE_CHECKING:
    import tkinter

_UNKNOWN = " — неизвестно"
_COPY = ("Копия для нового планирования: прежние назначения, результаты и ревью не переносятся. "
         "Исходный файл остаётся неизменным. Неизменённые многострочные записи сохраняются "
         "точно; при правке поля каждая строка — отдельная запись.")


def _get(field: tkinter.Text) -> str:
    return field.get("1.0", "end-1c")


def _set(field: tkinter.Text, value: str) -> None:
    field.configure(state="normal")
    field.delete("1.0", "end")
    field.insert("1.0", value)
    field.edit_reset()


def _lines(field: tkinter.Text, original: tuple[str, ...]) -> tuple[str, ...]:
    raw = _get(field)
    # The source v1 may have embedded newlines inside individual values. Preserve
    # their exact boundaries if the visible text was left alone.
    return original if raw == "\n".join(original) else tuple(raw.split("\n")) if raw else ()


def _input_text(inputs: tuple[tuple[str, str | None], ...]) -> str:
    return "\n".join(key + (_UNKNOWN if value is None else "=" + value) for key, value in inputs)


def _inputs(field: tkinter.Text, original: tuple[tuple[str, str | None], ...]) -> tuple[tuple[str, str | None], ...]:
    raw = _get(field)
    if raw == _input_text(original):
        return original
    values: list[tuple[str, str | None]] = []
    for line in raw.split("\n") if raw else ():
        if "=" in line:
            key, value = line.split("=", 1)
            values.append((key, value))
        elif line.endswith(_UNKNOWN):
            values.append((line.removesuffix(_UNKNOWN), None))
        elif line:
            values.append((line, None))
        else:
            raise PlanViewError("Входные данные: удалите пустые строки.")
    return tuple(values)


def _textbox(tk, ttk, parent, label: str, row: int, height: int) -> tkinter.Text:
    ttk.Label(parent, text=label, justify="left").grid(row=row, column=0, sticky="w", pady=(6, 2))
    frame = ttk.Frame(parent)
    frame.grid(row=row + 1, column=0, sticky="nsew")
    parent.rowconfigure(row + 1, weight=1)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    field = tk.Text(frame, wrap="word", font="TkDefaultFont", width=36, height=height,
                    padx=5, pady=4, exportselection=False, undo=True)
    scroll = ttk.Scrollbar(frame, orient="vertical", command=field.yview)
    field.configure(yscrollcommand=scroll.set)
    field.grid(row=0, column=0, sticky="nsew")
    scroll.grid(row=0, column=1, sticky="ns")
    field.bind("<Tab>", lambda event: _focus(event, True))
    field.bind("<Shift-Tab>", lambda event: _focus(event, False))
    return field


def _focus(event, forward: bool) -> str:
    widget = event.widget.tk_focusNext() if forward else event.widget.tk_focusPrev()
    widget.focus_set()
    return "break"


class PlanEditor:
    def __init__(self, tk, ttk, root: tkinter.Tk, project: Project, draft: PlanDraft, *,
                 source: PlanObservation | None,
                 submit: Callable[[PlanEditor, PlanDraft, str, Callable[[], None] | None], None],
                 closed: Callable[[PlanEditor, bool], None]) -> None:
        self.project, self.source, self.baseline = project, source, draft
        self.submit, self.closed = submit, closed
        self.tasks = list(draft.tasks)
        self.current: str | None = None
        self.dependency_ids: tuple[str, ...] = ()
        self._next = 1
        self._used_ids = {task.id for task in self.tasks}
        self.saving = False
        self.window = tk.Toplevel(root)
        self.window.title("Редактировать копию плана" if source else "Создать план проекта")
        self.window.transient(root)
        self.window.protocol("WM_DELETE_WINDOW", self.request_close)
        self.logical_project = tk.StringVar(value=draft.logical_project)
        self.role = tk.StringVar(value="engineer")
        self.status = tk.StringVar(value="Добавьте задачу и заполните цель и критерии." if not self.tasks else "Измените определения задач.")
        self._build(tk, ttk)
        self._show(self.tasks[0].id if self.tasks else None)
        self.window.grab_set()

    def _build(self, tk, ttk) -> None:
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(0, weight=1)
        body = ttk.Frame(self.window, padding=12)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(2, weight=1)
        banner = ttk.Label(body, text=(f"Папка проекта: {self.project.path}\n" + (_COPY if self.source else
                          "Новый план создаётся вручную. Модель не запускается. Не вводите секреты.")), justify="left")
        banner.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        heading = ttk.Frame(body)
        heading.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        heading.columnconfigure(1, weight=1)
        ttk.Label(heading, text="ID плана (латиница, цифры)").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.project_entry = ttk.Entry(heading, textvariable=self.logical_project)
        self.project_entry.grid(row=0, column=1, sticky="ew")
        self._build_task_list(ttk, body)
        self._build_fields(tk, ttk, body)
        footer = ttk.Frame(body)
        footer.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        footer.columnconfigure(0, weight=1)
        status = ttk.Label(footer, textvariable=self.status, justify="left")
        status.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 5))
        self.save_button = ttk.Button(footer, text="Сохранить новый файл…", command=self.save)
        self.save_button.grid(row=1, column=0, sticky="w")
        self.cancel_button = ttk.Button(footer, text="Закрыть", command=self.request_close)
        self.cancel_button.grid(row=1, column=1, sticky="e")
        body.bind("<Configure>", lambda event: self._wrap(event.width, banner, status))

    @staticmethod
    def _wrap(width: int, *labels) -> None:
        for label in labels:
            label.configure(wraplength=max(1, width - 16))

    def _build_task_list(self, ttk, body) -> None:
        sidebar = ttk.Frame(body, padding=(0, 0, 8, 0))
        sidebar.grid(row=2, column=0, sticky="nsew")
        sidebar.columnconfigure(0, weight=1)
        sidebar.rowconfigure(1, weight=1)
        ttk.Label(sidebar, text="Задачи плана").grid(row=0, column=0, sticky="w")
        rows = ttk.Frame(sidebar)
        rows.grid(row=1, column=0, sticky="nsew", pady=(4, 6))
        rows.columnconfigure(0, weight=1)
        rows.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(rows, show="tree", selectmode="browse", height=8)
        self.tree.column("#0", width=145, stretch=True)
        scroll = ttk.Scrollbar(rows, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self.task_selected)
        self.add_button = ttk.Button(sidebar, text="Добавить задачу", command=self.add_task)
        self.add_button.grid(row=2, column=0, sticky="ew")
        self.delete_button = ttk.Button(sidebar, text="Удалить задачу", command=self.delete_task)
        self.delete_button.grid(row=3, column=0, sticky="ew", pady=(4, 0))

    def _build_fields(self, tk, ttk, body) -> None:
        notebook = ttk.Notebook(body)
        notebook.grid(row=2, column=1, sticky="nsew")
        main, links, advanced = (ttk.Frame(notebook, padding=8) for _ in range(3))
        for tab, title in ((main, "Цель и критерии"), (links, "Связи и область"), (advanced, "Входные данные")):
            tab.columnconfigure(0, weight=1)
            notebook.add(tab, text=title)
        self.task_title = ttk.Label(main, text="Выберите задачу")
        self.task_title.grid(row=0, column=0, sticky="w")
        self.goal = _textbox(tk, ttk, main, "Цель задачи", 1, 4)
        ttk.Label(main, text="Роль (engineer — разработка, qa — проверка)").grid(row=3, column=0, sticky="w", pady=(6, 2))
        self.role_box = ttk.Combobox(main, textvariable=self.role, values=("engineer", "qa"), width=15)
        self.role_box.grid(row=4, column=0, sticky="ew")
        self.criteria = _textbox(tk, ttk, main, "Критерии · по одному на строку (обязательны)", 5, 5)
        self._build_dependencies(tk, ttk, links)
        self.scope = _textbox(tk, ttk, links, "Область задачи · по одной записи на строку", 2, 3)
        self.constraints = _textbox(tk, ttk, links, "Ограничения · по одному на строку", 4, 3)
        self.inputs = _textbox(tk, ttk, advanced, "Ключ=версия или только ключ, если версия неизвестна", 0, 8)
        ttk.Label(advanced, text="Входы — заявленные версии, не доказательства. Ссылки не открываются. "
                  "Неизменённые многострочные записи копии сохраняются точно; при правке поля каждая строка — отдельная запись.",
                  justify="left", wraplength=300).grid(row=2, column=0, sticky="ew", pady=(4, 0))
        self.fields = (self.goal, self.criteria, self.scope, self.constraints, self.inputs, self.role_box, self.dependencies)

    def _build_dependencies(self, tk, ttk, links) -> None:
        ttk.Label(links, text="Зависит от задач · выберите нужные (Ctrl/Shift)").grid(row=0, column=0, sticky="w")
        frame = ttk.Frame(links)
        frame.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
        links.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.dependencies = tk.Listbox(frame, height=4, width=30, selectmode="extended", exportselection=False)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.dependencies.yview)
        self.dependencies.configure(yscrollcommand=scroll.set)
        self.dependencies.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

    def _selected(self) -> TaskDefinition | None:
        return next((task for task in self.tasks if task.id == self.current), None)

    def _chosen_dependencies(self, original: tuple[str, ...]) -> tuple[str, ...]:
        chosen = tuple(self.dependency_ids[index] for index in self.dependencies.curselection())
        return original if set(chosen) == set(original) else chosen

    def _form(self, task: TaskDefinition) -> TaskDefinition:
        return TaskDefinition(task.id, _get(self.goal), self.role.get(), _lines(self.criteria, task.criteria),
                              _lines(self.scope, task.scope), _lines(self.constraints, task.constraints),
                              self._chosen_dependencies(task.depends_on), _inputs(self.inputs, task.inputs))

    def _commit(self) -> None:
        task = self._selected()
        if task is None:
            return
        value = self._form(task)
        validate_definition(value)
        self.tasks[self.tasks.index(task)] = value
        self.tree.item(value.id, text=self._item_text(value))

    @staticmethod
    def _item_text(task: TaskDefinition) -> str:
        return f"{task.id} · " + (" ".join(task.goal.split())[:55] or "Новая задача")

    def _show(self, selected: str | None) -> None:
        self.current = selected
        task = self._selected()
        self.tree.delete(*self.tree.get_children())
        for item in self.tasks:
            self.tree.insert("", "end", iid=item.id, text=self._item_text(item))
        self.tree.selection_set(selected or ())
        self.task_title.configure(text=f"Задача {selected}" if selected else "Добавьте задачу слева")
        self.role.set(task.role if task else "engineer")
        for field, value in ((self.goal, task.goal if task else ""),
                             (self.criteria, "\n".join(task.criteria) if task else ""),
                             (self.scope, "\n".join(task.scope) if task else ""),
                             (self.constraints, "\n".join(task.constraints) if task else ""),
                             (self.inputs, _input_text(task.inputs) if task else "")):
            _set(field, value)
        self.dependencies.configure(state="normal")
        self.dependencies.delete(0, "end")
        choices = [item for item in self.tasks if item.id != selected]
        self.dependency_ids = tuple(item.id for item in choices)
        for index, item in enumerate(choices):
            self.dependencies.insert("end", self._item_text(item))
            if task and item.id in task.depends_on:
                self.dependencies.selection_set(index)
        self._states()

    def _states(self) -> None:
        ready = not self.saving
        for widget in self.fields:
            widget.configure(state="normal" if ready and self.current is not None else "disabled")
        self.project_entry.configure(state="normal" if ready else "disabled")
        self.add_button.configure(state="normal" if ready and len(self.tasks) < MAX_TASKS else "disabled")
        self.delete_button.configure(state="normal" if ready and self.current is not None else "disabled")
        self.save_button.configure(state="normal" if ready else "disabled")
        self.cancel_button.configure(state="normal" if ready else "disabled")

    def _commit_or_message(self) -> bool:
        try:
            self._commit()
        except PlanViewError as error:
            self.status.set(str(error))
            return False
        return True

    def task_selected(self, _event=None) -> None:
        selected = self.tree.selection()
        if not selected or selected[0] == self.current:
            return
        if self.saving or not self._commit_or_message():
            self.tree.selection_set(self.current or ())
            return
        self._show(selected[0])
        self.status.set("Поля задачи сохранены в редакторе, но файл ещё не записан.")

    def add_task(self) -> None:
        if self.saving or len(self.tasks) >= MAX_TASKS or not self._commit_or_message():
            return
        while f"T{self._next}" in self._used_ids:
            self._next += 1
        key = f"T{self._next}"
        self._next += 1
        self._used_ids.add(key)
        self.tasks.append(TaskDefinition(key, "", "engineer", ()))
        self._show(key)
        self.status.set("Укажите цель и хотя бы один критерий. ID задачи сохраняется.")
        self.goal.focus_set()

    def confirm_delete(self) -> bool:
        from tkinter import messagebox
        return messagebox.askyesno("Удалить задачу из черновика?", "Задача и её несохранённые поля будут удалены из копии. Файлы не изменяются.", parent=self.window)

    def delete_task(self) -> None:
        task = self._selected()
        if self.saving or task is None:
            return
        references = [other.id for other in self.tasks if task.id in other.depends_on]
        if references:
            self.status.set("Сначала удалите зависимость от этой задачи в: " + ", ".join(references))
        elif self.confirm_delete():
            self.tasks.remove(task)
            self._show(self.tasks[0].id if self.tasks else None)
            self.status.set("Задача удалена из черновика. Файл не изменён.")

    def _dirty(self) -> bool:
        task = self._selected()
        if PlanDraft(self.logical_project.get(), tuple(self.tasks)) != self.baseline:
            return True
        try:
            return task is not None and self._form(task) != task
        except PlanViewError:
            return True

    def choose_path(self) -> str:
        from tkinter import filedialog
        value = filedialog.asksaveasfilename(parent=self.window, initialdir=self.project.path,
                                            title="Выберите новое имя плана в папке проекта",
                                            defaultextension=".json", filetypes=(("План JSON", "*.json"),),
                                            confirmoverwrite=False)
        return value if isinstance(value, str) else ""

    def save(self, *, after: Callable[[], None] | None = None) -> None:
        if self.saving or not self._commit_or_message():
            return
        draft = PlanDraft(self.logical_project.get(), tuple(self.tasks))
        try:
            serialize_plan(draft)
        except PlanViewError as error:
            self.status.set(str(error))
            return
        self.saving = True
        self._states()
        try:
            path = self.choose_path()
        except Exception:  # noqa: BLE001 - picker failure retains the complete form.
            self.failed("Не удалось выбрать имя файла.")
            return
        if not path:
            self.failed("Сохранение отменено. Черновик остался в редакторе.")
            return
        self.status.set("Сохраняю новый файл и проверяю снимок…")
        self.submit(self, draft, path, after)

    def failed(self, message: str) -> None:
        self.saving = False
        self.status.set(message)
        self._states()

    def decide_close(self) -> bool | None:
        from tkinter import messagebox
        return messagebox.askyesnocancel("Несохранённый план", "Да — сохранить новый файл. Нет — отбросить черновик. Отмена — остаться в редакторе.", parent=self.window)

    def request_close(self, after: Callable[[], None] | None = None) -> None:
        if self.saving:
            self.status.set("Дождитесь окончания сохранения перед закрытием.")
            return
        choice = self.decide_close() if self._dirty() else False
        if choice is True:
            self.save(after=after)
        elif choice is False:
            self.finished(after)

    def finished(self, after: Callable[[], None] | None = None, *, saved: bool = False) -> None:
        self.window.grab_release()
        self.window.destroy()
        self.closed(self, saved)
        if after is not None:
            after()
