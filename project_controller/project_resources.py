"""Explicit read-only observations of model policy and a simulated ledger."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from .json_input import decode_local_json
from .local_file import read_local_bytes
from .project_plan_view import require_project_available
from .recommendation import EFFORT_ORDER, TASK_MINIMUM, ManualChoice, evaluate_policy
from .reservation_snapshot import SnapshotSelection, observe_snapshot
from .task_plan import is_task_id
from .workspace_presentation import hint_button
from .workspace_store import Project

if TYPE_CHECKING:
    import tkinter
    from tkinter import ttk

_POLICY_LIMIT = 64 * 1024
_BOUNDARY = ("Все суммы — условные единицы. Отдельная оценка ревью не включена. "
             "Разрешение на исполнение не оценено; ничего не резервируется и не запускается.")
_SCOPES = {"task": "Задача", "project": "Проект", "period": "Период"}
_POLICY_STATUS = {"within_policy": "Соответствует заявленной политике",
                  "outside_policy": "Не соответствует заявленной политике",
                  "insufficient_data": "Недостаточно данных"}
_POLICY_REASON = {
    "The requested pair meets the declared effort, availability and budget constraints.":
        "Пара соответствует указанным требованиям к уровню, доступности и бюджету.",
    "The requested model and effort are not listed together in this policy.":
        "Такого сочетания модели и уровня в политике нет.",
    "The requested pair is unavailable in this policy.": "Пара отмечена в политике как недоступная.",
    "The requested pair is below the minimum effort.": "Уровень ниже минимального для этого типа задачи.",
    "The requested pair's estimated cost exceeds the remaining budget.": "Оценка превышает расчётный остаток.",
}
_LEDGER_STATUS = {"enough_at_snapshot": "На момент снимка условных единиц хватает",
                  "insufficient_at_snapshot": "Подтверждена условная нехватка",
                  "incomplete": "Условные остатки не подтверждены"}
_LEDGER_REASON = {
    "ledger_unavailable_or_invalid": "Журнал недоступен или некорректен.",
    "unsupported_ledger_amount": "Суммы не поддерживаются журналом.",
    "limit_conflict": "Начальные лимиты журнала и политики различаются.",
    "unknown_estimate": "Оценка пары неизвестна.",
    "observed_shortfall": "Хотя бы одного известного остатка не хватает.",
    "unobserved_scopes": "Не все три остатка найдены.",
    "three_observed_balances_cover_estimate": "Три наблюдённых остатка покрывают текущую оценку.",
}
_FIELDS = (
    ("risk", "Тип задачи", "development", tuple(TASK_MINIMUM)),
    ("model", "Имя модели из политики", "", ()),
    ("effort", "Уровень рассуждения", "medium", tuple(EFFORT_ORDER)),
    ("spent", "Расход задачи (число или неизвестно)", "неизвестно", ()),
    ("journal_project", "ID проекта в журнале", "", ()),
    ("journal_task", "ID задачи в журнале", "", ()),
    ("journal_period", "ID периода в журнале", "", ()),
)


@dataclass(frozen=True)
class ResourceRequest:
    project: Project
    policy_path: str
    task_type: str
    choice: ManualChoice
    spent: int | None
    snapshot: SnapshotSelection | None


@dataclass(frozen=True)
class ResourceObservation:
    request: ResourceRequest
    observed_at: str
    report: dict[str, object]


def _spent(value: str) -> int | None:
    if value in ("unknown", "неизвестно"):
        return None
    if value.isascii() and value.isdecimal() and len(value) <= 4300:
        return int(value)
    raise ValueError("Expected reported spending or unknown.")


def observe_resources(request: ResourceRequest) -> ResourceObservation:
    """Reuse the manual CLI's policy evaluation and existing single ledger snapshot."""
    require_project_available(request.project)
    path = request.policy_path
    if not Path(path).is_absolute() or request.task_type not in TASK_MINIMUM:
        raise ValueError("Expected an explicit local policy and task type.")
    snapshot = request.snapshot
    if snapshot is not None and (not Path(snapshot.directory).is_absolute()
                                 or not all(map(is_task_id, (snapshot.project, snapshot.task, snapshot.period)))):
        raise ValueError("Invalid selected ledger scope.")
    policy = decode_local_json(read_local_bytes(path, _POLICY_LIMIT), max_depth=32)
    checked = evaluate_policy(request.task_type, policy, spent=request.spent, all_budgets=True,
                              check_pair=request.choice)
    report = dict(checked.report)
    if snapshot is not None:
        report["reservation_snapshot"] = observe_snapshot(snapshot, checked)
    require_project_available(request.project)
    return ResourceObservation(request, datetime.now(timezone.utc).isoformat(timespec="seconds"), report)


