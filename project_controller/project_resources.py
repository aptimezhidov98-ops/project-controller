"""Explicit read-only observations of model policy and a simulated ledger."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from .declared_model_policy import (
    DATA_CLASSES,
    VERSION_FIELD,
    DeclaredChoice,
    DeclaredPolicySelection,
)
from .model_policy import (
    ModelPolicyLoadError,
    PolicyLimits,
    PolicyLimitsError,
    load_model_policy,
    parse_policy_limits,
)
from .project_plan_view import require_project_available
from .recommendation import EFFORT_ORDER, TASK_MINIMUM, ManualChoice, evaluate_policy
from .reservation_snapshot import SnapshotSelection, observe_snapshot
from .task_plan import is_task_id
from .workspace_presentation import hint_button
from .workspace_store import Project, WorkspaceError

if TYPE_CHECKING:
    import tkinter
    from tkinter import ttk

_STANDARD_POLICY_LIMITS = "стандартный (1 МиБ / 128)"
_BOUNDARY = ("Все суммы — условные единицы. Отдельная оценка ревью не включена. "
             "Разрешение на исполнение не оценено; ничего не резервируется и не запускается.")
_PAIRED_BOUNDARY = ("Все суммы — условные оценки из конфигурации политики; реальные расходы не оценены. "
                    "Независимость ревью не оценена. Доступность провайдера не оценена. "
                    "Разрешение на исполнение не оценено; ничего не резервируется и не запускается.")
_MANUAL_MODE = "Одна модель (ручной выбор)"
_PAIRED_MODE = "Работа + независимое ревью (оценка)"
_LEGACY_PROFILE = "Обычная (v1)"
_DECLARED_PROFILE = "Заявленные пары (v2)"
_LOCAL_ONLY = "Только локальные"
_ALLOW_CLOUD = "Допустить облачные для открытых данных"
_DECLARED_FIELDS = frozenset(("data_class", "placement"))
_MANUAL_FIELDS = frozenset(("model", "effort", "journal_project", "journal_task", "journal_period"))
_SCOPES = {"task": "Задача", "project": "Проект", "period": "Период"}
_PAIRED_REASON = {
    "Lowest configured cost for each role; the combined estimate fits all three reported balances.":
        "Наименее затратные пары по политике; совместная оценка укладывается во все три заявленных остатка.",
    "No declared available worker pair meets the minimum effort.":
        "Нет заявленной доступной пары для работы с нужным уровнем.",
    "No declared available review pair meets the minimum effort.":
        "Нет заявленной доступной пары для ревью с нужным уровнем.",
    "Reported spending is unknown; the remaining budget cannot be determined.":
        "Указанный расход неизвестен; расчётный остаток не определён.",
    "Reported spending is unknown for these scopes: ": "Указанный расход неизвестен для областей: ",
    "Reported spending exceeds the total budget for these scopes: ": "Указанный расход превышает лимит областей: ",
    "The combined configured estimate exceeds the remaining budget for: ":
        "Совместная оценка превышает расчётный остаток для областей: ",
}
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
_DECLARED_REASON = {
    "not_listed": "Такого точного сочетания модели и уровня в политике нет.",
    "unavailable": "Пара отмечена в политике как недоступная.",
    "availability_unknown": "Заявленная доступность пары неизвестна.",
    "below_declared_level": "Заявленный уровень пары ниже требуемого порога.",
    "capability_not_declared": "Для пары не заявлена возможность работы с таким типом задачи.",
    "role_not_declared": "Для пары не заявлена нужная роль.",
    "location_unknown": "Заявленное место работы пары неизвестно.",
    "location_disallowed": "Место работы пары вне выбранной области оценки.",
    "data_not_declared": "Выбранный класс данных не заявлен для пары.",
    "data_unknown": "Возможность работы с неизвестным классом данных не заявлена.",
    "unknown_estimate": "Условная оценка пары неизвестна.",
    "outside_budget": "Условная оценка не укладывается хотя бы в один заявленный остаток.",
    "budget_unknown": "Не все заявленные остатки подтверждены; расчётная оценка недостаточна.",
    "budget_overspent": "Указанный расход превышает заявленный лимит.",
    "compatible": "Точное сочетание соответствует заявленным ограничениям и указанному бюджету.",
    "no_worker": "Нет подходящей заявленной пары для работы с известной оценкой.",
    "no_reviewer": "Нет подходящей заявленной пары для ревью с известной оценкой.",
    "suggested": "Минимальная известная условная оценка подходящих заявленных пар.",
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
_POLICY_LOAD_RU = {
    "size": "Превышен выбранный предел размера политики. Укажите подходящий расширенный предел.",
    "depth": "Превышен выбранный предел вложенности JSON. Укажите подходящий расширенный предел.",
    "path": "Выберите явный абсолютный локальный путь политики.",
    "not_regular": "Выберите обычный локальный файл политики без ссылки на другой файл.",
    "changed": "Файл политики изменился во время чтения. Повторите проверку.",
    "missing": "Файл политики не найден.",
    "access": "Не удалось получить доступ к файлу политики.",
    "encoding": "Неверная кодировка политики; требуется UTF-8.",
    "duplicate": "В JSON политики повторяется ключ.",
    "constant": "JSON политики содержит недопустимое числовое значение.",
    "json": "Некорректный JSON политики.",
    "decoder_depth": "Вложенность JSON превышает возможности декодера.",
    "schema": "Некорректная структура модели или бюджета в политике.",
    "resource": "Недостаточно ресурсов для чтения или оценки выбранной политики.",
}
_FIELDS = (
    ("mode", "Режим оценки", _MANUAL_MODE, (_MANUAL_MODE, _PAIRED_MODE)),
    ("risk", "Тип задачи", "development", tuple(TASK_MINIMUM)),
    ("policy_profile", "Профиль политики", _LEGACY_PROFILE, (_LEGACY_PROFILE, _DECLARED_PROFILE)),
    ("data_class", "Класс данных v2 (public / private / unknown)", "unknown", DATA_CLASSES),
    ("placement", "Место работы v2", _LOCAL_ONLY, (_LOCAL_ONLY, _ALLOW_CLOUD)),
    ("policy_limits", "Предел политики (байты, глубина)", _STANDARD_POLICY_LIMITS, ()),
    ("review_minimum_effort", "Минимальный уровень ревью", "high", tuple(EFFORT_ORDER)),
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
    choice: ManualChoice | DeclaredChoice | None
    spent: int | None
    snapshot: SnapshotSelection | None
    review_minimum_effort: str | None = None
    limits: PolicyLimits = PolicyLimits()
    declared_selection: DeclaredPolicySelection | None = None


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
    """Reuse the CLI's policy evaluation, with an optional ledger only for manual choice."""
    require_project_available(request.project)
    path = request.policy_path
    if request.task_type not in TASK_MINIMUM:
        raise ValueError("Expected a known task type.")
    snapshot = request.snapshot
    minimum = request.review_minimum_effort
    selection = request.declared_selection
    if selection is not None and not isinstance(selection, DeclaredPolicySelection):
        raise ValueError("Invalid declared policy resource selection.")
    choice_type = DeclaredChoice if selection is not None else ManualChoice
    if minimum is not None:
        if not isinstance(minimum, str) or minimum not in EFFORT_ORDER or request.choice is not None or snapshot is not None:
            raise ValueError("Invalid paired resource selection.")
    elif not isinstance(request.choice, choice_type):
        raise ValueError("Expected a manual model choice.")
    if snapshot is not None and (not Path(snapshot.directory).is_absolute()
                                 or not all(map(is_task_id, (snapshot.project, snapshot.task, snapshot.period)))):
        raise ValueError("Invalid selected ledger scope.")
    policy = load_model_policy(path, limits=request.limits, gui=True)
    try:
        checked = evaluate_policy(request.task_type, policy, spent=request.spent, all_budgets=True,
                                  check_pair=request.choice, review_minimum_effort=minimum, declared_selection=selection)
    except ValueError as error:
        raise ModelPolicyLoadError("schema") from error
    except MemoryError as error:
        raise ModelPolicyLoadError("resource") from error
    report = dict(checked.report)
    if snapshot is not None:
        report["reservation_snapshot"] = observe_snapshot(snapshot, checked)
    require_project_available(request.project)
    return ResourceObservation(request, datetime.now(timezone.utc).isoformat(timespec="seconds"), report)


