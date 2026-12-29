"""Modal, definitions-only task form. Explicit save, no model or source scan."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from .plan_authoring import (
    PlanDraft,
    TaskDefinition,
    configure_manual_review_options,
    declare_ci_requirements,
    serialize_plan,
    validate_definition,
)
from .project_plan_view import PlanObservation, PlanViewError
from .project_quality_authoring import (
    QualityAuthoringPreview,
    apply_quality_authoring,
    preview_quality_authoring,
    quality_authoring_text,
    validate_quality_authoring_target,
)
from .python_compilation import current_compiler_target
from .task_plan import MANUAL_CRITERIA_REVIEW, MANUAL_REPAIR_LIMIT, MAX_TASKS
from .workspace_presentation import hint_button, scroll_surface
from .workspace_store import Project

if TYPE_CHECKING:
    import tkinter

_UNKNOWN = " — неизвестно"
_MANUAL_LIMIT_UNSET = "Не задан"
_CRITERIA_DEFAULT = "Обычное ревью"
_CRITERIA_ALL = "Требовать отметки всех критериев"
_FormContext = tuple[int, str, tuple[TaskDefinition, ...], TaskDefinition]
_COPY = ("Копия для нового планирования: прежние назначения, результаты и ревью не переносятся. "
         "Исходный файл остаётся неизменным. Неизменённые многострочные записи сохраняются "
         "точно; при правке поля каждая строка — отдельная запись.")


@dataclass(frozen=True)
class _CIPreview:
    context: _FormContext
    values: tuple[str, str, tuple[str, ...]]
    amended: TaskDefinition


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


def _current_manual_review_options(task: TaskDefinition) -> tuple[int | None, bool]:
    validate_definition(task)
    inputs = dict(task.inputs)
    limit = inputs.get(MANUAL_REPAIR_LIMIT)
    if MANUAL_REPAIR_LIMIT in inputs and (not isinstance(limit, str) or len(limit) != 1 or limit not in "012345678"):
        raise PlanViewError("Исправьте или удалите некорректный manual_repair_limit_v1 в поле входных данных.")
    if MANUAL_CRITERIA_REVIEW in inputs and inputs[MANUAL_CRITERIA_REVIEW] != "all":
        raise PlanViewError("Исправьте или удалите некорректный manual_criteria_review_v1 в поле входных данных.")
    return int(limit) if isinstance(limit, str) else None, inputs.get(MANUAL_CRITERIA_REVIEW) == "all"


def _field_label(tk, ttk, parent, label: str, explanation: str, row: int) -> None:
    heading = ttk.Frame(parent)
    heading.grid(row=row, column=0, sticky="ew", pady=(6, 2))
    ttk.Label(heading, text=label, justify="left").grid(row=0, column=0, sticky="w")
    hint_button(tk, ttk, heading, parent.winfo_toplevel(), label, explanation).grid(row=0, column=1, padx=4)


def _textbox(tk, ttk, parent, label: str, row: int, height: int, explanation: str) -> tkinter.Text:
    _field_label(tk, ttk, parent, label, explanation, row)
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
                 closed: Callable[[PlanEditor, bool], None], start: Callable[..., None],
                 context: Callable[[PlanEditor], int | None], changed: Callable[[], None]) -> None:
        self.project, self.source, self.baseline = project, source, draft
        self.submit, self.closed = submit, closed
        self.start, self.context, self.changed = start, context, changed
        self.tasks = list(draft.tasks)
        self.current: str | None = None
        self.dependency_ids: tuple[str, ...] = ()
        self._next = 1
        self._used_ids = {task.id for task in self.tasks}
        self.saving = False
        self.quality_busy = False
        self.quality_preview: QualityAuthoringPreview | None = None
        self._quality_selection: _FormContext | None = None
        self.ci_preview: _CIPreview | None = None
        self._closed = False
        self.window = tk.Toplevel(root)
        self.window.title("Редактировать копию плана" if source else "Создать план проекта")
        self.window.transient(root)
        self.window.protocol("WM_DELETE_WINDOW", self.request_close)
        self.logical_project = tk.StringVar(value=draft.logical_project)
        self.role = tk.StringVar(value="engineer")
        self.quality_summary = tk.StringVar(value="")
        self.ci_repository = tk.StringVar(value="")
        self.ci_branch = tk.StringVar(value="")
        self.ci_summary = tk.StringVar(value="")
        self.status = tk.StringVar(value="Добавьте задачу и заполните цель и критерии." if not self.tasks else "Измените определения задач.")
        self._build(tk, ttk)
        width = min(900, max(480, root.winfo_width() - 24))
        height = min(640, max(340, root.winfo_height() - 24))
        self.window.geometry(f"{width}x{height}")
        self._show(self.tasks[0].id if self.tasks else None)
        self.window.grab_set()

    def _build(self, tk, ttk) -> None:
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(0, weight=1)
        outer, body, canvas = scroll_surface(tk, ttk, self.window)
        outer.grid(row=0, column=0, sticky="nsew")
        self.form_body = body
        self.window.minsize(480, 340)
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(3, weight=1)
        banner = ttk.Label(body, text=(f"Папка проекта: {self.project.path}\n" + (_COPY if self.source else
                          "Новый план создаётся вручную. Модель не запускается. Не вводите секреты.")), justify="left")
        title = ttk.Label(body, text="Новый план · черновик" if self.source is None else "Редактирование копии плана",
                          style="ProjectTitle.TLabel")
        title.grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=6)
        banner.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 8), padx=12)
        self._build_task_list(ttk, body)
        self._build_fields(tk, ttk, body)
        self._build_plan_save(tk, ttk)
        def resize(event):
            self._wrap(event.width, banner)
            self._layout_form(wide=event.width >= self.window.winfo_fpixels("435p"))
        canvas.bind("<Configure>", resize, add="+")
        self._layout_form(wide=True)

    def _build_plan_save(self, tk, ttk) -> None:
        panel = self.form_tasks
        heading = ttk.Frame(panel, style="ProjectCard.TFrame")
        heading.grid(row=4, column=0, sticky="ew", pady=(12, 4))
        ttk.Label(heading, text="ID плана (латиница, цифры)", style="ProjectCard.TLabel").grid(sticky="w")
        hint_button(tk, ttk, heading, self.window, "ID плана",
                    "Технический идентификатор плана, не название папки и не доказательство её принадлежности.").grid(
            row=0, column=1, padx=4)
        self.project_entry = ttk.Entry(panel, textvariable=self.logical_project)
        self.project_entry.grid(row=5, column=0, sticky="ew")
        ttk.Label(panel, text="Имя нового файла выбирается при сохранении.", wraplength=250,
                  style="ProjectCard.TLabel", justify="left").grid(row=6, sticky="ew", pady=6)
        self.form_status = ttk.Label(panel, textvariable=self.status, justify="left",
                                     wraplength=240, style="ProjectCard.TLabel")
        self.form_status.grid(row=7, column=0, sticky="ew", pady=(4, 8))
        panel.bind("<Configure>", lambda event: self._wrap(event.width, self.form_status))
        self.save_button = ttk.Button(panel, text="Сохранить новый файл…", style="ProjectPrimary.TButton", command=self.save)
        self.save_button.grid(row=8, column=0, sticky="w")
        self.cancel_button = ttk.Button(panel, text="Закрыть", command=self.request_close)
        self.cancel_button.grid(row=9, column=0, sticky="w", pady=6)

    @staticmethod
    def _wrap(width: int, *labels) -> None:
        for label in labels:
            label.configure(wraplength=max(1, width - 16))

    def _build_task_list(self, ttk, body) -> None:
        sidebar = self.form_tasks = ttk.Frame(body, style="ProjectCard.TFrame", padding="12p")
        sidebar.columnconfigure(0, weight=1)
        sidebar.rowconfigure(1, weight=1)
        ttk.Label(sidebar, text="Задачи черновика", style="ProjectCardTitle.TLabel").grid(row=0, column=0, sticky="w")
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

    def _layout_form(self, *, wide: bool) -> None:
        self.form_body.columnconfigure(0, weight=2 if wide else 1)
        self.form_body.columnconfigure(1, weight=3 if wide else 0)
        self.form_tasks.grid(row=3, column=0, sticky="new", padx=6, pady=4)
        self.form_fields.grid(row=3 if wide else 4, column=1 if wide else 0,
                              sticky="nsew", padx=6, pady=4)

    def _build_fields(self, tk, ttk, body) -> None:
        main = self.form_fields = ttk.Frame(body, style="ProjectCard.TFrame", padding="12p")
        main.columnconfigure(0, weight=1)
        self.task_title = ttk.Label(main, text="Выберите задачу")
        self.task_title.grid(row=0, column=0, sticky="w")
        self.goal = _textbox(tk, ttk, main, "Цель задачи", 1, 4,
                             "Что должно получиться. Например: добавить сохранение черновика.")
        _field_label(tk, ttk, main, "Роль (engineer — разработка, qa — проверка)",
                     "Код предполагаемой роли, не модель и не запуск. Допустимы другие корректные коды.", 3)
        self.role_box = ttk.Combobox(main, textvariable=self.role, values=("engineer", "qa"), width=15)
        self.role_box.grid(row=4, column=0, sticky="ew")
        self.criteria = _textbox(tk, ttk, main, "Критерии · по одному на строку (обязательны)", 5, 5,
                                 "Что подтвердит правильность результата? Требуется хотя бы один критерий. "
                                 "Это описание требований, а не выполненные тесты.")
        self._build_dependencies(tk, ttk, main)
        self.scope = _textbox(tk, ttk, main, "Область задачи · по одной записи на строку", 10, 3,
                              "Какие файлы или части проекта затрагиваются? Запись пути сама по себе ничего не проверяет.")
        self.constraints = _textbox(tk, ttk, main, "Ограничения · по одному на строку", 12, 3,
                                    "Что нельзя менять или делать? Например, не менять формат сохранения.")
        self.inputs = _textbox(tk, ttk, main, "Ключ=версия или только ключ, если версия неизвестна", 14, 4,
                               "Заявленные версии исходных условий, не произвольное прикрепление файлов. "
                               "Неизвестная версия блокирует подтверждение ревизии. Не вводите секреты.")
        ttk.Label(main, text="Входы — заявленные версии, не доказательства. Ссылки не открываются. "
                  "Неизменённые многострочные записи копии сохраняются точно; при правке поля каждая строка — отдельная запись.",
                  justify="left", wraplength=300).grid(row=16, column=0, sticky="ew", pady=(4, 0))
        quality_actions = ttk.Frame(main)
        quality_actions.grid(row=17, column=0, sticky="ew", pady=(6, 2))
        self.quality_prepare = ttk.Button(quality_actions, text="Настроить проверку качества…", command=self.prepare_quality_authoring)
        self.quality_prepare.grid(row=0, column=0, sticky="w", pady=2)
        self.quality_compiled_prepare = ttk.Button(quality_actions, text="Настроить строгую проверку Python…",
                                                   command=partial(self.prepare_quality_authoring, compiled=True))
        self.quality_compiled_prepare.grid(row=1, column=0, sticky="w", pady=2)
        details = ttk.Label(main, textvariable=self.quality_summary, justify="left", wraplength=300)
        details.grid(row=18, column=0, sticky="ew")
        self.quality_apply = ttk.Button(main, text="Применить требования качества", command=self.apply_quality_authoring)
        self.quality_apply.grid(row=19, column=0, sticky="w", pady=(2, 6))
        ci_details = self._build_ci_fields(tk, ttk, main)
        self.manual_options = ttk.Button(main, text="Настроить ручное ревью и лимит исправлений…",
                                         command=self.edit_manual_review_options)
        self.manual_options.grid(row=31, column=0, sticky="w", pady=(6, 2))
        main.bind("<Configure>", lambda event: self._wrap(event.width, details, ci_details), add="+")
        self.fields = (self.goal, self.criteria, self.scope, self.constraints, self.inputs, self.role_box, self.dependencies)

    def _build_ci_fields(self, tk, ttk, main):
        ttk.Label(main, text="Обязательные CI-проверки (только заявленные требования)",
                  style="ProjectCardTitle.TLabel").grid(row=20, column=0, sticky="w", pady=(8, 2))
        _field_label(tk, ttk, main, "Репозиторий CI · OWNER/REPO", "Укажите точный репозиторий сами.", 21)
        repo = ttk.Entry(main, textvariable=self.ci_repository)
        repo.grid(row=22, column=0, sticky="ew")
        _field_label(tk, ttk, main, "Ветка CI", "Укажите точное имя ветки, без подстановок.", 23)
        branch = ttk.Entry(main, textvariable=self.ci_branch)
        branch.grid(row=24, column=0, sticky="ew")
        self.ci_checks = _textbox(tk, ttk, main, "Обязательные ID CI · по одному на строку", 25, 4,
                                  "Получите точные различимые ID от владельца политики. "
                                  "Не угадывайте их по успешным запускам; разные источники должны различаться.")
        self.ci_prepare = ttk.Button(main, text="Предпросмотр требований CI", command=self.prepare_ci_authoring)
        self.ci_prepare.grid(row=27, column=0, sticky="w", pady=(4, 2))
        details = ttk.Label(main, textvariable=self.ci_summary, justify="left", wraplength=300)
        details.grid(row=28, column=0, sticky="ew")
        self.ci_apply = ttk.Button(main, text="Применить требования CI", command=self.apply_ci_authoring)
        self.ci_apply.grid(row=29, column=0, sticky="w", pady=2)
        self.ci_cancel = ttk.Button(main, text="Отменить настройку CI", command=self.cancel_ci_authoring)
        self.ci_cancel.grid(row=30, column=0, sticky="w", pady=(0, 6))
        self.ci_fields = (repo, branch, self.ci_checks)
        return details

    def _build_dependencies(self, tk, ttk, links) -> None:
        _field_label(tk, ttk, links, "Зависит от задач · выберите нужные (Ctrl/Shift)",
                     "Какие задачи должны быть приняты раньше? Строгая подготовка отдельно проверяет доказательства.", 8)
        frame = ttk.Frame(links)
        frame.grid(row=9, column=0, sticky="nsew", pady=(4, 0))
        links.rowconfigure(9, weight=1)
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
        self._clear_quality_preview()
        self._clear_ci_preview()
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
        ready = not self.saving and not self.quality_busy
        for widget in (*self.fields, *self.ci_fields):
            widget.configure(state="normal" if ready and self.current is not None else "disabled")
        self.project_entry.configure(state="normal" if ready else "disabled")
        self.add_button.configure(state="normal" if ready and len(self.tasks) < MAX_TASKS else "disabled")
        self.delete_button.configure(state="normal" if ready and self.current is not None else "disabled")
        self.save_button.configure(state="normal" if ready else "disabled")
        self.cancel_button.configure(state="normal" if ready else "disabled")
        self.quality_prepare.configure(state="normal" if ready and self.current is not None else "disabled")
        self.quality_compiled_prepare.configure(state="normal" if ready and self.current is not None else "disabled")
        self.quality_apply.configure(state="normal" if ready and self.quality_preview is not None else "disabled")
        self.ci_prepare.configure(state="normal" if ready and self.current is not None else "disabled")
        self.ci_apply.configure(state="normal" if ready and self.ci_preview is not None else "disabled")
        self.ci_cancel.configure(state="normal" if ready and self.current is not None else "disabled")
        self.manual_options.configure(state="normal" if ready and self.current is not None else "disabled")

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
        if self.saving or self.quality_busy or not self._commit_or_message():
            self.tree.selection_set(self.current or ())
            return
        self._show(selected[0])
        self.status.set("Поля задачи сохранены в редакторе, но файл ещё не записан.")

    def add_task(self) -> None:
        if self.saving or self.quality_busy or len(self.tasks) >= MAX_TASKS or not self._commit_or_message():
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
        if self.saving or self.quality_busy or task is None:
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

    def _clear_quality_preview(self) -> None:
        self.quality_preview = self._quality_selection = None
        self.quality_summary.set("")

    def _form_context(self) -> _FormContext | None:
        token, task = self.context(self), self._selected()
        if self._closed or token is None or task is None:
            return None
        try:
            return token, self.logical_project.get(), tuple(self.tasks), self._form(task)
        except PlanViewError:
            return None

    def choose_quality_policy(self) -> str:
        from tkinter import filedialog

        value = filedialog.askopenfilename(parent=self.window, initialdir=self.project.path,
                                           title="Выберите существующую политику качества JSON v1",
                                           filetypes=(("JSON", "*.json"),))
        return value if isinstance(value, str) else ""

    def choose_compiler_target(self) -> str | None:
        from tkinter import simpledialog

        return simpledialog.askstring("Точная версия CPython",
                                      "Укажите точную версию, например cpython-3.12. "
                                      "Результат будет проверен компиляцией без исполнения только этой версией.",
                                      initialvalue=current_compiler_target() or "", parent=self.window)

    def _quality_inputs(self, context: _FormContext, compiled: bool) -> tuple[str, str | None] | None:
        target = self.choose_compiler_target() if compiled else None
        if compiled and target is None:
            return None
        validate_quality_authoring_target(context[-1], quality_python=target)
        if context != self._form_context():
            raise PlanViewError("Выбранная задача или поля изменились.")
        policy = self.choose_quality_policy()
        return (policy, target) if policy else None

    def _quality_done(self) -> None:
        self.quality_busy = False
        if not self._closed:
            self._states()
        self.changed()

    def _quality_failed(self, message: str) -> None:
        if not self._closed:
            self._clear_quality_preview()
            reason = message or "Выбор или поля не подтверждены. Подготовьте настройку заново."
            self.status.set("RECHECK: " + reason + " Черновик не изменён.")
        self._quality_done()

    def prepare_quality_authoring(self, *, compiled: bool = False) -> None:
        if self.saving or self.quality_busy or self._closed:
            return
        self._clear_quality_preview()
        self._clear_ci_preview()
        context = self._form_context()
        if context is None:
            self._quality_failed("")
            return
        try:
            validate_quality_authoring_target(context[-1])
        except PlanViewError as error:
            self._quality_failed(str(error))
            return
        self.quality_busy = True
        self._states()
        try:
            selected = self._quality_inputs(context, compiled)
        except PlanViewError as error:
            self._quality_failed(str(error))
            return
        except Exception:  # noqa: BLE001 - picker failure never supplies a selection.
            self._quality_failed("")
            return
        if context != self._form_context():
            self._quality_failed("")
            return
        if selected is None:
            self.status.set("Выбор политики отменён. Черновик не изменён.")
            self._quality_done()
            return
        policy, target = selected
        self.status.set("Проверяю выбранную политику и область, без изменения черновика…")
        self.start(partial(preview_quality_authoring, self.project, context[-1], policy, quality_python=target),
                   partial(self._quality_prepared, context), failure=self._quality_failed)

    def _quality_prepared(self, context: _FormContext, preview: QualityAuthoringPreview) -> None:
        if context != self._form_context() or preview.project != self.project or preview.task != context[-1]:
            self._quality_failed("")
            return
        self.quality_preview, self._quality_selection = preview, context
        self.quality_summary.set(quality_authoring_text(preview))
        self.status.set("Предпросмотр готов. Проверьте его и явно примените; поля пока не изменены.")
        self._quality_done()

    def apply_quality_authoring(self) -> None:
        if self.saving or self.quality_busy or self._closed or self.quality_preview is None:
            return
        preview, context = self.quality_preview, self._quality_selection
        if context is None or context != self._form_context():
            self._quality_failed("")
            return
        self.quality_busy = True
        self._states()
        self.status.set("Повторно сверяю данные для заполнения входов…")
        self.start(partial(apply_quality_authoring, preview), partial(self._quality_applied, context, preview),
                   failure=self._quality_failed)

    def _quality_applied(self, context: _FormContext, preview: QualityAuthoringPreview, updated: TaskDefinition) -> None:
        task = self._selected()
        if (context != self._form_context() or self.quality_preview is not preview
                or task is None or task.id != updated.id):
            self._quality_failed("")
            return
        self._apply_definition(task, updated)
        self._clear_quality_preview()
        count = "Четыре" if preview.quality_python is not None else "Три"
        self.status.set(count + " заявленных входа добавлены в черновик. Качество не проверено; файл ещё не записан.")
        self._quality_done()

    def _apply_definition(self, task: TaskDefinition, updated: TaskDefinition) -> None:
        # Keep the typed original so a later form read preserves multiline or unknown inputs.
        self.tasks[self.tasks.index(task)] = updated
        self.tree.item(updated.id, text=self._item_text(updated))
        _set(self.inputs, _input_text(updated.inputs))

    def _clear_ci_preview(self) -> None:
        self.ci_preview = None
        self.ci_summary.set("")

    def _ci_values(self) -> tuple[str, str, tuple[str, ...]]:
        return self.ci_repository.get(), self.ci_branch.get(), tuple(_get(self.ci_checks).split("\n"))

    def _ci_failed(self, message: str) -> None:
        self._clear_ci_preview()
        self.status.set("RECHECK: " + message + " Черновик не изменён.")
        self._states()

    def prepare_ci_authoring(self) -> None:
        if self.saving or self.quality_busy or self._closed:
            return
        self._clear_quality_preview()
        self._clear_ci_preview()
        context = self._form_context()
        if context is None:
            self._ci_failed("Выбор или поля задачи не подтверждены.")
            return
        values = self._ci_values()
        try:
            amended = declare_ci_requirements(context[-1], *values)
        except PlanViewError as error:
            self._ci_failed(str(error))
            return
        self.ci_preview = _CIPreview(context, values, amended)
        repository, branch, checks = values
        self.ci_summary.set("\n".join((
            "Предпросмотр CI · задача " + amended.id,
            "Репозиторий: " + repository,
            "Ветка: " + branch,
            "Обязательные ID (" + str(len(checks)) + "):",
            *sorted(checks),
            "SHA-256 списка: " + str(dict(amended.inputs)["ci_policy"]),
            "Названия не подтверждают существование, полноту или прохождение CI. "
            "Применить можно только три заявленных входа; файл не записывается.",
        )))
        self.status.set("Предпросмотр CI готов. Проверьте точные ID и явно примените.")
        self._states()

    def apply_ci_authoring(self) -> None:
        preview, task = self.ci_preview, self._selected()
        if self.saving or self.quality_busy or self._closed or preview is None:
            return
        if task is None or preview.context != self._form_context() or preview.values != self._ci_values():
            self._ci_failed("Выбор задачи или требования CI изменились. Подготовьте предпросмотр заново.")
            return
        self._apply_definition(task, preview.amended)
        self._clear_ci_preview()
        self._clear_quality_preview()
        self.status.set("Три заявленных входа CI добавлены в черновик. CI не проверялся; файл не записан.")
        self._states()

    def cancel_ci_authoring(self) -> None:
        if self.saving or self.quality_busy or self._closed:
            return
        self._clear_ci_preview()
        self.status.set("Настройка CI отменена. Введённые поля остаются в редакторе; черновик не изменён.")
        self._states()

    def choose_manual_review_options(self, repair_limit: int | None, all_criteria: bool) -> tuple[int | None, bool] | None:
        from tkinter import StringVar, simpledialog, ttk

        class OptionsDialog(simpledialog.Dialog):
            def body(self, master):
                master.columnconfigure(0, weight=1)
                ttk.Label(master, text="Предел новых ручных исправлений одной цепочки").grid(row=0, column=0, sticky="w")
                self.limit = StringVar(master=master, value=_MANUAL_LIMIT_UNSET if repair_limit is None else str(repair_limit))
                limit_box = ttk.Combobox(master, textvariable=self.limit, state="readonly",
                                         values=(_MANUAL_LIMIT_UNSET, *map(str, range(9))))
                limit_box.grid(row=1, column=0, sticky="ew", pady=(2, 4))
                ttk.Label(master, text="Не задан — прежний режим без этого входа. 0 — запрет новых ручных исправлений; "
                          "1–8 — предел новых объявлений, без первого назначения. Это не глобальный счётчик запусков или расходов.",
                          justify="left", wraplength=430).grid(row=2, column=0, sticky="ew", pady=(0, 8))
                ttk.Label(master, text="Ручное подтверждение критериев").grid(row=3, column=0, sticky="w")
                self.criteria_mode = StringVar(master=master, value=_CRITERIA_ALL if all_criteria else _CRITERIA_DEFAULT)
                ttk.Combobox(master, textvariable=self.criteria_mode, state="readonly",
                             values=(_CRITERIA_DEFAULT, _CRITERIA_ALL)).grid(row=4, column=0, sticky="ew", pady=(2, 4))
                ttk.Label(master, text="Обязательные отметки всех критериев доступны для многофайловой проверки Python. "
                          "Это отдельные заявления проверяющего, а не машинно подтверждённое выполнение требований. "
                          "Обязательные проверки и ручная приёмка остаются необходимыми.",
                          justify="left", wraplength=430).grid(row=5, column=0, sticky="ew")
                return limit_box

            def buttonbox(self):
                box = ttk.Frame(self)
                ttk.Button(box, text="Применить в черновике", command=self.ok).pack(side="left", padx=4)
                ttk.Button(box, text="Отмена", command=self.cancel).pack(side="left", padx=4)
                self.bind("<Escape>", self.cancel)
                box.pack(pady=5)

            def apply(self):
                limit = self.limit.get()
                self.result = (None if limit == _MANUAL_LIMIT_UNSET else int(limit), self.criteria_mode.get() == _CRITERIA_ALL)

        try:
            dialog = OptionsDialog(self.window, title="Ручное ревью и лимит исправлений")
        finally:
            if not self._closed:
                self.window.grab_set()
        result = dialog.result
        return (result[0], result[1]) if isinstance(result, tuple) and len(result) == 2 else None

    def _manual_options_failed(self, message: str) -> None:
        if not self._closed:
            self.status.set("RECHECK: " + message + " Черновик не изменён настройкой.")

    def edit_manual_review_options(self) -> None:
        if self.saving or self.quality_busy or self._closed:
            return
        context = self._form_context()
        if context is None:
            self._manual_options_failed("Выбор или поля задачи не подтверждены.")
            return
        try:
            choice = self.choose_manual_review_options(*_current_manual_review_options(context[-1]))
        except PlanViewError as error:
            self._manual_options_failed(str(error))
            return
        except Exception:  # noqa: BLE001 - picker failure never changes the definition.
            self._manual_options_failed("Не удалось открыть настройку.")
            return
        if context != self._form_context():
            self._manual_options_failed("Выбор или поля задачи изменились. Откройте настройки заново.")
            return
        if choice is None:
            self.status.set("Настройка отменена. Черновик не изменён.")
            return
        task = self._selected()
        if task is None:
            return
        try:
            amended = configure_manual_review_options(context[-1], *choice)
        except PlanViewError as error:
            self._manual_options_failed(str(error))
            return
        self._apply_definition(task, amended)
        self._clear_quality_preview()
        self._clear_ci_preview()
        self.status.set("Настройки применены только в черновике. Файл ещё не записан.")
        self._states()

    def choose_path(self) -> str:
        from tkinter import filedialog
        value = filedialog.asksaveasfilename(parent=self.window, initialdir=self.project.path,
                                            title="Выберите новое имя плана в папке проекта",
                                            defaultextension=".json", filetypes=(("План JSON", "*.json"),),
                                            confirmoverwrite=False)
        return value if isinstance(value, str) else ""

    def save(self, *, after: Callable[[], None] | None = None) -> None:
        if self.saving or self.quality_busy or not self._commit_or_message():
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
        if self.saving or self.quality_busy:
            self.status.set("Дождитесь окончания локальной операции перед закрытием.")
            return
        choice = self.decide_close() if self._dirty() else False
        if choice is True:
            self.save(after=after)
        elif choice is False:
            self.finished(after)

    def finished(self, after: Callable[[], None] | None = None, *, saved: bool = False) -> None:
        self._closed = True
        self.window.grab_release()
        self.window.destroy()
        self.closed(self, saved)
        if after is not None:
            after()