def _amount(value: object) -> str:
    return str(value) if type(value) is int else "неизвестно"


def _policy_text(report: dict[str, object]) -> str:
    status = _POLICY_STATUS[str(report["status"])]
    reason = str(report["reason"])
    text = (f"Проверка политики · {status}\n"
            f"{report['model']} / {report['effort']} · минимум {report['minimum_effort']}\n"
            f"Оценка пары: {_amount(report['cost'])}\n"
            f"{_POLICY_REASON.get(reason, reason)}\n\n"
            "Лимиты и указанный расход (из политики и введённого значения)\n")
    budgets = report["budgets"]
    if isinstance(budgets, dict):
        for key, label in _SCOPES.items():
            scope = budgets[key]
            text += (f"{label}: лимит {_amount(scope['budget'])}; "
                     f"Указанный расход: {_amount(scope['spent'])}; "
                     f"расчётный остаток {_amount(scope['remaining_budget'])}.\n")
    return text + f"Наименьший расчётный остаток: {_amount(report['effective_remaining_budget'])}.\n"


def _ledger_text(report: dict[str, object]) -> str:
    snapshot = report.get("reservation_snapshot")
    if not isinstance(snapshot, dict):
        return "Журнал не выбран; условные остатки не наблюдались."
    status = _LEDGER_STATUS[snapshot["status"]]
    reason = _LEDGER_REASON[snapshot["reason"]]
    balances = "\n".join(f"{label}: {_amount(snapshot['remaining'][key])}" for key, label in _SCOPES.items())
    return (f"Новый условный резерв (отдельный снимок) · {status}\n"
            f"ID: {snapshot['project']} / {snapshot['task']} / {snapshot['period']}\n"
            f"{reason}\n{balances}")


def resource_text(value: ResourceObservation) -> str:
    return (f"Снимок на {value.observed_at}; изменения не отслеживаются.\n\n"
            + _policy_text(value.report) + "\n" + _ledger_text(value.report) + "\n\n" + _BOUNDARY)