def _observe_for_panel(request: ResourceRequest) -> ResourceObservation:
    try:
        return observe_resources(request)
    except ModelPolicyLoadError as error:
        # Only known, safe localized policy reasons pass the existing worker
        # error channel; don't expose paths, JSON, or arbitrary exceptions.
        raise WorkspaceError(_POLICY_LOAD_RU[error.reason]) from error


def _amount(value: object) -> str:
    return str(value) if type(value) is int else "неизвестно"


def _policy_text(report: dict[str, object]) -> str:
    status = _POLICY_STATUS[str(report["status"])]
    reason = str(report["reason"])
    if report.get(VERSION_FIELD) == 2:
        reason = _DECLARED_REASON.get(str(report.get("reason_code")), reason)
    return (f"Проверка политики · {status}\n"
            f"{report['model']} / {report['effort']} · минимум {report['minimum_effort']}\n"
            f"Оценка пары: {_amount(report['cost'])}\n"
            f"{_POLICY_REASON.get(reason, reason)}\n\n" + _budgets_text(report))


def _budgets_text(report: dict[str, object]) -> str:
    text = "Лимиты и указанный расход (из политики и введённого значения)\n"
    budgets = report["budgets"]
    if isinstance(budgets, dict):
        for key, label in _SCOPES.items():
            scope = budgets[key]
            text += (f"{label}: лимит {_amount(scope['budget'])}; "
                     f"Указанный расход: {_amount(scope['spent'])}; "
                     f"расчётный остаток {_amount(scope['remaining_budget'])}.\n")
    return text + f"Наименьший расчётный остаток: {_amount(report['effective_remaining_budget'])}.\n"


