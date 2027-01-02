"""One read-only, paged local project history window; no action dispatch."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from threading import Event

from .project_history import ProjectHistory, observe_project_history
from .project_plan_view import PlanObservation
from .workspace_presentation import scroll_surface
from .workspace_store import Project, WorkspaceError, WorkspaceStore

_PLAN_REASON = {
    "project_unavailable": "Папка проекта недоступна или заменена.",
    "plan_unconfirmed": "Выбранный план изменился, отсутствует или не подтверждён.",
    "plan_pin_unconfirmed": "Отпечаток выбранного плана не подтверждён.",
}
_NOTICE = "Доступные сохранённые записи, не полный архив. План — отдельные декларации без дат исполнения."
_STAGES = {
    "blocked": "Ожидает",
    "ready": "Готово к подготовке",
    "assigned": "Назначение заявлено",
    "produced": "Результат заявлен",
    "reviewed": "Ревью заявлено",
    "changes_requested": "Запрошены правки",
    "accepted": "Приёмка заявлена",
}
_RESULTS = {
    "none": "Не заявлен",
    "stale": "Устарел",
    "unverified": "Не подтверждён",
    "applicable": "Согласован по плану",
}


def _text(field, value: str) -> None:
    field.configure(state="normal")
    field.delete("1.0", "end")
    field.insert("1.0", value)
    field.configure(state="disabled")


def _focus_next(event, *, forward: bool) -> str:
    (event.widget.tk_focusNext() if forward else event.widget.tk_focusPrev()).focus_set()
    return "break"


def _tree(ttk, parent, *, columns, height):
    frame = ttk.Frame(parent)
    frame.columnconfigure(0, weight=1)
    tree = ttk.Treeview(frame, columns=tuple(column for column, _, _ in columns), height=height, selectmode="browse")
    tree.heading("#0", text="Запись")
    tree.column("#0", width=100)
    for column, label, width in columns:
        tree.heading(column, text=label)
        tree.column(column, width=width)
    scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    tree.grid(row=0, column=0, sticky="ew")
    scroll.grid(row=0, column=1, sticky="ns")
    return frame, tree


class ProjectHistoryWindow:
    """The selected registry/project and optional plan pin are fixed per request."""

    def __init__(
        self,
        tk,
        ttk,
        root,
        project: Project,
        store: WorkspaceStore,
        *,
        start: Callable[..., None],
        current: Callable[[], bool],
        changed: Callable[[], None],
        closed: Callable[[], None],
        selected_plan: Callable[[], PlanObservation | None],
        ready: Callable[[], bool] = lambda: True,
        limit: int = 20,
    ) -> None:
        self.project, self.store, self.limit = project, store, limit
        self.start, self.current, self.changed, self.closed, self.ready = start, current, changed, closed, ready
        self.selected_plan = selected_plan
        self.reader: WorkspaceStore | None = None
        self.result: ProjectHistory | None = None
        self.plan: PlanObservation | None = None
        self.before: int | None = None
        self.pending: Event | None = None
        self._closed = False
        self.window = tk.Toplevel(root)
        self.window.title("История проекта · " + Path(project.path).name)
        self.window.transient(root)
        self.window.geometry("880x665")
        self.window.protocol("WM_DELETE_WINDOW", self.invalidate)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(0, weight=1)
        outer, body, _ = scroll_surface(tk, ttk, self.window)
        outer.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        self.status = tk.StringVar(master=self.window, value="Читаю существующее хранилище…")
        self.plan_status = tk.StringVar(master=self.window, value="План не выбран.")
        self._build(tk, ttk, body)
        self.refresh()
        self.show_newest()

    def _build(self, tk, ttk, body) -> None:
        ttk.Label(
            body, text=f"{self.project.path}\nID: {self.project.id}\n{_NOTICE}", justify="left", wraplength=800
        ).grid(row=0, column=0, sticky="ew", padx=8, pady=6)
        actions = ttk.Frame(body, padding=8)
        actions.grid(row=1, column=0, sticky="ew")
        self.newest_button = ttk.Button(actions, text="Обновить / начало", command=self.show_newest)
        self.older_button = ttk.Button(actions, text="Более ранние записи", command=self.show_older)
        self.plan_button = ttk.Button(actions, text="Добавить выбранный план", command=self.include_plan)
        self.no_plan_button = ttk.Button(actions, text="Только записи", command=self.exclude_plan)
        self.cancel_button = ttk.Button(actions, text="Остановить", command=self.cancel)
        for number, button in enumerate(
            (self.newest_button, self.older_button, self.plan_button, self.no_plan_button, self.cancel_button)
        ):
            button.grid(row=number // 2, column=number % 2, sticky="ew", padx=3, pady=2)
        ttk.Label(body, textvariable=self.status, wraplength=800, justify="left").grid(
            row=2, column=0, sticky="ew", padx=8
        )
        ttk.Label(body, text="Сохранённые черновики · порядок записи (seq), новые сверху").grid(
            row=3, column=0, sticky="w", padx=8
        )
        frame, self.saved_tree = _tree(
            ttk, body, columns=(("time", "Сохранено UTC", 220), ("group", "Беседа", 320)), height=6
        )
        frame.grid(row=4, column=0, sticky="ew", padx=8)
        self.saved_tree.bind("<<TreeviewSelect>>", self.select_saved)
        ttk.Label(body, textvariable=self.plan_status, wraplength=800, justify="left").grid(
            row=5, column=0, sticky="ew", padx=8
        )
        frame, self.plan_tree = _tree(
            ttk, body, columns=(("stage", "Стадия по плану", 180), ("result", "Результат по плану", 180)), height=5
        )
        frame.grid(row=6, column=0, sticky="ew", padx=8)
        self.plan_tree.bind("<<TreeviewSelect>>", self.select_plan)
        details = ttk.Frame(body)
        details.grid(row=7, column=0, sticky="ew", padx=8, pady=6)
        details.columnconfigure(0, weight=1)
        self.details = tk.Text(details, wrap="word", height=8, width=60, state="disabled", takefocus=True)
        self.details.grid(row=0, column=0, sticky="ew")
        for key, direction in (("<Tab>", True), ("<Shift-Tab>", False)):
            self.details.bind(key, partial(_focus_next, forward=direction))
        scroll = ttk.Scrollbar(details, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=scroll.set)
        scroll.grid(row=0, column=1, sticky="ns")

    def _live(self) -> bool:
        return not self._closed and self.current()

    def _idle(self) -> bool:
        return self._live() and self.pending is None and self.ready()

    def refresh(self) -> None:
        if self._closed:
            return
        idle = self._idle()
        saved = self.result.saved if self.result is not None else None
        for control in (self.newest_button, self.plan_button, self.no_plan_button):
            control.configure(state="normal" if idle else "disabled")
        self.older_button.configure(
            state="normal" if idle and saved is not None and saved.next_before is not None else "disabled"
        )
        self.cancel_button.configure(state="normal" if self.pending is not None else "disabled")

    def focus(self) -> None:
        if self._live():
            self.window.lift()
            self.saved_tree.focus_set()

    def _read(self, before: int | None, plan: PlanObservation | None) -> None:
        if not self._idle():
            return
        token, earlier = Event(), self.reader
        self.pending = token
        self.status.set("Проверяю существующую историю…")
        self.refresh()

        def work() -> tuple[WorkspaceStore, ProjectHistory] | None:
            if token.is_set():
                return None
            try:
                reader = earlier or self.store.read_only_view()
                return reader, observe_project_history(
                    reader, self.project, before=before, limit=self.limit, plan=plan, cancel=token
                )
            except OSError as error:
                raise WorkspaceError("Хранилище недоступно.") from error

        self.start(work, partial(self._finished, token, before, plan), failure=partial(self._failed, token))

    def _take(self, token: Event) -> bool:
        if self.pending is token and self._live():
            self.pending = None
            return True
        return False

    def _clear(self) -> None:
        self.result = None
        self.saved_tree.delete(*self.saved_tree.get_children())
        self.plan_tree.delete(*self.plan_tree.get_children())
        _text(self.details, "Нет текущего наблюдения.")
        self.plan_status.set("План не наблюдался.")

    def _finished(
        self,
        token: Event,
        before: int | None,
        plan: PlanObservation | None,
        value: tuple[WorkspaceStore, ProjectHistory] | None,
    ) -> None:
        if self._take(token):
            if token.is_set() or value is None or value[1].status == "cancelled":
                self._clear()
                self.status.set("Чтение отменено. Повторите наблюдение.")
            else:
                self.reader, self.result = value
                self.before, self.plan = before, plan
                self._render(value[1])
            self.refresh()
        self.changed()

    def _failed(self, token: Event, reason: str) -> None:
        if self._take(token):
            self._clear()
            self.status.set("История не подтверждена. " + reason)
            self.refresh()
        self.changed()

    def _render(self, value: ProjectHistory) -> None:
        self.saved_tree.delete(*self.saved_tree.get_children())
        self.plan_tree.delete(*self.plan_tree.get_children())
        if value.saved is None:
            self.status.set("История не подтверждена.")
            return
        for row in value.saved.items:
            self.saved_tree.insert(
                "",
                "end",
                iid=str(row.draft.seq),
                text=str(row.draft.seq),
                values=(row.draft.saved_at, row.conversation.title),
            )
        root = (
            "Папка была доступна при наблюдении."
            if value.project_root_status == "available"
            else ("Папка недоступна или заменена; сохранённые записи остаются доступными.")
        )
        self.status.set(
            f"На странице сохранённых записей: {len(value.saved.items)}. {root} "
            + ("Частичное наблюдение: выбранный план не подтверждён." if value.status == "partial" else _NOTICE)
        )
        self._render_plan(value)
        if value.saved.items:
            key = str(value.saved.items[0].draft.seq)
            self.saved_tree.selection_set(key)
            self.saved_tree.focus(key)
            self.select_saved()
        else:
            _text(self.details, "На этой странице сохранённых записей нет. Это не доказательство отсутствия истории.")

    def _render_plan(self, value: ProjectHistory) -> None:
        plan = value.plan
        if plan.status == "observed":
            self.plan_status.set(
                f"План {plan.relative_path} · отпечаток {(plan.digest or '')[:12]} · наблюдён {plan.observed_at}; "
                "задачи/результаты/ревью — декларации без подтверждённых дат исполнения."
            )
            for task in plan.tasks:
                self.plan_tree.insert(
                    "",
                    "end",
                    iid=task.task_id,
                    text=task.task_id,
                    values=(
                        _STAGES.get(task.stage_in_plan, task.stage_in_plan),
                        _RESULTS.get(task.result_status_in_plan, task.result_status_in_plan),
                    ),
                )
        elif plan.status == "unverified":
            self.plan_status.set(
                "План не подтверждён. " + _PLAN_REASON.get(plan.reason or "", "Нужна новая явная сверка.")
            )
        else:
            self.plan_status.set("План не выбран. Откройте план в разделе «План задач» и явно добавьте его снимок.")

    def select_saved(self, _event=None) -> None:
        result, selection = self.result, self.saved_tree.selection()
        if result is None or result.saved is None or not selection:
            return
        row = next((item for item in result.saved.items if str(item.draft.seq) == selection[0]), None)
        if row is not None:
            if self.plan_tree.selection():
                self.plan_tree.selection_remove(*self.plan_tree.selection())
            _text(
                self.details,
                f"Черновик · запись {row.draft.seq} · беседа {row.conversation.title}\n"
                f"Сохранено: {row.draft.saved_at}\nНе является фактом исполнения.\n\n{row.draft.body}",
            )

    def select_plan(self, _event=None) -> None:
        result, selection = self.result, self.plan_tree.selection()
        if result is None or not selection:
            return
        row = next((item for item in result.plan.tasks if item.task_id == selection[0]), None)
        if row is not None:
            if self.saved_tree.selection():
                self.saved_tree.selection_remove(*self.saved_tree.selection())
            lines = [
                f"{row.task_id} · {row.goal}",
                f"Стадия по плану: {_STAGES.get(row.stage_in_plan, row.stage_in_plan)} ({row.stage_in_plan})",
                f"Назначение по плану: {row.assignment_in_plan or 'не заявлено'}",
                f"Результат по плану: {_RESULTS.get(row.result_status_in_plan, row.result_status_in_plan)}; "
                f"заявлен: {'да' if row.result_declared else 'нет'}",
                f"Заявленный отпечаток: {row.artifact_sha256_in_plan or 'нет'}",
                f"Решение ревью по плану: {row.review_decision_in_plan or 'нет'}",
                "Дата исполнения неизвестна. Фактическое исполнение не наблюдалось; независимая приёмка не проверялась.",
            ]
            lines.extend("Причина по плану: " + item["code"] for item in row.issues_in_plan)
            _text(self.details, "\n".join(lines))

    def show_newest(self) -> None:
        self._read(None, self.plan)

    def show_older(self) -> None:
        saved = self.result.saved if self.result is not None else None
        if saved is not None and saved.next_before is not None:
            self._read(saved.next_before, self.plan)

    def include_plan(self) -> None:
        if not self._idle():
            return
        plan = self.selected_plan()
        if plan is None:
            self.status.set("Новый снимок не выбран. Сначала откройте нужный план в разделе «План задач».")
        else:
            self._read(self.before, plan)

    def exclude_plan(self) -> None:
        self._read(self.before, None)

    def cancel(self) -> None:
        if self.pending is not None:
            self.pending.set()
            self.status.set("Отмена запрошена; ожидаю окончания локального чтения.")

    def invalidate(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.pending is not None:
            self.pending.set()
            self.pending = None
        self.window.destroy()
        self.closed()