class ProjectResourcePanel:
    """One explicit, non-authorizing view using the workspace's serialized worker."""

    def __init__(self, tk, ttk, parent: ttk.Frame, root: tkinter.Tk, *,
                 start: Callable[..., None], changed: Callable[[], None]) -> None:
        self.root, self.start, self.changed = root, start, changed
        self.project: Project | None = None
        self.policy_path = self.ledger_path = ""
        self.observation: ResourceObservation | None = None
        self._generation = 0
        self._ready = self._picking = False
        self.pick_policy = self._pick_policy
        self.pick_ledger = self._pick_ledger
        self.fields = {key: tk.StringVar(value=default) for key, _, default, _ in _FIELDS}
        self.policy_label = tk.StringVar(value="Политика не выбрана")
        self.ledger_label = tk.StringVar(value="Журнал не выбран")
        self.controls: list[tuple[ttk.Entry, bool]] = []
        self._build(tk, ttk, parent)
        for field in self.fields.values():
            field.trace_add("write", self._edited)
        self._render()

    def _build(self, tk, ttk, frame) -> None:
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        ttk.Label(frame, text="Лимиты (оценка)", style="ProjectTitle.TLabel").grid(sticky="w")
        hint_button(tk, ttk, frame, self.root, "Лимиты (оценка)",
                    "Условная оценка по локальной политике, введённому расходу и необязательному журналу. "
                    "Неизвестный расход не равен нулю. Реальные тарифы и разрешение на запуск не оцениваются.").grid(
            row=0, column=1, sticky="e")
        ttk.Label(frame, text="Это условные единицы, не деньги и не фактический остаток тарифа.",
                  wraplength=480, justify="left", style="ProjectPaper.TLabel").grid(row=1, sticky="ew")
        self.cards = ttk.Frame(frame, style="ProjectPaper.TFrame")
        self.cards.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=8)
        self.cards.rowconfigure(0, weight=1)
        self.conditions_card = ttk.Frame(self.cards, style="ProjectCard.TFrame", padding="12p")
        self.result_card = ttk.Frame(self.cards, style="ProjectCard.TFrame", padding="12p")
        ttk.Label(self.conditions_card, text="Условия расчёта", style="ProjectCardTitle.TLabel").grid(sticky="w")
        ttk.Label(self.result_card, text="Хватит ли лимита?", style="ProjectCardTitle.TLabel").grid(sticky="w")
        self._build_conditions(ttk)
        self._build_result(tk, ttk)
        self._layout_cards()

    def _build_conditions(self, ttk) -> None:
        frame = ttk.Frame(self.conditions_card, style="ProjectCard.TFrame")
        self.conditions_card.columnconfigure(0, weight=1)
        frame.grid(row=1, column=0, sticky="ew", pady=6)
        frame.columnconfigure(0, weight=1)
        self.policy_button = ttk.Button(frame, text="Выбрать политику моделей…",
                                        command=partial(self._choose, True))
        self.ledger_button = ttk.Button(frame, text="Выбрать существующий журнал…",
                                        command=partial(self._choose, False))
        for row, button, label in ((0, self.policy_button, self.policy_label),
                                   (2, self.ledger_button, self.ledger_label)):
            ttk.Label(frame, textvariable=label, justify="left", wraplength=420,
                      style="ProjectCard.TLabel").grid(row=row, column=0, sticky="ew", pady=2)
            button.grid(row=row + 1, column=0, sticky="w", pady=2)
        self.clear_button = ttk.Button(frame, text="Отсоединить журнал", command=self.clear_ledger)
        self.clear_button.grid(row=4, column=0, sticky="w")
        ttk.Label(frame, text="Журнал: укажите его собственные ID, не название папки проекта.",
                  wraplength=420, justify="left", style="ProjectCard.TLabel").grid(row=5, column=0, sticky="ew", pady=6)
        for index, (key, label, _, values) in enumerate(_FIELDS):
            row = 6 + 2 * index
            ttk.Label(frame, text=label, style="ProjectCard.TLabel").grid(row=row, column=0, sticky="w", pady=(6, 2))
            if values:
                field = ttk.Combobox(frame, textvariable=self.fields[key], values=values, width=1)
            else:
                field = ttk.Entry(frame, textvariable=self.fields[key], width=1)
            field.grid(row=row + 1, column=0, sticky="ew")
            self.controls.append((field, bool(values)))
        row = 6 + 2 * len(_FIELDS)
        self.check_button = ttk.Button(frame, text="Проверить условные ресурсы", style="ProjectPrimary.TButton", command=self.check)
        self.check_button.grid(row=row, column=0, sticky="w", pady=8)

    def _build_result(self, tk, ttk) -> None:
        self.result_card.rowconfigure(1, weight=1)
        self.result_card.columnconfigure(0, weight=1)
        area = ttk.Frame(self.result_card)
        area.grid(row=1, column=0, sticky="nsew", pady=6)
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        self.details = tk.Text(area, wrap="word", font="TkDefaultFont", width=1, height=12,
                               padx=8, pady=6, state="disabled", background="#fff", foreground="#202936")
        scroll = ttk.Scrollbar(area, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=scroll.set)
        self.details.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

    def _layout_cards(self) -> None:
        self.cards.columnconfigure(0, weight=1)
        self.conditions_card.grid(row=0, column=0, sticky="ew", padx=4, pady=4)
        self.result_card.grid(row=1, column=0, sticky="nsew", padx=4, pady=4)

    def refresh(self, ready: bool) -> None:
        self._ready = ready and self.project is not None
        enabled = self._ready and not self._picking
        for control, readonly in self.controls:
            control.configure(state=("readonly" if readonly else "normal") if enabled else "disabled")
        for button, allowed in ((self.policy_button, enabled), (self.ledger_button, enabled),
                                (self.clear_button, enabled and bool(self.ledger_path)),
                                (self.check_button, enabled and bool(self.policy_path))):
            button.configure(state="normal" if allowed else "disabled")

    def _render(self, message: str = "") -> None:
        text = message or (resource_text(self.observation) if self.observation is not None else
                           "Выберите локальную политику, пару модели и при желании существующий журнал. "
                           "Снимок не создаётся автоматически.\n\n" + _BOUNDARY)
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", text)
        self.details.configure(state="disabled")
        self.refresh(self._ready)

    def _edited(self, *_args) -> None:
        self._generation += 1
        self.observation = None
        self._render()

    def bind_project(self, project: Project | None) -> None:
        self.project = project
        self.policy_path = self.ledger_path = ""
        self.policy_label.set("Политика не выбрана")
        self.ledger_label.set("Журнал не выбран")
        for key, _, default, _ in _FIELDS:
            self.fields[key].set(default)
        self._edited()

    def _pick_policy(self) -> str:
        from tkinter import filedialog

        value = filedialog.askopenfilename(parent=self.root, title="Локальная политика моделей",
                                           filetypes=(("JSON", "*.json"), ("Все файлы", "*")))
        return value if isinstance(value, str) else ""

    def _pick_ledger(self) -> str:
        from tkinter import filedialog

        value = filedialog.askdirectory(parent=self.root, mustexist=True, title="Личная локальная папка журнала")
        return value if isinstance(value, str) else ""

    def _choose(self, policy: bool) -> None:
        if not self._ready or self._picking:
            return
        generation = self._generation
        self._picking = True
        self.refresh(self._ready)
        try:
            path = self.pick_policy() if policy else self.pick_ledger()
        except Exception:  # noqa: BLE001 - picker errors must not expose local details.
            path = ""
        finally:
            self._picking = False
            self.refresh(self._ready)
        if not path or not self._ready or generation != self._generation:
            return
        if policy:
            self.policy_path = path
            self.policy_label.set(path)
        else:
            self.ledger_path = path
            self.ledger_label.set(path)
        self._edited()

    def clear_ledger(self) -> None:
        if self._ready and not self._picking:
            self.ledger_path = ""
            self.ledger_label.set("Журнал не выбран")
            self._edited()

    def _request(self, project: Project) -> ResourceRequest:
        values = {key: field.get().strip() for key, field in self.fields.items()}
        snapshot = SnapshotSelection(self.ledger_path, values["journal_project"], values["journal_task"],
                                     values["journal_period"]) if self.ledger_path else None
        return ResourceRequest(project, self.policy_path, values["risk"], ManualChoice(values["model"], values["effort"]),
                               _spent(values["spent"]), snapshot)

    def check(self) -> None:
        if not self._ready or self._picking or self.project is None or not self.policy_path:
            return
        self._generation += 1
        generation = self._generation
        self.observation = None
        try:
            request = self._request(self.project)
        except ValueError:
            self._render("Не удалось проверить ввод. Укажите модель, уровень и расход (число или «неизвестно»).")
            return
        self._render("Читаю текущую политику и выбранный журнал…")
        self.start(partial(observe_resources, request), partial(self._finished, generation),
                   failure=partial(self._failed, generation))

    def _finished(self, generation: int, value: ResourceObservation) -> None:
        if generation == self._generation and self.project == value.request.project:
            self.observation = value
            self._render()
        self.changed()

    def _failed(self, generation: int, _message: str) -> None:
        if generation == self._generation:
            self._render("Не удалось подтвердить локальную проверку. Проверьте политику, формат суммы "
                         "и ID журнала.\n\n" + _BOUNDARY)
        self.changed()