def _paired_text(report: dict[str, object]) -> str:
    suggested = report["status"] == "suggested"
    status = "Совместная оценка укладывается в заявленные остатки" if suggested else "Требуется ручное решение"
    text = (f"Работа и ревью · {status}\n"
            f"Минимум работы: {report['worker_minimum_effort']}; "
            f"запрошенный минимум ревью: {report['requested_review_minimum_effort']}; "
            f"применённый минимум ревью: {report['review_minimum_effort']}.\n")
    worker, reviewer = report["worker"], report["reviewer"]
    if suggested and isinstance(worker, dict) and isinstance(reviewer, dict):
        for label, pair in (("Работа", worker), ("Ревью", reviewer)):
            text += f"{label}: {pair['model']} / {pair['effort']} · оценка {_amount(pair['estimated_cost'])}\n"
    else:
        text += "Пары не предложены.\n"
    reason = str(report["reason"])
    if report.get(VERSION_FIELD) == 2:
        reason = _DECLARED_REASON.get(str(report.get("reason_code")), reason)
    for original, translated in _PAIRED_REASON.items():
        reason = reason.replace(original, translated)
    for key, label in _SCOPES.items():
        reason = reason.replace(key, label.lower())
    return (text + f"Минимальная совместная оценка: {_amount(report['minimum_combined_estimated_cost'])}\n"
            + reason + "\n\n" + _budgets_text(report))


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


def _declared_context(report: dict[str, object]) -> str:
    if report.get(VERSION_FIELD) != 2:
        return ""
    locations = report["allowed_locations"]
    assert isinstance(locations, list)
    scope = ", ".join({"local": "локальные", "cloud": "облачные"}[item] for item in locations)
    text = (f"Заявленные пары v2 · класс данных: {report['data_class']}; область оценки: {scope}.\n"
            "Фактические расходы и качество возможностей не оценены.\n")
    pairs = (("Работа", report.get("worker")), ("Ревью", report.get("reviewer"))) if (
        report.get("mode") == "work_and_review") else (("Пара", report.get("declared_pair")),)
    for role, pair in pairs:
        if isinstance(pair, dict):
            text += f"{role}: заявленный уровень {pair['declared_level']}, место {pair['location']}.\n"
    shortfalls = report.get("reported_shortfall_scopes")
    if isinstance(shortfalls, list) and shortfalls:
        text += "Известная нехватка по заявленным остаткам: " + ", ".join(_SCOPES[key] for key in shortfalls) + ".\n"
    overspent = report.get("reported_overspent_scopes")
    if isinstance(overspent, list) and overspent:
        text += "Заявленный расход превышает лимит: " + ", ".join(_SCOPES[key] for key in overspent) + ".\n"
    compatibility = report.get("compatibility_reason_code")
    if compatibility is not None and compatibility != report.get("reason_code"):
        reason = _DECLARED_REASON.get(str(compatibility), str(report.get("compatibility_reason")))
        text += "Дополнительное ограничение пары: " + reason + "\n"
    if report.get("mode") == "manual_pair_check":
        text += "Доступность провайдера не оценена.\n"
    return text + "\n"


def resource_text(value: ResourceObservation) -> str:
    header = f"Снимок на {value.observed_at}; изменения не отслеживаются.\n\n" + _declared_context(value.report)
    if value.request.review_minimum_effort is not None:
        return (header + _paired_text(value.report) + "\nЖурнал не используется в этом режиме; "
                "показаны только заявленные остатки.\n\n" + _PAIRED_BOUNDARY)
    return header + _policy_text(value.report) + "\n" + _ledger_text(value.report) + "\n\n" + _BOUNDARY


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
        self.controls: dict[str, tuple[ttk.Entry, bool]] = {}
        self._build(tk, ttk, parent)
        for field in self.fields.values():
            field.trace_add("write", self._edited)
        self._render()

    def _build(self, tk, ttk, frame) -> None:
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        ttk.Label(frame, text="Лимиты (оценка)", style="ProjectTitle.TLabel").grid(sticky="w")
        hint_button(tk, ttk, frame, self.root, "Лимиты (оценка)",
                    "Условная оценка по локальной политике и указанному расходу: одна выбранная модель "
                    "с необязательным журналом или работа вместе с ревью по заявленным остаткам. "
                    "Стандартный предел политики: 1 МиБ и глубина 128. Для расширенного режима введите два "
                    "целых числа через пробел (байты и глубина), например 2097152 256. "
                    "Неизвестный расход не равен нулю. Для v2 выбираются заявленные пары, класс данных и место; "
                    "имя уровня можно ввести точно как в политике. Реальные тарифы и разрешение на запуск не оцениваются.").grid(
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
            self.controls[key] = (field, bool(values))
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

    def _paired(self) -> bool:
        return self.fields["mode"].get() == _PAIRED_MODE

    def refresh(self, ready: bool) -> None:
        self._ready = ready and self.project is not None
        enabled = self._ready and not self._picking
        paired = self._paired()
        declared = self.fields["policy_profile"].get() == _DECLARED_PROFILE
        for key, (control, readonly) in self.controls.items():
            allowed = (enabled and (key not in _MANUAL_FIELDS if paired else key != "review_minimum_effort")
                       and (declared or key not in _DECLARED_FIELDS))
            if key == "effort" and declared:
                readonly = False  # Exact labels need not be low/medium/high.
            control.configure(state=("readonly" if readonly else "normal") if allowed else "disabled")
        ledger_enabled = enabled and not paired
        for button, allowed in ((self.policy_button, enabled), (self.ledger_button, ledger_enabled),
                                (self.clear_button, ledger_enabled and bool(self.ledger_path)),
                                (self.check_button, enabled and bool(self.policy_path))):
            button.configure(state="normal" if allowed else "disabled")

    def _render(self, message: str = "") -> None:
        default = ("Выберите локальную политику, тип задачи и минимальный уровень ревью. "
                   "Журнал не используется в этом режиме; учитываются только заявленные остатки. "
                   "Снимок не создаётся автоматически.\n\n" + _PAIRED_BOUNDARY if self._paired() else
                   "Выберите локальную политику, пару модели и при желании существующий журнал. "
                   "Снимок не создаётся автоматически.\n\n" + _BOUNDARY)
        text = message or (resource_text(self.observation) if self.observation is not None else default)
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
        if not self._ready or self._picking or (not policy and self._paired()):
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
        if self._ready and not self._picking and not self._paired():
            self.ledger_path = ""
            self.ledger_label.set("Журнал не выбран")
            self._edited()

    @staticmethod
    def _declared_selection(values: dict[str, str]) -> DeclaredPolicySelection | None:
        profile = values["policy_profile"]
        if profile == _LEGACY_PROFILE:
            return None
        placement = values["placement"]
        if profile != _DECLARED_PROFILE or placement not in (_LOCAL_ONLY, _ALLOW_CLOUD):
            raise ValueError("Invalid model policy profile or advisory location.")
        return DeclaredPolicySelection(values["data_class"], placement == _ALLOW_CLOUD)

    def _request(self, project: Project) -> ResourceRequest:
        values = {key: field.get().strip() for key, field in self.fields.items()}
        declared = self._declared_selection(values)
        selected = values["policy_limits"]
        limits = PolicyLimits() if selected in ("", _STANDARD_POLICY_LIMITS) else parse_policy_limits(selected.split())
        if values["mode"] == _PAIRED_MODE:
            minimum = values["review_minimum_effort"]
            if minimum not in EFFORT_ORDER:
                raise ValueError("Invalid review minimum effort.")
            return ResourceRequest(project, self.policy_path, values["risk"], None, _spent(values["spent"]), None,
                                   minimum, limits, declared)
        if values["mode"] != _MANUAL_MODE:
            raise ValueError("Invalid resource mode.")
        snapshot = SnapshotSelection(self.ledger_path, values["journal_project"], values["journal_task"],
                                     values["journal_period"]) if self.ledger_path else None
        choice = (DeclaredChoice(self.fields["model"].get(), self.fields["effort"].get())
                  if declared is not None else ManualChoice(values["model"], values["effort"]))
        return ResourceRequest(project, self.policy_path, values["risk"], choice, _spent(values["spent"]),
                               snapshot, limits=limits, declared_selection=declared)

    def check(self) -> None:
        if not self._ready or self._picking or self.project is None or not self.policy_path:
            return
        self._generation += 1
        generation = self._generation
        self.observation = None
        try:
            request = self._request(self.project)
        except PolicyLimitsError:
            self._render("Не удалось проверить предел политики. Оставьте стандартный вариант или введите два "
                         "целых числа: не менее 1048576 байт и глубины 128 (например 2097152 256).")
            return
        except ValueError:
            self._render("Не удалось проверить ввод. Укажите минимальный уровень ревью и расход (число или «неизвестно»)."
                         if self._paired() else "Не удалось проверить ввод. Укажите модель, уровень и расход (число или «неизвестно»).")
            return
        self._render("Читаю текущую политику для совместной оценки…" if self._paired() else
                     "Читаю текущую политику и выбранный журнал…")
        self.start(partial(_observe_for_panel, request), partial(self._finished, generation),
                   failure=partial(self._failed, generation))

    def _finished(self, generation: int, value: ResourceObservation) -> None:
        if generation == self._generation and self.project == value.request.project:
            self.observation = value
            self._render()
        self.changed()

    def _failed(self, generation: int, message: str) -> None:
        if generation == self._generation:
            if message not in _POLICY_LOAD_RU.values():
                message = ("Проверьте политику и формат суммы." if self._paired() else
                           "Проверьте политику, формат суммы и ID журнала.")
            boundary = _PAIRED_BOUNDARY if self._paired() else _BOUNDARY
            self._render("Не удалось подтвердить локальную проверку. " + message + "\n\n" + boundary)
        self.changed()
