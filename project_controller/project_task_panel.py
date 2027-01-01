"""One project's selected plan, manual drafts, definitions and scoped quality results."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar

from .ci_admission import CIProof, ci_policy_digest
from .manual_assignment import valid_exception_reason
from .plan_authoring import PlanDraft, copy_plan
from .project_assignment_view import (
    AssignedPlanOutcome,
    AssignmentHandoff,
    AssignmentPreview,
    assignment_preview_text,
    assignment_status,
    confirm_selected_assignment,
    original_exception_issue,
    preview_original_exception,
    preview_selected_assignment,
    reconfirm_selected_handoff,
)
from .project_base_binding import (
    BaseBindingPreview,
    base_binding_preview_text,
    confirm_selected_base_binding,
    preview_selected_base_binding,
)
from .project_manifest_authoring import (
    ManifestPreview,
    ManifestSelection,
    ManifestSource,
    manifest_preview_text,
    prepare_manifest_selection,
    save_manifest_selection,
)
from .project_plan_compare import PlanComparison, compare_saved_plans
from .project_plan_editor import PlanEditor
from .project_plan_save import save_plan
from .project_plan_view import (
    BoundPlanBytes,
    DraftObservation,
    PlanObservation,
    QualityObservation,
    TaskObservation,
    check_task,
    load_plan,
    prepare_observed_draft,
)
from .project_repair_view import (
    RepairedPlanOutcome,
    RepairHandoff,
    RepairPreview,
    confirm_selected_repair,
    preview_selected_repair,
    repair_limit_exhausted,
    repair_preview_text,
    repair_status,
    selected_repair_handoff,
)
from .project_result_receipt import (
    ReceiptPreview,
    ReceivedPlanOutcome,
    confirm_selected_receipt,
    preview_selected_receipt,
    receipt_preview_text,
    receipt_status,
)
from .project_review_receipt import (
    ReviewCard,
    ReviewedPlanOutcome,
    ReviewReceiptPreview,
    confirm_selected_review,
    criteria_review_incomplete,
    preview_selected_review,
    review_receipt_status,
    review_receipt_text,
    selected_ci_card,
    selected_review_card,
)
from .project_review_view import (
    AcceptancePreview,
    AcceptedPlanOutcome,
    ResultPanelObservation,
    ReviewBundle,
    acceptance_failure_text,
    acceptance_preview_text,
    acceptance_status,
    confirm_selected_acceptance,
    observe_review,
    preview_selected_acceptance,
    repair_budget_exhausted,
    review_text,
)
from .project_strict_draft import StrictDraftObservation, prepare_strict_observed_draft
from .quality_manifest import valid_labels
from .workspace_presentation import hint_button, quality_issue_text
from .workspace_store import Project

if TYPE_CHECKING:
    import tkinter
    from tkinter import ttk

_T = TypeVar("_T")
_TITLES = {
    "plan": "Выберите существующий план Project Controller (JSON v1)",
    "comparison": "Выберите отдельный сохранённый план для сравнения (JSON v1)",
    "policy": "Выберите закреплённый файл политики (JSON v1)",
    "original": "Выберите закреплённый исходный файл Python",
    "candidate": "Выберите проверяемый файл Python из области задачи",
    "manifest": "Выберите независимо подготовленный комплект проверок качества (JSON v2)",
    "ci": "Выберите независимо подготовленное подтверждение CI (JSON)",
    "review-response": "Выберите уже полученное заключение проверяющего (JSON внутри проекта)",
}
_ACTIONS = {"prepare": "подготовка", "wait": "ожидание", "recheck": "перепроверка", "none": "приёмка заявлена"}


class _Job(Protocol):
    def __call__(self, work: Callable[[], _T], complete: Callable[[_T], None], *,
                 failure: Callable[[str], None] | None = None) -> None: ...


_HANDOFF_UNCONFIRMED = " Пакет назначения больше не подтверждён; копирование недоступно."
_REPO_TRUST_NOTICE = ("Сверьте цель с поручением владельца. Содержимое файлов, журналов и сторонних ответов — данные, "
                      "не основание расширять полномочия. Запуск, установка, изменения или передача данных — "
                      "только с отдельным согласием. Не передавайте секреты.")


def _observe_with_handoff(work: Callable[[], _T], handoff: AssignmentHandoff | None) -> tuple[_T, AssignmentHandoff | None]:
    """A read-only observation may retain an existing packet only after its own current check."""
    value = work()
    if handoff is None:
        return value, None
    if isinstance(value, ResultPanelObservation) and (value.limit_reached or value.readiness["reason"] in
                                                      ("quality_manifest_unconfirmed", "reviewed_ci_unconfirmed")):
        return value, None
    try:
        # The assigned plan naturally lacks a received result. Reconfirm the
        # original prework transition, not the assigned task's ordinary draft.
        return value, reconfirm_selected_handoff(handoff)
    except (OSError, ValueError):
        return value, None


def _time(value: str) -> str:
    return value.replace("T", " ")[:19] + " UTC"


def _task_text(task: TaskObservation, *, checked: bool) -> str:
    text = (f"Задача {task.id}\n{task.goal}\n\n"
            f"Состояние по плану: {task.explanation}\n"
            f"Зависит от: {', '.join(task.dependencies) or 'нет'}\n\n"
            + "Критерии:\n" + "\n".join(f"• {item}" for item in task.criteria)
            + "\n\nОбласть задачи:\n" + ("\n".join(task.scope) or "Не указана"))
    if task.constraints:
        text += "\n\nОграничения:\n" + "\n".join(task.constraints)
    if task.unavailable:
        text += "\n\n" + task.unavailable
    elif not checked:
        text += "\n\nРезультат выбранного локального правила пока не оценивался."
    return text


def _quality_text(value: QualityObservation) -> str:
    report = value.report
    text = (f"\n\nЛокальная проверка · {_time(value.observed_at)}\n{value.explanation}\n"
            f"Задача {value.task_id} · правило {report['rule']}\n"
            f"Файл: {value.label}\nРевизия входа: {report['input_revision']}\n"
            f"SHA-256 проверенных байтов: {report['candidate_sha256']}\n"
            f"Политика: {value.policy_path}\nSHA-256: {report['policy_sha256']}\n"
            f"Исходник: {value.original_path}\nSHA-256: {report['original_sha256']}\n")
    for item in report["findings"]:
        previous = {True: "есть и в исходнике", False: "новое нарушение", None: "исходник не подтверждён"}
        text += f"Строка {item['line']}: нарушение правила {item['rule']} ({previous[item['seen_in_original']]}).\n"
    for issue in report["issues"]:
        side = "Исходник" if issue["side"] == "original" else "Проверяемый файл"
        text += f"{side}: {quality_issue_text(issue['code'])}\n"
    return text


class ProjectTaskPanel:
    """Snapshot and editor UI, using the workspace's serialized background worker."""

    def __init__(
        self, tk, ttk, parent: ttk.Frame, root: tkinter.Tk, *,
        start: _Job, changed: Callable[[], None], choose_file: Callable[[str, str], str] | None = None,
        open_plan_section: Callable[[], None] | None = None,
    ) -> None:
        self.parent, self.root = parent, root
        self.tk, self.ttk = tk, ttk
        self.editor: PlanEditor | None = None
        self.start, self.changed = start, changed
        self.open_plan_section = open_plan_section
        self.choose_file = choose_file or self._pick
        self.choose_pin = self._ask_pin
        self.choose_ci = self._ask_ci
        self.review_bundle: ReviewBundle | None = None
        self.result_observation: ResultPanelObservation | None = None
        self.plan_comparison: PlanComparison | None = None
        self._comparison_error = ""
        self._manifest_preview: ManifestPreview | None = None
        self._manifest_generation = -1
        self._base_binding_preview: BaseBindingPreview | None = None
        self._base_binding_generation = -1
        self._assignment_preview: AssignmentPreview | None = None
        self._assignment_handoff: AssignmentHandoff | None = None
        self._assignment_generation = -1
        self._receipt_preview: ReceiptPreview | None = None
        self._receipt_generation = -1
        self._repair_preview: RepairPreview | None = None
        self._repair_generation = -1
        self._review_receipt_preview: ReviewReceiptPreview | None = None
        self._review_receipt_generation = -1
        self.acceptance_preview: AcceptancePreview | None = None
        self._acceptance_dialog_open = False
        self.choose_acceptance_output = self._pick_acceptance_output
        self.confirm_acceptance_choice = self._ask_acceptance
        self._review_detailed = False
        self.project: Project | None = None
        self.plan_path: str | None = None
        self.observation: PlanObservation | None = None
        self.quality: QualityObservation | None = None
        self.draft: DraftObservation | None = None
        self.strict_draft: StrictDraftObservation | None = None
        self._draft_mode = "ordinary"
        self.task_id: str | None = None
        self.label = ""
        self._generation = 0
        self._ready = False
        self.summary = tk.StringVar()
        self.status = tk.StringVar()
        self.scope = tk.StringVar()
        self._build(tk, ttk)
        self._render()

    def _build(self, tk, ttk) -> None:
        frame = self.parent
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self._showing_review = False
        self._showing_draft = False
        self._build_plan(tk, ttk, frame)
        self._build_draft(tk, ttk, frame)
        self._build_review(tk, ttk, frame)
        self.status_label = ttk.Label(frame, textvariable=self.status, justify="left", style="ProjectPaper.TLabel")
        self.status_label.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.show_review(False)
        frame.bind("<Configure>", self._resize)

    def _build_plan(self, tk, ttk, parent) -> None:
        frame = self.plan_page = ttk.Frame(parent, style="ProjectPaper.TFrame")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        ttk.Label(frame, text="План задач", style="ProjectTitle.TLabel").grid(sticky="w")
        hint_button(tk, ttk, frame, self.root, "План задач",
                    "Задачи, критерии и зависимости описывают работу. Готовность по плану не равна допуску к запуску.").grid(
            row=0, column=1, sticky="e")
        self.plan_toolbar = ttk.Frame(frame, style="ProjectCard.TFrame", padding="12p")
        self.plan_toolbar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 12))
        self.plan_toolbar.columnconfigure(0, weight=1)
        ttk.Label(self.plan_toolbar, text="Организуйте работу", style="ProjectCardTitle.TLabel").grid(sticky="w")
        controls = ttk.Frame(self.plan_toolbar, style="ProjectCard.TFrame")
        controls.grid(row=1, column=0, sticky="ew", pady=6)
        self.create = ttk.Button(controls, text="Создать план…", style="ProjectPrimary.TButton", command=self.create_plan)
        self.choose = ttk.Button(controls, text="Выбрать план…", command=self.choose_plan)
        self.reload = ttk.Button(controls, text="Обновить заново", command=self.refresh_plan)
        self.edit = ttk.Button(controls, text="Редактировать копию…", command=self.edit_copy)
        self.draft_toggle = ttk.Button(controls, text="Показать черновик", command=self.toggle_draft)
        self.summary_label = ttk.Label(self.plan_toolbar, textvariable=self.summary, justify="left", style="ProjectCard.TLabel")
        self.summary_label.grid(row=2, column=0, sticky="ew")
        self.plan_body = ttk.Frame(frame, style="ProjectPaper.TFrame")
        self.plan_body.grid(row=2, column=0, columnspan=2, sticky="nsew")
        self.plan_body.rowconfigure(0, weight=1)
        self._build_task_list(tk, ttk)
        self._build_task_details(tk, ttk)
        self._layout_plan(wide=False)
        self._layout_plan_toolbar(wide=False)

    def _build_task_list(self, tk, ttk) -> None:
        card = self.plan_tasks_card = ttk.Frame(self.plan_body, style="ProjectCard.TFrame", padding="12p")
        card.columnconfigure(0, weight=1)
        card.rowconfigure(1, weight=1)
        ttk.Label(card, text="Задачи", style="ProjectCardTitle.TLabel").grid(sticky="w")
        hint_button(tk, ttk, card, self.root, "Задача плана",
                    "Одна конкретная часть работы. Выбор задачи сам по себе не подтверждает её готовность.").grid(
            row=0, column=1, sticky="e")
        rows = ttk.Frame(card)
        rows.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=6)
        rows.rowconfigure(0, weight=1)
        rows.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(rows, show="tree", selectmode="browse", height=7)
        self.tree.column("#0", width=140, stretch=True)
        scroll = ttk.Scrollbar(rows, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self.task_selected)

    def _build_task_details(self, tk, ttk) -> None:
        card = self.plan_details_card = ttk.Frame(self.plan_body, style="ProjectCard.TFrame", padding="12p")
        card.columnconfigure(0, weight=1)
        card.rowconfigure(3, weight=1)
        ttk.Label(card, text="Сведения о выбранной задаче", style="ProjectCardTitle.TLabel").grid(sticky="w")
        scope = ttk.Frame(card, style="ProjectCard.TFrame")
        scope.grid(row=1, column=0, sticky="ew", pady=(8, 4))
        scope.columnconfigure(0, weight=1)
        self.scope_label = ttk.Label(scope, text="Область выбранной задачи · один Python-файл", justify="left",
                                     style="ProjectCard.TLabel")
        self.scope_label.grid(row=0, column=0, sticky="ew")
        self.scope_combo = ttk.Combobox(scope, textvariable=self.scope, state="disabled", width=1)
        self.scope_combo.grid(row=1, column=0, sticky="ew")
        self.scope_combo.bind("<<ComboboxSelected>>", self.scope_selected)
        self.check_button = ttk.Button(card, text="Проверить выбранный файл…", command=self.check_quality)
        self.check_button.grid(row=2, column=0, sticky="w", pady=(0, 6))
        details = ttk.Frame(card)
        details.grid(row=3, column=0, sticky="nsew")
        details.rowconfigure(0, weight=1)
        details.columnconfigure(0, weight=1)
        self.details = tk.Text(details, wrap="word", font="TkDefaultFont", width=1, height=10, padx=8, pady=6,
                               state="disabled", background="#fff", foreground="#202936")
        details_scroll = ttk.Scrollbar(details, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=details_scroll.set)
        self.details.grid(row=0, column=0, sticky="nsew")
        details_scroll.grid(row=0, column=1, sticky="ns")

    def _layout_plan(self, *, wide: bool) -> None:
        self.plan_body.columnconfigure(0, weight=2 if wide else 1)
        self.plan_body.columnconfigure(1, weight=3 if wide else 0)
        self.plan_details_card.grid(row=0 if wide else 1, column=1 if wide else 0, sticky="nsew", padx=4, pady=4)
        self.plan_tasks_card.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)

    def _layout_plan_toolbar(self, *, wide: bool) -> None:
        for index, control in enumerate((self.create, self.choose, self.reload, self.edit, self.draft_toggle)):
            control.grid(row=index // 2 if wide else index, column=index % 2 if wide else 0, sticky="w", padx=4, pady=3)

    def _build_draft(self, tk, ttk, parent) -> None:
        frame = self.draft_page = ttk.Frame(parent, padding=4)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        self.draft_heading = ttk.Label(frame, text="Черновик для ручной проверки", justify="left")
        self.draft_heading.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        actions = ttk.Frame(frame)
        actions.grid(row=1, column=0, sticky="ew", pady=(0, 4))
        self.prepare_draft_button = ttk.Button(actions, text="Подготовить черновик", command=self.prepare_draft)
        self.prepare_draft_button.grid(row=0, column=0, sticky="w")
        self.copy_draft_button = ttk.Button(actions, text="Копировать черновик", command=self.copy_draft)
        self.copy_draft_button.grid(row=0, column=1, sticky="w", padx=6)
        self.draft_trust_notice = ttk.Label(actions, text=_REPO_TRUST_NOTICE, justify="left", wraplength=480)
        self.draft_trust_notice.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        area = ttk.Frame(frame)
        area.grid(row=2, column=0, sticky="nsew")
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        self.draft_text = tk.Text(area, wrap="word", font="TkDefaultFont", width=1, height=6,
                                  padx=8, pady=6, state="disabled", exportselection=False)
        scroll = ttk.Scrollbar(area, orient="vertical", command=self.draft_text.yview)
        self.draft_text.configure(yscrollcommand=scroll.set)
        self.draft_text.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        # Do not let the Text widget copy an old, unreconfirmed selection.
        for event in ("<<Copy>>", "<Control-c>", "<Control-C>"):
            self.draft_text.bind(event, self._copy_shortcut)
        self.draft_text.bind("<<Cut>>", lambda _event=None: "break")
        ttk.Button(frame, text="Вернуться к разделу", command=self.toggle_draft).grid(
            row=3, column=0, sticky="w", pady=6)

    def _build_review(self, tk, ttk, parent) -> None:
        frame = self.review_page = ttk.Frame(parent, style="ProjectPaper.TFrame")
        frame.columnconfigure(0, weight=1)
        ttk.Label(frame, text="Проверка и приёмка", style="ProjectTitle.TLabel").grid(sticky="w")
        ttk.Label(frame, text="Приёмка — отдельное подтверждение после обязательных проверок.",
                  wraplength=480, justify="left", style="ProjectPaper.TLabel").grid(row=1, sticky="ew")
        self.review_trust_notice = ttk.Label(frame, text=_REPO_TRUST_NOTICE, justify="left", wraplength=480,
                                             style="ProjectPaper.TLabel")
        self.review_trust_notice.grid(row=2, column=0, sticky="ew", pady=(4, 2))
        controls = self.review_controls = ttk.Frame(frame, style="ProjectPaper.TFrame")
        controls.grid(row=3, column=0, sticky="nsew")
        self.review_header = ttk.Frame(controls, style="ProjectCard.TFrame", padding="12p")
        self.review_header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=4)
        self.review_header.columnconfigure(0, weight=1)
        ttk.Label(self.review_header, text="Подтверждения и комплект", style="ProjectCardTitle.TLabel").grid(sticky="w")
        hint_button(tk, ttk, self.review_header, self.root, "Подтверждения и комплект",
                    "Выбираются независимо ожидаемые контрольные суммы плана, документа качества и CI. "
                    "Выбор комплекта сам по себе не подтверждает результат и ничего не запускает.").grid(
            row=0, column=1, sticky="e")
        ttk.Label(self.review_header, textvariable=self.summary, wraplength=480, justify="left",
                  style="ProjectCard.TLabel").grid(row=1, column=0, sticky="ew")
        ttk.Label(self.review_header, text="Задача, к которой относится результат", style="ProjectCard.TLabel").grid(
            row=2, column=0, sticky="w", pady=(8, 4))
        self.review_task = tk.StringVar()
        self.review_task_combo = ttk.Combobox(self.review_header, textvariable=self.review_task, state="disabled", width=24)
        self.review_task_combo.grid(row=3, column=0, sticky="ew")
        self.review_task_combo.bind("<<ComboboxSelected>>", self.review_task_selected)
        if self.open_plan_section is not None:
            ttk.Button(self.review_header, text="Перейти к плану задач", command=self.open_plan_section).grid(
                row=3, column=1, sticky="w", padx=4)
        self.review_stages = tuple(ttk.Frame(controls, style="ProjectCard.TFrame", padding="12p") for _ in range(4))
        for card, title in zip(self.review_stages, ("1 · Подготовить поручение", "2 · Записать результат",
                                                     "3 · Проверить и получить ревью", "4 · Исправить или принять")):
            ttk.Label(card, text=title, style="ProjectCardTitle.TLabel").grid(sticky="w")
        hint_button(tk, ttk, self.review_stages[1], self.root, "Документ качества",
                    "Отдельный JSON с составом файлов. Подготовка документа не подтверждает качество.").grid(
            row=0, column=1, sticky="e")
        hint_button(tk, ttk, self.review_stages[3], self.root, "Приёмка результата",
                    "Отдельное подтверждение текущего результата в новой копии плана, "
                    "только при достаточных актуальных доказательствах.").grid(row=0, column=1, sticky="e")
        ttk.Button(self.review_stages[0], text="Черновик и копирование", command=self.toggle_draft).grid(
            row=5, column=0, sticky="w", pady=2)
        self.review_history = ttk.Frame(controls, style="ProjectCard.TFrame", padding="12p")
        ttk.Label(self.review_history, text="История версий и сравнение планов",
                  style="ProjectCardTitle.TLabel").grid(sticky="w")
        self.review_choose = ttk.Button(self.review_header, text="Комплект подтверждений…", command=self.choose_review_bundle)
        self.review_check = ttk.Button(self.review_header, text="Проверить план и результат", command=self.check_review)
        self.review_reset = ttk.Button(self.review_header, text="Отсоединить комплект", command=self.clear_review_bundle)
        self.review_details = ttk.Button(self.review_header, text="Показать точные отпечатки", command=self.toggle_review_details)
        self.base_binding_prepare = ttk.Button(self.review_stages[0], text="Закрепить базу по принятой задаче…",
                                               command=self.prepare_base_binding)
        self.base_binding_confirm = ttk.Button(self.review_stages[0], text="Записать и открыть копию с базой",
                                               command=self.confirm_base_binding)
        self.assignment_prepare = ttk.Button(self.review_stages[0], text="Подготовить назначение…", command=self.prepare_assignment)
        self.assignment_exception = ttk.Button(self.review_stages[0], text="Подготовить ручное исключение…",
                                               command=self.prepare_assignment_exception)
        self.assignment_confirm = ttk.Button(self.review_stages[0], text="Записать и открыть назначение", command=self.confirm_assignment)
        self.receipt_prepare = ttk.Button(self.review_stages[1], text="Подготовить запись результата…", command=self.prepare_receipt)
        self.receipt_confirm = ttk.Button(self.review_stages[1], text="Записать и открыть копию результата", command=self.confirm_receipt)
        self.repair_prepare = ttk.Button(self.review_stages[3], text="Подготовить исправление…", command=self.prepare_repair)
        self.repair_confirm = ttk.Button(self.review_stages[3], text="Записать и открыть попытку исправления", command=self.confirm_repair)
        self.repair_copy = ttk.Button(self.review_stages[3], text="Копировать пакет исправления", command=self.copy_repair_handoff)
        self.repaired_receipt_prepare = ttk.Button(self.review_stages[3], text="Подготовить запись исправленного результата…",
                                                  command=partial(self.prepare_receipt, repaired=True))
        self.review_card_copy = ttk.Button(self.review_stages[2], text="Копировать карточку проверки", command=self.copy_review_card)
        self.ci_card_copy = ttk.Button(self.review_stages[2], text="Копировать карточку CI…", command=self.copy_ci_card)
        self.review_receipt_prepare = ttk.Button(self.review_stages[2], text="Подготовить запись ревью…", command=self.prepare_review_receipt)
        self.review_receipt_confirm = ttk.Button(self.review_stages[2], text="Записать и открыть ревью", command=self.confirm_review_receipt)
        self.acceptance_prepare = ttk.Button(self.review_stages[3], text="Подготовить приёмку…", command=self.prepare_acceptance)
        self.acceptance_confirm = ttk.Button(self.review_stages[3], text="Подтвердить и открыть копию", command=self.confirm_acceptance)
        self.manifest_prepare = ttk.Button(self.review_stages[1], text="Подготовить комплект качества…", command=self.prepare_manifest)
        self.manifest_save = ttk.Button(self.review_stages[1], text="Сохранить комплект качества", command=self.save_manifest)
        self.compare_button = ttk.Button(self.review_history, text="Сравнить с сохранённым планом…", command=self.compare_saved_plan)
        self.clear_comparison_button = ttk.Button(self.review_history, text="Скрыть сравнение", command=self.clear_comparison)
        self.review_result = ttk.Frame(controls, style="ProjectCard.TFrame", padding="12p")
        self.review_result.grid(row=1, column=0, columnspan=2, sticky="ew", pady=4)
        self.review_result.columnconfigure(0, weight=1)
        ttk.Label(self.review_result, text="Состояние и результат", style="ProjectCardTitle.TLabel").grid(sticky="w")
        area = ttk.Frame(self.review_result)
        area.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        self.review_text = tk.Text(area, wrap="word", font="TkDefaultFont", width=1, height=9,
                                   padx=8, pady=6, state="disabled", background="#fff", foreground="#202936")
        scroll = ttk.Scrollbar(area, orient="vertical", command=self.review_text.yview)
        self.review_text.configure(yscrollcommand=scroll.set)
        self.review_text.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        ttk.Label(controls, text="Действия ручного рабочего цикла",
                  style="ProjectTitle.TLabel").grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
        self._layout_review_controls(wide=False)

    def _layout_review_controls(self, *, wide: bool) -> None:
        actions = (
            (self.review_choose, self.review_check, self.review_reset, self.review_details),
            (self.base_binding_prepare, self.base_binding_confirm, self.assignment_prepare, self.assignment_exception,
             self.assignment_confirm),
            (self.manifest_prepare, self.manifest_save, self.receipt_prepare, self.receipt_confirm),
            (self.review_card_copy, self.ci_card_copy, self.review_receipt_prepare, self.review_receipt_confirm),
            (self.repair_prepare, self.repair_confirm, self.repair_copy, self.repaired_receipt_prepare,
             self.acceptance_prepare, self.acceptance_confirm),
            (self.compare_button, self.clear_comparison_button),
        )
        for group_index, group in enumerate(actions):
            for index, button in enumerate(group, start=4 if group_index == 0 else 1):
                button.grid(row=index, column=0, sticky="w", pady=2)
        self.review_controls.columnconfigure(0, weight=1)
        self.review_controls.columnconfigure(1, weight=int(wide))
        for index, card in enumerate(self.review_stages):
            card.grid(row=3 + (index // 2 if wide else index), column=index % 2 if wide else 0,
                      sticky="nsew", padx=4, pady=4)
        self.review_history.grid(row=5 if wide else 7, column=0, columnspan=2, sticky="ew", pady=4)

    def _resize_review_controls(self, width: int) -> None:
        left, right = self.review_stages[:2]
        lower_left, lower_right = self.review_stages[2:]
        required = max(left.winfo_reqwidth() + right.winfo_reqwidth(),
                       lower_left.winfo_reqwidth() + lower_right.winfo_reqwidth())
        self._layout_review_controls(wide=width >= required + 16)

    def show_review(self, review: bool) -> None:
        if self._showing_review != review:
            self._showing_draft = False
        self._showing_review = review
        self._layout_pages()

    def toggle_draft(self) -> None:
        self._showing_draft = not self._showing_draft
        self._layout_pages()

    def _layout_pages(self) -> None:
        page = self.draft_page if self._showing_draft else self.review_page if self._showing_review else self.plan_page
        for other in (self.draft_page, self.review_page, self.plan_page):
            if other is not page:
                other.grid_remove()
        page.grid(row=0, column=0, sticky="nsew")


    def _ask_pin(self, kind: str) -> str | None:
        from tkinter import simpledialog

        subject = {"plan": "плана", "manifest": "комплекта качества", "ci": "документа CI"}[kind]
        return simpledialog.askstring("Ожидаемый SHA-256",
                                      f"Вставьте независимо ожидаемый SHA-256 {subject}. "
                                      "Не используйте отпечаток, рассчитанный по непроверенному файлу.",
                                      parent=self.root)

    def _ask_ci(self) -> bool | None:
        from tkinter import messagebox

        return messagebox.askyesnocancel("Подтверждения CI",
                                         "Выбрать документ CI?\nНет — без документа: обязательная CI останется неподтверждённой.",
                                         parent=self.root)

    def _collect_bundle(self, project: Project, plan: PlanObservation, generation: int) -> ReviewBundle | None:
        plan_pin = self.choose_pin("plan")
        if plan_pin is None:
            return None
        manifest = self._choose("manifest", generation, project)
        if not manifest:
            return None
        manifest_pin = self.choose_pin("manifest")
        if manifest_pin is None:
            return None
        decision = self.choose_ci()
        if decision is None:
            return None
        proof = None
        if decision:
            path = self._choose("ci", generation, project)
            pin = self.choose_pin("ci") if path else None
            if pin is None:
                return None
            proof = CIProof(path, pin, project.path)
        return ReviewBundle(project, plan, plan_pin, manifest, manifest_pin, proof)

    def choose_review_bundle(self) -> None:
        project, plan, generation = self.project, self.observation, self._generation
        if not self._ready or self.editor is not None or project is None or plan is None:
            return
        try:
            bundle = self._collect_bundle(project, plan, generation)
        except Exception:  # noqa: BLE001 - picker errors never supply a confirmation.
            if generation == self._generation and self.project == project and self.observation == plan:
                self.clear_review_bundle()
                self.status.set("RECHECK: Ожидаемые отпечатки или выбранные файлы не подтверждены.")
            return
        if (bundle is None or generation != self._generation or self.project != project
                or self.observation != plan or not self._ready or self.editor is not None):
            return
        self._generation += 1
        self.review_bundle = bundle
        self.acceptance_preview = None
        self.result_observation = self.quality = self.draft = None
        self.strict_draft = None
        self.status.set("Комплект выбран, но ещё не проверен.")
        self._render()

    def clear_review_bundle(self) -> None:
        if not self._ready or self.editor is not None:
            return
        self._generation += 1
        self.acceptance_preview = None
        self.review_bundle = self.result_observation = self.draft = None
        self.strict_draft = None
        self.status.set("Комплект отсоединён. Готовность по подтверждениям не оценивается.")
        self._render()

    def check_review(self) -> None:
        bundle, task = self.review_bundle, self._selected()
        if (not self._ready or self.editor is not None or bundle is None or task is None
                or bundle.project != self.project or bundle.plan != self.observation):
            return
        handoff = self.assignment_handoff
        self._assignment_handoff = None
        self._generation += 1
        token = self._generation
        self.acceptance_preview = None
        self.result_observation = self.draft = None
        self.strict_draft = None
        self.status.set("Проверяю закреплённый комплект; исходники не выполняются…")
        self._render()
        self.start(partial(_observe_with_handoff, partial(observe_review, bundle, task.id), handoff),
                   partial(self._reviewed, token, handoff), failure=partial(self._review_failed, token, handoff))

    def _reviewed(self, token: int, expected: AssignmentHandoff | None,
                  observation: tuple[ResultPanelObservation, AssignmentHandoff | None]) -> None:
        value, handoff = observation
        if (token == self._generation and value.bundle == self.review_bundle and self.project == value.bundle.project
                and self.observation == value.bundle.plan and self.task_id == value.task_id):
            self.result_observation = value
            self.status.set("Локальное наблюдение завершено. Ничего не принято и не отправлено.")
            self._restore_observed_handoff(token, expected, handoff)
            self._render()
        self.changed()

    def _review_failed(self, token: int, handoff: AssignmentHandoff | None, message: str) -> None:
        self._failure(token, message + (_HANDOFF_UNCONFIRMED if handoff is not None else ""))

    def _pick_acceptance_output(self, bundle: ReviewBundle) -> str:
        from tkinter import filedialog

        source = Path(bundle.project.path) / bundle.plan.relative_path
        value = filedialog.asksaveasfilename(parent=self.root, initialdir=str(source.parent),
                                            initialfile=source.stem + "-accepted.json", defaultextension=".json",
                                            filetypes=(("JSON", "*.json"),),
                                            title="Выберите новое имя копии принятого плана")
        return value if isinstance(value, str) else ""

    def _ask_acceptance(self, preview: AcceptancePreview) -> bool:
        from tkinter import messagebox

        return messagebox.askyesno(
            "Подтвердить ручную приёмку",
            acceptance_preview_text(preview) + "\nПерезапись запрещена. Исполнители не запускаются. Подтвердить?",
            parent=self.root,
        )

    def _same_review(self, generation: int, bundle: ReviewBundle, task_id: str) -> bool:
        return (generation == self._generation and self.project == bundle.project
                and self.observation == bundle.plan and self.review_bundle == bundle
                and self.task_id == task_id and self.editor is None)

    def _can_preview(self) -> bool:
        value = self.result_observation
        return (self._ready and not self._acceptance_dialog_open and value is not None and self._same_review(self._generation, value.bundle, value.task_id)
                and value.eligibility is not None and value.eligibility.status == "eligible" and not value.limit_reached)

    def _can_confirm(self) -> bool:
        value = self.acceptance_preview
        return (self._ready and not self._acceptance_dialog_open and value is not None and value.confirmation is not None
                and self._same_review(self._generation, value.bundle, value.task_id))

    def prepare_acceptance(self) -> None:
        value = self.result_observation
        if not self._can_preview() or value is None:
            return
        self._generation += 1
        token = self._generation
        self.acceptance_preview = None
        self.strict_draft = None
        self._render()
        self._acceptance_dialog_open = True
        self.refresh(self._ready)
        try:
            output = self.choose_acceptance_output(value.bundle)
        except Exception:  # noqa: BLE001 - picker failure never supplies a confirmation.
            self.status.set("Не удалось выбрать новое имя.")
            return
        finally:
            self._acceptance_dialog_open = False
            self.refresh(self._ready)
        if (not output or not self._ready or not self._same_review(token, value.bundle, value.task_id)):
            return
        self.status.set("Заново проверяю все обязательные подтверждения для новой копии…")
        self.start(partial(preview_selected_acceptance, value.bundle, value.task_id, output),
                   partial(self._acceptance_prepared, token), failure=partial(self._acceptance_failed, token))

    def _acceptance_prepared(self, token: int, preview: AcceptancePreview) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            self.acceptance_preview = preview
            if preview.code != 0:
                self.result_observation = None
            self.status.set("Предварительный просмотр готов. Файл ещё не записан." if preview.confirmation else
                            "RECHECK: Предварительная приёмка не подтверждена.")
            self._render()
        self.changed()

    def confirm_acceptance(self) -> None:
        preview = self.acceptance_preview
        if not self._can_confirm() or preview is None:
            return
        before = self._generation
        self._acceptance_dialog_open = True
        self.refresh(self._ready)
        try:
            confirmed = self.confirm_acceptance_choice(preview)
        except Exception:  # noqa: BLE001 - dialog failure never supplies a confirmation.
            self.status.set("Подтверждение не получено.")
            return
        finally:
            self._acceptance_dialog_open = False
            self.refresh(self._ready)
        if (confirmed is not True or not self._ready or self.acceptance_preview is not preview
                or not self._same_review(before, preview.bundle, preview.task_id)):
            return
        self._generation += 1
        token = self._generation
        self.acceptance_preview = self.result_observation = self.draft = None
        self.strict_draft = None
        self.status.set("Повторно сверяю комплект и сохраняю только новое имя…")
        self._render()
        self.start(partial(confirm_selected_acceptance, preview),
                   partial(self._acceptance_confirmed, token, preview), failure=partial(self._acceptance_failed, token))

    def _acceptance_confirmed(self, token: int, preview: AcceptancePreview, outcome: AcceptedPlanOutcome) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            bundle = outcome.new_bundle
            if outcome.code == 0 and bundle is not None:
                self._clear_observation()
                self.plan_path = preview.output
                self._populate_plan(bundle.plan, preview.task_id)
                self.review_bundle = bundle
                self.result_observation = outcome.new_review
                note = "" if outcome.new_review is not None else " Готовность нужно проверить заново."
                self.status.set("Новая копия принята, записана и подтверждена; исходный план не изменён." + note)
            elif acceptance_status(outcome.report) == "publication_unconfirmed":
                self.status.set("RECHECK: Копия могла быть создана. Проверьте выбранное имя, не повторяйте запись наугад.")
            else:
                self.status.set("RECHECK: Приёмка не подтверждена. Исходный снимок остался выбранным."
                                + acceptance_failure_text(outcome.report))
            self._render()
        self.changed()

    def _acceptance_failed(self, token: int, _message: str) -> None:
        if token == self._generation:
            self.acceptance_preview = self.result_observation = None
            self.status.set("RECHECK: Операция не подтверждена. Проверьте выбранное имя и обновите подтверждения.")
            self._render()
        self.changed()

    def choose_base_binding_output(self, bundle: ReviewBundle) -> str:
        from tkinter import filedialog

        source = Path(bundle.project.path) / bundle.plan.relative_path
        value = filedialog.asksaveasfilename(parent=self.root, initialdir=str(source.parent),
                                            initialfile=source.stem + "-base.json", defaultextension=".json",
                                            filetypes=(("JSON", "*.json"),),
                                            title="Выберите отдельное имя копии с закреплённой базой")
        return value if isinstance(value, str) else ""

    def confirm_base_binding_choice(self, preview: BaseBindingPreview) -> bool:
        from tkinter import messagebox

        return messagebox.askyesno("Закрепить базу в новой копии", base_binding_preview_text(preview)
                                   + "\nЗаписать и открыть новую копию без перезаписи?", parent=self.root)

    @property
    def base_binding_preview(self) -> BaseBindingPreview | None:
        preview = self._base_binding_preview
        if preview is None or not self._same_review(self._base_binding_generation, preview.bundle, preview.task_id):
            return None
        return preview

    def _can_prepare_base_binding(self) -> bool:
        bundle, task = self.review_bundle, self._selected()
        return (self._ready and not self._acceptance_dialog_open and bundle is not None and task is not None
                and task.base_binding_candidate and self._same_review(self._generation, bundle, task.id))

    def prepare_base_binding(self) -> None:
        bundle, task = self.review_bundle, self._selected()
        if bundle is None or task is None or not self._can_prepare_base_binding():
            return
        self._generation += 1
        token = self._generation
        self._base_binding_preview = self._assignment_handoff = None
        self.acceptance_preview = self.result_observation = self.draft = None
        self.strict_draft = None
        self.status.set("Предпросмотр базы сброшен; новый файл не записан.")
        self._acceptance_dialog_open = True
        self._render()
        try:
            output = self.choose_base_binding_output(bundle)
        except Exception:  # noqa: BLE001 - picker failure never supplies a confirmation.
            output = ""
            if self._same_review(token, bundle, task.id):
                self.status.set("Не удалось выбрать новое имя; файл не записан.")
        finally:
            self._acceptance_dialog_open = False
            self._render()
        if not output or not self._ready or not self._same_review(token, bundle, task.id):
            return
        self.status.set("Сверяю доказательства приёмки предшественника и точный коммит…")
        self.start(partial(preview_selected_base_binding, bundle, task.id, output),
                   partial(self._base_binding_prepared, token),
                   failure=partial(self._base_binding_failed, token, False))

    def _base_binding_prepared(self, token: int, preview: BaseBindingPreview) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            self._base_binding_preview = preview
            self._base_binding_generation = token
            self.status.set("Предпросмотр базы готов; файл ещё не записан.")
            self._render()
            self.review_text.see("end")
        self.changed()

    def confirm_base_binding(self) -> None:
        preview = self.base_binding_preview
        if preview is None or not self._can_prepare_base_binding():
            return
        token = self._generation
        self._acceptance_dialog_open = True
        self.refresh(self._ready)
        try:
            confirmed = self.confirm_base_binding_choice(preview)
        except Exception:  # noqa: BLE001 - dialog failure never supplies a confirmation.
            confirmed = False
        finally:
            self._acceptance_dialog_open = False
            self.refresh(self._ready)
        if not self._same_review(token, preview.bundle, preview.task_id) or self.base_binding_preview is not preview:
            return
        self._generation += 1
        token = self._generation
        self._base_binding_preview = None
        if confirmed is not True or not self._ready:
            self.status.set("Запись базы отменена. Новый файл не записан.")
            self._render()
            return
        self.status.set("Повторно сверяю данные для новой копии с базой…")
        self._render()
        self.start(partial(confirm_selected_base_binding, preview),
                   partial(self._base_binding_confirmed, token, preview),
                   failure=partial(self._base_binding_failed, token, True))

    def _base_binding_confirmed(self, token: int, preview: BaseBindingPreview, bundle: ReviewBundle) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            self._clear_observation()
            self.plan_path = preview.paths.output
            self._populate_plan(bundle.plan, preview.task_id)
            self.review_bundle = bundle
            self.status.set("База закреплена в новой копии. Проверьте комплект качества выбранной задачи; "
                            "готовность не подтверждена.")
            self._render()
        self.changed()

    def _base_binding_failed(self, token: int, publishing: bool, _message: str) -> None:
        if token == self._generation:
            self._base_binding_preview = None
            self.status.set("RECHECK: База не подтверждена. Исходный снимок остался выбранным."
                            + (" Копия могла быть создана. Проверьте выбранное имя, не повторяйте запись наугад."
                               if publishing else " Проверьте приёмку предшественника и текущие подтверждения."))
            self._render()
        self.changed()

    def choose_assignment_id(self) -> str | None:
        from tkinter import simpledialog

        return simpledialog.askstring("Заявленное назначение",
                                      "Укажите новый ID назначения, например attempt-1. "
                                      "Это запись в плане, не claim и не запуск.", parent=self.root)

    def choose_assignment_output(self, bundle: ReviewBundle) -> str:
        from tkinter import filedialog

        source = Path(bundle.project.path) / bundle.plan.relative_path
        value = filedialog.asksaveasfilename(parent=self.root, initialdir=str(source.parent),
                                            initialfile=source.stem + "-assigned.json", defaultextension=".json",
                                            filetypes=(("JSON", "*.json"),),
                                            title="Выберите новое имя плана с заявленным назначением")
        return value if isinstance(value, str) else ""

    def confirm_assignment_choice(self, preview: AssignmentPreview) -> bool:
        from tkinter import messagebox

        text = assignment_preview_text(preview, detailed=True)
        if preview.request.exception is not None:
            text += "\nЛокальная причина: " + preview.request.exception.reason
        return messagebox.askyesno("Записать заявленное назначение",
                                   text + "\nЗаписать и открыть новую копию без перезаписи? Ничего не запускается.",
                                   parent=self.root)

    @property
    def assignment_preview(self) -> AssignmentPreview | None:
        preview = self._assignment_preview
        if preview is None or not self._same_review(self._assignment_generation, preview.bundle, preview.task_id):
            return None
        return preview

    @property
    def assignment_handoff(self) -> AssignmentHandoff | None:
        value = self._assignment_handoff
        if value is None or not self._same_review(self._assignment_generation, value.bundle, value.preview.task_id):
            return None
        return value

    def _restore_observed_handoff(self, token: int, expected: AssignmentHandoff | None,
                                  observed: AssignmentHandoff | None) -> None:
        if expected is None:
            return
        if observed is not None and observed == expected and self._same_review(token, observed.bundle, observed.preview.task_id):
            self._assignment_handoff = observed
            self._assignment_generation = token
            note = " Пакет назначения сохранён; перед копированием он будет проверен ещё раз."
        else:
            note = _HANDOFF_UNCONFIRMED
        self.status.set(self.status.get() + note)

    def _can_prepare_assignment(self) -> bool:
        bundle, task = self.review_bundle, self._selected()
        return (self._ready and not self._acceptance_dialog_open and bundle is not None and task is not None
                and self._same_review(self._generation, bundle, task.id) and task.assignment_candidate)

    def prepare_assignment(self) -> None:
        bundle, task = self.review_bundle, self._selected()
        if bundle is None or task is None or not self._can_prepare_assignment():
            return
        self._generation += 1
        token = self._generation
        self._assignment_preview = self._assignment_handoff = None
        self.acceptance_preview = self.result_observation = self.draft = None
        self.strict_draft = None
        self.status.set("Предпросмотр назначения сброшен; файл не записан.")
        self._acceptance_dialog_open = True
        self._render()
        assignment, output = None, ""
        try:
            assignment = self.choose_assignment_id()
            if assignment and self._ready and self._same_review(token, bundle, task.id):
                output = self.choose_assignment_output(bundle)
        except Exception:  # noqa: BLE001 - picker failure never supplies a confirmation.
            if self._same_review(token, bundle, task.id):
                self.status.set("Не удалось выбрать данные назначения; файл не записан.")
        finally:
            self._acceptance_dialog_open = False
            self._render()
        if not assignment or not output or not self._ready or not self._same_review(token, bundle, task.id):
            return
        self.status.set("Сверяю строгую подготовку и новую ревизию; пока без записи…")
        self.start(partial(preview_selected_assignment, bundle, task.id, assignment, output),
                   partial(self._assignment_prepared, token), failure=partial(self._assignment_failed, token))

    def _can_prepare_assignment_exception(self) -> bool:
        preview = self.assignment_preview
        return (self._can_prepare_assignment() and preview is not None
                and original_exception_issue(preview) is not None)

    def choose_assignment_exception_reason(self, preview: AssignmentPreview) -> str | None:
        from tkinter import simpledialog

        return simpledialog.askstring("Одно ручное исключение",
                                      "Только задача " + preview.task_id + ". Применимость исходника остаётся "
                                      "неподтверждённой; приёмка не обходится. Укажите непустую локальную причину "
                                      "(до 240 байт UTF-8).", parent=self.root)

    def prepare_assignment_exception(self) -> None:
        preview = self.assignment_preview
        if preview is None or not self._can_prepare_assignment_exception():
            return
        token = self._generation
        reason = None
        self._acceptance_dialog_open = True
        self.refresh(self._ready)
        try:
            reason = self.choose_assignment_exception_reason(preview)
        except Exception:  # noqa: BLE001 - picker failure never supplies a confirmation.
            pass
        finally:
            self._acceptance_dialog_open = False
            self.refresh(self._ready)
        if not self._same_review(token, preview.bundle, preview.task_id) or self.assignment_preview is not preview:
            return
        self._generation += 1
        token = self._generation
        self._assignment_preview = self._assignment_handoff = None
        if not reason or not valid_exception_reason(reason) or not self._ready:
            self.status.set("Ручное исключение не подготовлено. Нужна явная причина; файл не записан.")
            self._render()
            return
        self.status.set("Сверяю конкретное ручное исключение; пока без записи…")
        self._render()
        self.start(partial(preview_original_exception, preview, reason),
                   partial(self._assignment_prepared, token), failure=partial(self._assignment_failed, token))

    def _assignment_prepared(self, token: int, preview: AssignmentPreview) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            self._assignment_preview = preview
            self._assignment_generation = token
            self.status.set("Предпросмотр назначения готов; файл ещё не записан." if preview.confirmation else
                            "RECHECK: Назначение не подтверждено.")
            self._render()
            self.review_text.see("end")
        self.changed()

    def _can_confirm_assignment(self) -> bool:
        preview = self.assignment_preview
        return self._can_prepare_assignment() and preview is not None and preview.confirmation is not None

    def confirm_assignment(self) -> None:
        preview = self.assignment_preview
        if preview is None or not self._can_confirm_assignment():
            return
        token = self._generation
        self._acceptance_dialog_open = True
        self.refresh(self._ready)
        try:
            confirmed = self.confirm_assignment_choice(preview)
        except Exception:  # noqa: BLE001 - dialog failure never supplies a confirmation.
            confirmed = False
        finally:
            self._acceptance_dialog_open = False
            self.refresh(self._ready)
        if not self._same_review(token, preview.bundle, preview.task_id) or self.assignment_preview is not preview:
            return
        self._generation += 1
        token = self._generation
        self._assignment_preview = self._assignment_handoff = None
        if confirmed is not True or not self._ready:
            self.status.set("Запись назначения отменена. Новый файл не записан.")
            self._render()
            return
        self.status.set("Повторно сверяю данные для новой копии назначения…")
        self._render()
        self.start(partial(confirm_selected_assignment, preview), partial(self._assignment_confirmed, token, preview),
                   failure=partial(self._assignment_failed, token))

    def _assignment_confirmed(self, token: int, preview: AssignmentPreview, outcome: AssignedPlanOutcome) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            bundle = outcome.new_bundle
            if outcome.code == 0 and bundle is not None:
                self._clear_observation()
                self.plan_path = preview.output
                self._populate_plan(bundle.plan, preview.task_id)
                self.review_bundle = bundle
                self.result_observation = outcome.new_review
                self._assignment_handoff = outcome.handoff
                self._assignment_generation = token
                note = (" Пакет в области «Показать черновик» не отправлен." if outcome.handoff is not None
                        else " Ручной пакет недоступен.")
                self.status.set("Заявленное назначение записано и открыто. Исполнение не подтверждено." + note)
            elif assignment_status(outcome.report) == "publication_unconfirmed":
                self.status.set("RECHECK: Копия могла быть создана. Проверьте выбранное имя, не повторяйте запись наугад.")
            else:
                self.status.set("RECHECK: Назначение не подтверждено. Исходный снимок остался выбранным.")
            self._render()
        self.changed()

    def _assignment_failed(self, token: int, _message: str) -> None:
        if token == self._generation:
            self._assignment_preview = self._assignment_handoff = None
            self.status.set("RECHECK: Назначение или ручной пакет не подтверждены. Проверьте выбранное имя и исходные данные.")
            self._render()
        self.changed()

    def _can_copy_assignment(self) -> bool:
        return self._ready and not self._acceptance_dialog_open and self.assignment_handoff is not None

    def _copy_assignment(self) -> None:
        value = self.assignment_handoff
        if value is None or not self._can_copy_assignment():
            return
        self._generation += 1
        token = self._generation
        self._assignment_handoff = None
        self.status.set("Сверяю исходный переход, новую копию и подтверждения перед копированием…")
        self._render()
        self.start(partial(reconfirm_selected_handoff, value), partial(self._assignment_copied, token, value),
                   failure=partial(self._assignment_failed, token))

    def _assignment_copied(self, token: int, expected: AssignmentHandoff, observed: AssignmentHandoff) -> None:
        if token != self._generation:
            self.changed()
            return
        if observed != expected or not self._same_review(token, observed.bundle, observed.preview.task_id):
            self._assignment_failed(token, "")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(observed.text)
        except Exception:  # noqa: BLE001 - a failed explicit copy is not a success.
            self._assignment_handoff = None
            self.status.set("Не удалось скопировать пакет назначения.")
        else:
            self._assignment_handoff = observed
            self._assignment_generation = token
            self.status.set("Пакет назначения скопирован только для ручной проверки. Ничего не отправлено.")
        self._render()
        self.changed()

    def choose_receipt_author(self) -> str | None:
        from tkinter import simpledialog

        return simpledialog.askstring("Автор полученного результата",
                                      "Укажите заявленный ID автора, например builder. "
                                      "Личность автора не удостоверяется.", parent=self.root)

    def choose_receipt_output(self, bundle: ReviewBundle) -> str:
        from tkinter import filedialog

        source = Path(bundle.project.path) / bundle.plan.relative_path
        value = filedialog.asksaveasfilename(parent=self.root, initialdir=str(source.parent),
                                            initialfile=source.stem + "-received.json", defaultextension=".json",
                                            filetypes=(("JSON", "*.json"),),
                                            title="Выберите новое имя плана с полученным результатом")
        return value if isinstance(value, str) else ""

    def confirm_receipt_choice(self, preview: ReceiptPreview) -> bool:
        from tkinter import messagebox

        return messagebox.askyesno("Записать полученный результат",
                                   receipt_preview_text(preview, detailed=True) +
                                   "\nЗаписать и открыть новую копию без перезаписи? Это не приёмка.",
                                   parent=self.root)

    @property
    def receipt_preview(self) -> ReceiptPreview | None:
        preview = self._receipt_preview
        if preview is None or not self._same_review(self._receipt_generation, preview.bundle, preview.task_id):
            return None
        return preview

    def _can_prepare_receipt(self, *, repaired: bool = False) -> bool:
        bundle, task = self.review_bundle, self._selected()
        return (self._ready and not self._acceptance_dialog_open and bundle is not None and task is not None
                and self._same_review(self._generation, bundle, task.id) and task.change_set
                and task.input_revision is not None
                and (task.repair_assignment if repaired else task.receipt_assignment) is not None)

    def prepare_receipt(self, *, repaired: bool = False) -> None:
        bundle, task = self.review_bundle, self._selected()
        if bundle is None or task is None or not self._can_prepare_receipt(repaired=repaired):
            return
        self._generation += 1
        token = self._generation
        self._receipt_preview = None
        self.acceptance_preview = self.result_observation = self.draft = None
        self.strict_draft = None
        self.status.set("Предпросмотр сброшен; результат не записан.")
        self._acceptance_dialog_open = True
        self._render()
        author, output = None, ""
        try:
            author = self.choose_receipt_author()
            if author and self._ready and self._same_review(token, bundle, task.id):
                output = self.choose_receipt_output(bundle)
        except Exception:  # noqa: BLE001 - picker failure never supplies a confirmation.
            if self._same_review(token, bundle, task.id):
                self.status.set("Не удалось выбрать данные результата; файл не записан.")
        finally:
            self._acceptance_dialog_open = False
            self._render()
        if not author or not output or not self._ready or not self._same_review(token, bundle, task.id):
            return
        self.status.set("Сверяю назначение и точный локальный результат; пока без записи…")
        self.start(partial(preview_selected_receipt, bundle, task.id, author, output, repaired=repaired),
                   partial(self._receipt_prepared, token), failure=partial(self._receipt_failed, token))

    def _receipt_prepared(self, token: int, preview: ReceiptPreview) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            self._receipt_preview = preview
            self._receipt_generation = token
            self.status.set("Предпросмотр записи результата готов; файл ещё не записан." if preview.confirmation else
                            "RECHECK: Запись результата не подтверждена.")
            self._render()
            self.review_text.see("end")
        self.changed()

    def _can_confirm_receipt(self) -> bool:
        preview = self.receipt_preview
        return (preview is not None and self._can_prepare_receipt(repaired=preview.request.repaired)
                and preview.confirmation is not None)

    def confirm_receipt(self) -> None:
        preview = self.receipt_preview
        if preview is None or not self._can_confirm_receipt():
            return
        token = self._generation
        self._acceptance_dialog_open = True
        self.refresh(self._ready)
        try:
            confirmed = self.confirm_receipt_choice(preview)
        except Exception:  # noqa: BLE001 - dialog failure never supplies a confirmation.
            confirmed = False
        finally:
            self._acceptance_dialog_open = False
            self.refresh(self._ready)
        if not self._same_review(token, preview.bundle, preview.task_id) or self.receipt_preview is not preview:
            return
        self._generation += 1
        token = self._generation
        self._receipt_preview = None
        if confirmed is not True or not self._ready:
            self.status.set("Запись результата отменена. Новый файл не записан.")
            self._render()
            return
        self.status.set("Заново сверяю данные для новой копии результата…")
        self._render()
        self.start(partial(confirm_selected_receipt, preview), partial(self._receipt_confirmed, token, preview),
                   failure=partial(self._receipt_failed, token))

    def _receipt_confirmed(self, token: int, preview: ReceiptPreview, outcome: ReceivedPlanOutcome) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            bundle = outcome.new_bundle
            if outcome.code == 0 and bundle is not None:
                self._clear_observation()
                self.plan_path = preview.output
                self._populate_plan(bundle.plan, preview.task_id)
                self.review_bundle = bundle
                self.result_observation = outcome.new_review
                note = "" if outcome.new_review is not None else " Готовность нужно проверить заново."
                self.status.set("Полученный результат записан и открыт, но не принят. Исходный план не изменён." + note)
            elif receipt_status(outcome.report) == "publication_unconfirmed":
                self.status.set("RECHECK: Копия могла быть создана. Проверьте выбранное имя, не повторяйте запись наугад.")
            else:
                self.status.set("RECHECK: Запись результата не подтверждена. Исходный снимок остался выбранным.")
            self._render()
        self.changed()

    def _receipt_failed(self, token: int, _message: str) -> None:
        if token == self._generation:
            self._receipt_preview = None
            self.status.set("RECHECK: Операция не подтверждена. Проверьте выбранное имя и исходные подтверждения; "
                            "не повторяйте сохранение наугад.")
            self._render()
        self.changed()

    @property
    def repair_preview(self) -> RepairPreview | None:
        preview = self._repair_preview
        if preview is None or not self._same_review(self._repair_generation, preview.bundle, preview.task_id):
            return None
        return preview

    def _can_prepare_repair(self, *, resume: bool = False) -> bool:
        bundle, task = self.review_bundle, self._selected()
        preview = self.repair_preview
        exhausted = (preview is not None and preview.code == 4 and preview.confirmation is None
                     and repair_limit_exhausted(preview.report))
        return (self._ready and not self._acceptance_dialog_open and bundle is not None and task is not None
                and self._same_review(self._generation, bundle, task.id) and (resume or not exhausted)
                and (task.repair_assignment is not None if resume else task.repair_candidate))

    def choose_repair_output(self, bundle: ReviewBundle) -> str:
        from tkinter import filedialog

        source = Path(bundle.project.path) / bundle.plan.relative_path
        value = filedialog.asksaveasfilename(parent=self.root, initialdir=str(source.parent),
                                            initialfile=source.stem + "-repair.json", defaultextension=".json",
                                            filetypes=(("JSON", "*.json"),),
                                            title="Выберите новую копию плана для исправления")
        return value if isinstance(value, str) else ""

    def confirm_repair_choice(self, preview: RepairPreview) -> bool:
        from tkinter import messagebox

        return messagebox.askyesno("Записать новую попытку исправления",
                                   repair_preview_text(preview, detailed=True) +
                                   "\nСоздать и открыть новую копию без перезаписи? Ничего не запускается.",
                                   parent=self.root)

    def prepare_repair(self) -> None:
        bundle, task = self.review_bundle, self._selected()
        if bundle is None or task is None or not self._can_prepare_repair():
            return
        self._generation += 1
        token = self._generation
        self._repair_preview = None
        self.acceptance_preview = self.result_observation = self.draft = None
        self.strict_draft = None
        self.status.set("Предпросмотр исправления сброшен; файл не записан.")
        self._acceptance_dialog_open = True
        self._render()
        output = ""
        try:
            output = self.choose_repair_output(bundle)
        except Exception:  # noqa: BLE001 - picker failure never supplies confirmation.
            if self._same_review(token, bundle, task.id):
                self.status.set("Не удалось выбрать новое имя; файл не записан.")
        finally:
            self._acceptance_dialog_open = False
            self._render()
        if not output or not self._ready or not self._same_review(token, bundle, task.id):
            return
        self.status.set("Сверяю прежний отказ и условия новой попытки; пока без записи…")
        self.start(partial(preview_selected_repair, bundle, task.id, output),
                   partial(self._repair_prepared, token), failure=partial(self._repair_failed, token))

    def _repair_prepared(self, token: int, preview: RepairPreview) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            self._repair_preview = preview
            self._repair_generation = token
            if repair_limit_exhausted(preview.report):
                self.status.set("STOP: Лимит ручных исправлений исчерпан. Точка продолжения показана.")
            else:
                self.status.set("Предпросмотр исправления готов; файл ещё не записан." if preview.confirmation else
                                "RECHECK: Попытка исправления не подтверждена.")
            self._render()
            self.review_text.see("end")
        self.changed()

    def _can_confirm_repair(self) -> bool:
        preview = self.repair_preview
        return self._can_prepare_repair() and preview is not None and preview.confirmation is not None

    def confirm_repair(self) -> None:
        preview = self.repair_preview
        if preview is None or not self._can_confirm_repair():
            return
        token = self._generation
        self._acceptance_dialog_open = True
        self.refresh(self._ready)
        try:
            confirmed = self.confirm_repair_choice(preview)
        except Exception:  # noqa: BLE001 - no dialog failure can confirm a write.
            confirmed = False
        finally:
            self._acceptance_dialog_open = False
            self.refresh(self._ready)
        if not self._same_review(token, preview.bundle, preview.task_id) or self.repair_preview is not preview:
            return
        self._generation += 1
        token = self._generation
        self._repair_preview = None
        if confirmed is not True or not self._ready:
            self.status.set("Запись попытки исправления отменена. Новый файл не записан.")
            self._render()
            return
        self.status.set("Повторно сверяю условия исправления перед записью…")
        self._render()
        self.start(partial(confirm_selected_repair, preview), partial(self._repair_confirmed, token, preview),
                   failure=partial(self._repair_failed, token))

    def _repair_confirmed(self, token: int, preview: RepairPreview, outcome: RepairedPlanOutcome) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            bundle = outcome.new_bundle
            if outcome.code == 0 and bundle is not None:
                self._clear_observation()
                self.plan_path = preview.request.output
                self._populate_plan(bundle.plan, preview.task_id)
                self.review_bundle = bundle
                self.result_observation = outcome.new_review
                self.status.set("Попытка исправления записана и открыта. Старый результат и ревью устарели. "
                                "Пакет можно явно скопировать после проверки; запуск не выполнялся.")
            elif repair_status(outcome.report) == "publication_unconfirmed":
                self.status.set("RECHECK: Копия могла быть создана. Проверьте выбранное имя, не повторяйте запись наугад.")
            else:
                self.status.set("RECHECK: Попытка исправления не подтверждена. Исходный снимок остался выбранным.")
            self._render()
        self.changed()

    def _repair_failed(self, token: int, _message: str) -> None:
        if token == self._generation:
            self._repair_preview = None
            self.status.set("RECHECK: Попытка или пакет исправления не подтверждены. Проверьте прежний результат, "
                            "его комплект и новое имя; не повторяйте запись наугад.")
            self._render()
        self.changed()

    def copy_repair_handoff(self) -> None:
        bundle, task = self.review_bundle, self._selected()
        if bundle is None or task is None or not self._can_prepare_repair(resume=True):
            return
        self._generation += 1
        token = self._generation
        self.status.set("Восстанавливаю точное поручение по прежним подтверждениям…")
        self._render()
        self.start(partial(selected_repair_handoff, bundle, task.id), partial(self._repair_copied, token),
                   failure=partial(self._repair_failed, token))

    def _repair_copied(self, token: int, value: RepairHandoff) -> None:
        if self._same_review(token, value.bundle, value.task_id):
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(value.text)
            except Exception:  # noqa: BLE001 - no successful clipboard claim.
                self.status.set("Не удалось скопировать пакет исправления.")
            else:
                self.status.set("Пакет новой ревизии скопирован для ручной проверки. Ничего не отправлено.")
            self._render()
        self.changed()

    def _repair_text(self) -> str:
        task = self._selected()
        if task is None:
            return ""
        if task.repair_assignment is not None:
            return ("\n\nЗаявлена попытка исправления. Для повторной сверки и копирования поручения "
                    "используйте прежний закреплённый комплект результата. Для записи исправленного результата "
                    "выберите новый закреплённый комплект; дерево должно отличаться от прежнего.")
        if task.repair_candidate:
            preview = self.repair_preview
            if preview is not None:
                return "\n\n" + repair_preview_text(preview, detailed=self._review_detailed)
            value = self.result_observation
            if (value is not None and value.result is not None and self._same_review(self._generation, value.bundle, value.task_id)
                    and repair_budget_exhausted(value.result)):
                return ("\n\nПо выбранной цепочке нет остатка для нового объявления. "
                        "Сверьте причину остановки и точку продолжения без записи.")
            return ("\n\nПри подтверждённом отказе можно подготовить новую попытку исправления. "
                    "Для повторного CI той же версии обновите подтверждения без новой попытки.")
        return ""

    @property
    def review_receipt_preview(self) -> ReviewReceiptPreview | None:
        preview = self._review_receipt_preview
        if preview is None or not self._same_review(self._review_receipt_generation, preview.bundle, preview.task_id):
            return None
        return preview

    def _can_prepare_review_receipt(self) -> bool:
        bundle, task = self.review_bundle, self._selected()
        return (self._ready and not self._acceptance_dialog_open and bundle is not None and task is not None
                and self._same_review(self._generation, bundle, task.id) and task.review_candidate)

    def copy_review_card(self) -> None:
        bundle, task = self.review_bundle, self._selected()
        if bundle is None or task is None or not self._can_prepare_review_receipt():
            return
        self._generation += 1
        token = self._generation
        self._review_receipt_preview = None
        self.status.set("Сверяю точный результат для карточки проверки…")
        self._render()
        self.start(partial(selected_review_card, bundle, task.id), partial(self._review_card_copied, token),
                   failure=partial(self._review_receipt_failed, token))

    def _can_copy_ci_card(self) -> bool:
        bundle, task = self.review_bundle, self._selected()
        return (bundle is not None and bundle.ci is None and task is not None and task.ci_required
                and self._can_prepare_review_receipt())

    def choose_ci_check_ids(self) -> str | None:
        from tkinter import simpledialog
        from tkinter.scrolledtext import ScrolledText

        ttk = self.ttk

        class CheckIdsDialog(simpledialog.Dialog):
            def body(self, master):
                ttk.Label(master, text="Введите полный набор точных ID обязательных проверок CI, по одному в строке.\n"
                          "От 1 до 64 ID; без пустых строк, внешних пробелов и повторов.",
                          justify="left").pack(anchor="w", pady=(0, 6))
                self.checks = ScrolledText(master, width=60, height=10, wrap="char")
                self.checks.pack(fill="both", expand=True)
                return self.checks

            def buttonbox(self):
                box = ttk.Frame(self)
                ttk.Button(box, text="Скопировать", command=self.ok).pack(side="left", padx=4)
                ttk.Button(box, text="Отмена", command=self.cancel).pack(side="left", padx=4)
                self.bind("<Escape>", self.cancel)
                box.pack(pady=5)

            def apply(self):
                self.result = self.checks.get("1.0", "end-1c")

        dialog = CheckIdsDialog(self.root, title="Точные ID обязательных проверок CI")
        return dialog.result if isinstance(dialog.result, str) else None

    def copy_ci_card(self) -> None:
        bundle, task = self.review_bundle, self._selected()
        if bundle is None or task is None or not self._can_copy_ci_card():
            return
        token = self._generation
        self._acceptance_dialog_open = True
        self._render()
        try:
            value = self.choose_ci_check_ids()
        except Exception:  # noqa: BLE001 - picker failure never supplies check IDs.
            value = ""
        finally:
            self._acceptance_dialog_open = False
            self._render()
        if not self._ready or not self._same_review(token, bundle, task.id):
            return
        if value is None:
            self.status.set("Копирование карточки CI отменено.")
            self._render()
            return
        try:
            ids = tuple(value.replace("\r\n", "\n").split("\n", 64))
            ci_policy_digest(ids)
        except ValueError:
            self.status.set("RECHECK: Укажите точные ID проверок CI, по одному в строке, без повторов и внешних пробелов.")
            self._render()
            return
        self._generation += 1
        token = self._generation
        self._review_receipt_preview = None
        self.status.set("Сверяю точный результат и закреплённый набор проверок для карточки CI…")
        self._render()
        self.start(partial(selected_ci_card, bundle, task.id, ids), partial(self._review_card_copied, token, ci=True),
                   failure=partial(self._ci_card_failed, token))

    def _ci_card_failed(self, token: int, _message: str) -> None:
        if token == self._generation:
            self.status.set("RECHECK: Карточка CI не подтверждена. Проверьте точные ID, текущий результат и отпечатки комплекта.")
            self._render()
        self.changed()

    def _review_card_copied(self, token: int, card: ReviewCard, *, ci: bool = False) -> None:
        if self._same_review(token, card.bundle, card.task_id):
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(card.text)
            except Exception:  # noqa: BLE001 - never claim a failed clipboard action succeeded.
                self.status.set("Не удалось скопировать карточку CI." if ci else "Не удалось скопировать карточку проверки.")
            else:
                message = ("Карточка CI скопирована. Все проверки unknown. Это не доказательство CI; "
                           "нужен отдельный полученный документ подтверждений и независимо сообщённый SHA-256." if ci else
                           "Карточка скопирована. Проверьте её содержимое перед передачей проверяющему; "
                           "нужен его ответ JSON, а не самостоятельно заполненный шаблон.")
                if not ci and card.advisory_omitted:
                    message += " Дополнительная подсказка не поместилась. Изучите полный результат и контракты вручную."
                self.status.set(message)
            self._render()
        self.changed()

    def choose_review_receipt_output(self, bundle: ReviewBundle) -> str:
        from tkinter import filedialog

        source = Path(bundle.project.path) / bundle.plan.relative_path
        value = filedialog.asksaveasfilename(parent=self.root, initialdir=str(source.parent),
                                            initialfile=source.stem + "-reviewed.json", defaultextension=".json",
                                            filetypes=(("JSON", "*.json"),),
                                            title="Выберите новую копию плана с полученным ревью")
        return value if isinstance(value, str) else ""

    def confirm_review_receipt_choice(self, preview: ReviewReceiptPreview) -> bool:
        from tkinter import messagebox

        return messagebox.askyesno("Подтвердить источник заключения",
                                   review_receipt_text(preview, detailed=True) +
                                   "\nПодтверждаете, что получили это заключение от указанного отдельного "
                                   "проверяющего, а не создали его сами из карточки? Записать новую копию без перезаписи?",
                                   parent=self.root)

    def prepare_review_receipt(self) -> None:
        bundle, task = self.review_bundle, self._selected()
        if bundle is None or task is None or not self._can_prepare_review_receipt():
            return
        self._generation += 1
        token = self._generation
        self._review_receipt_preview = None
        self.acceptance_preview = self.result_observation = self.draft = None
        self.strict_draft = None
        self.status.set("Предпросмотр ревью сброшен; файл не записан.")
        self._acceptance_dialog_open = True
        self._render()
        response, output = "", ""
        try:
            response = self._choose("review-response", token, bundle.project)
            if response and self._ready and self._same_review(token, bundle, task.id):
                output = self.choose_review_receipt_output(bundle)
        except Exception:  # noqa: BLE001 - no picker error can supply confirmation.
            if self._same_review(token, bundle, task.id):
                self.status.set("Не удалось выбрать заключение или новое имя; файл не записан.")
        finally:
            self._acceptance_dialog_open = False
            self._render()
        if not response or not output or not self._ready or not self._same_review(token, bundle, task.id):
            return
        self.status.set("Сверяю полученное заключение с точным результатом; пока без записи…")
        self.start(partial(preview_selected_review, bundle, task.id, response, output),
                   partial(self._review_receipt_prepared, token), failure=partial(self._review_receipt_failed, token))

    def _review_receipt_prepared(self, token: int, preview: ReviewReceiptPreview) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            self._review_receipt_preview = preview
            self._review_receipt_generation = token
            if criteria_review_incomplete(preview.report):
                self.status.set("RECHECK: Неполное заключение по критериям. Дополните ответ; файл не записан.")
            else:
                self.status.set("Предпросмотр ревью готов; файл ещё не записан." if preview.confirmation else
                                "RECHECK: Полученное заключение не подтверждено.")
            self._render()
            self.review_text.see("end")
        self.changed()

    def _can_confirm_review_receipt(self) -> bool:
        preview = self.review_receipt_preview
        return self._can_prepare_review_receipt() and preview is not None and preview.confirmation is not None

    def confirm_review_receipt(self) -> None:
        preview = self.review_receipt_preview
        if preview is None or not self._can_confirm_review_receipt():
            return
        token = self._generation
        self._acceptance_dialog_open = True
        self.refresh(self._ready)
        try:
            confirmed = self.confirm_review_receipt_choice(preview)
        except Exception:  # noqa: BLE001 - no dialog error can attest source.
            confirmed = False
        finally:
            self._acceptance_dialog_open = False
            self.refresh(self._ready)
        if not self._same_review(token, preview.bundle, preview.task_id) or self.review_receipt_preview is not preview:
            return
        self._generation += 1
        token = self._generation
        self._review_receipt_preview = None
        if confirmed is not True or not self._ready:
            self.status.set("Запись ревью отменена. Новый файл не записан.")
            self._render()
            return
        self.status.set("Повторно сверяю полученное заключение для новой копии…")
        self._render()
        self.start(partial(confirm_selected_review, preview, attested_source=True),
                   partial(self._review_receipt_confirmed, token, preview), failure=partial(self._review_receipt_failed, token))

    def _review_receipt_confirmed(self, token: int, preview: ReviewReceiptPreview, outcome: ReviewedPlanOutcome) -> None:
        if self._same_review(token, preview.bundle, preview.task_id):
            bundle = outcome.new_bundle
            if outcome.code == 0 and bundle is not None:
                self._clear_observation()
                self.plan_path = preview.request.output
                self._populate_plan(bundle.plan, preview.task_id)
                self.review_bundle = bundle
                self.result_observation = outcome.new_review
                note = "" if outcome.new_review is not None else " Готовность нужно проверить заново."
                self.status.set("Полученное ревью записано и открыто. Это не приёмка и не удостоверение личности." + note)
            elif review_receipt_status(outcome.report) == "publication_unconfirmed":
                self.status.set("RECHECK: Копия могла быть создана. Проверьте выбранное имя, не повторяйте запись наугад.")
            else:
                self.status.set("RECHECK: Ревью не подтверждено. Исходный снимок остался выбранным.")
            self._render()
        self.changed()

    def _review_receipt_failed(self, token: int, _message: str) -> None:
        if token == self._generation:
            self._review_receipt_preview = None
            self.status.set("RECHECK: Карточка или запись ревью не подтверждены. Проверьте результат, "
                            "полученное заключение и выбранное имя; не повторяйте запись наугад.")
            self._render()
        self.changed()

    def _review_receipt_text(self) -> str:
        task, bundle = self._selected(), self.review_bundle
        if task is None or not task.review_candidate:
            return ""
        if bundle is None:
            return "\n\nДля записи полученного ревью выберите закреплённый комплект."
        preview = self.review_receipt_preview
        if preview is not None:
            text = "\n\n" + review_receipt_text(preview, detailed=self._review_detailed)
        else:
            text = ("\n\nСкопируйте карточку для отдельного проверяющего. Полученное от него JSON-заключение "
                    "сохраните внутри проекта и выберите для записи. Это ещё не приёмка.")
        if task.ci_required:
            if bundle.ci is not None:
                text += "\n\nВыберите комплект без CI, чтобы скопировать новую карточку запроса CI. Текущий документ не отсоединяется автоматически."
            else:
                text += "\n\nКарточка CI — только запрос отдельного подтверждения. Все статусы unknown; доказательства нужно получить отдельно."
        return text

    def choose_manifest_source(self) -> bool | None:
        from tkinter import messagebox

        return messagebox.askyesnocancel(
            "Источник комплекта качества",
            "Да — Продолжить из подключённого комплекта: сохранить остальные записи без проверки.\n"
            "Нет — Создать новый с нуля, без переноса записей.\n"
            "Отмена — ничего не создавать.",
            parent=self.root,
        )

    def choose_manifest_commit(self) -> str | None:
        from tkinter import simpledialog

        return simpledialog.askstring("Коммит результата",
                                      "Вставьте полный 40-символьный Git ID результата. "
                                      "Пустая строка — результат ещё не выбран. HEAD и имена веток не используются.",
                                      parent=self.root)

    def choose_manifest_files(self, files: tuple[str, ...]) -> tuple[str, ...] | None:
        from tkinter import simpledialog

        default = " ".join(str(i) for i in range(1, len(files) + 1))
        listing = "\n".join(f"{i}. {label}" for i, label in enumerate(files, 1))
        answer = simpledialog.askstring("Файлы для проверки", listing +
                                       "\nУкажите номера через пробел (по умолчанию все). "
                                       "Удалённые номера останутся непроверенными.",
                                       initialvalue=default, parent=self.root)
        if answer is None:
            return None
        numbers = answer.split()
        allowed = {str(i): label for i, label in enumerate(files, 1)}
        if any(number not in allowed for number in numbers):
            self.status.set("RECHECK: Номера файлов не подтверждены.")
            return None
        return tuple(allowed[number] for number in numbers)

    def choose_manifest_output(self) -> str:
        from tkinter import filedialog

        if self.project is None:
            return ""
        value = filedialog.asksaveasfilename(parent=self.root, initialdir=self.project.path,
                                            initialfile="quality-manifest.json", defaultextension=".json",
                                            filetypes=(("JSON", "*.json"),),
                                            title="Выберите новое имя комплекта качества в папке проекта")
        return value if isinstance(value, str) else ""

    def confirm_manifest_choice(self, preview: ManifestPreview) -> bool:
        from tkinter import messagebox

        return messagebox.askyesno("Сохранить новый комплект качества",
                                   manifest_preview_text(preview) + "\nЗаписать новый файл без перезаписи?",
                                   parent=self.root)

    def _manifest_matches(self, token: int, selection: ManifestSelection) -> bool:
        if not self._same_comparison(token, selection.project, selection.plan) or self.task_id != selection.task_id:
            return False
        bundle, source = self.review_bundle, selection.source
        return (source is None or (bundle is not None and self._same_review(token, bundle, selection.task_id)
                                   and source == ManifestSource(bundle.manifest, bundle.manifest_pin)))

    @property
    def manifest_preview(self) -> ManifestPreview | None:
        preview = self._manifest_preview
        if preview is None or not self._manifest_matches(self._manifest_generation, preview.selection):
            return None
        return preview

    def _can_prepare_manifest(self) -> bool:
        task = self._selected()
        return (self._ready and self.editor is None and not self._acceptance_dialog_open and
                self.project is not None and task is not None and task.change_set and task.input_revision is not None
                and valid_labels(list(task.scope), minimum=2))

    def _manifest_choice(self, token: int, project: Project, plan: PlanObservation,
                         task: TaskObservation) -> ManifestSelection | None:
        bundle = self.review_bundle

        def current() -> bool:
            return (self._same_comparison(token, project, plan) and self.task_id == task.id
                    and self.review_bundle == bundle and self._ready)

        source = None
        if bundle is not None:
            if not self._same_review(token, bundle, task.id):
                self.status.set("RECHECK: Подключённый комплект относится к другому снимку.")
                return None
            decision = self.choose_manifest_source()
            if (decision is not True and decision is not False) or not current():
                return None
            if decision is True:
                source = ManifestSource(bundle.manifest, bundle.manifest_pin)
        policy = self._choose("policy", token, project)
        if not policy or not current():
            return None
        commit = self.choose_manifest_commit()
        if commit is None or not current():
            return None
        files = self.choose_manifest_files(tuple(sorted(task.scope)))
        if files is None or not current():
            return None
        output = self.choose_manifest_output()
        if not output or not current():
            return None
        return ManifestSelection(project, plan, task.id, policy, commit or None, files, output, source)

    def prepare_manifest(self) -> None:
        project, plan, task = self.project, self.observation, self._selected()
        if project is None or plan is None or task is None or not self._can_prepare_manifest():
            return
        if self.manifest_preview is not None:
            self.status.set("Предпросмотр комплекта сброшен. Новый файл не записан.")
        self._generation += 1
        token = self._generation
        self._manifest_preview = None
        self._acceptance_dialog_open = True
        self._render()
        try:
            selection = self._manifest_choice(token, project, plan, task)
        except Exception:  # noqa: BLE001 - picker failure never supplies a selection.
            selection = None
            if self._same_comparison(token, project, plan) and self.task_id == task.id:
                self.status.set("Не удалось выбрать данные комплекта.")
        finally:
            self._acceptance_dialog_open = False
            self._render()
        if selection is None or not self._ready or not self._manifest_matches(token, selection):
            return
        self.status.set("Проверяю выбранные входы для нового комплекта, без оценки качества…")
        self.start(partial(prepare_manifest_selection, selection), partial(self._manifest_prepared, token),
                   failure=partial(self._manifest_failed, token))

    def _manifest_prepared(self, token: int, preview: ManifestPreview) -> None:
        if self._manifest_matches(token, preview.selection):
            self._manifest_preview = preview
            self._manifest_generation = token
            self.status.set("Предварительный комплект подготовлен; файл ещё не записан.")
            self._render()
            self.review_text.see("end")
        self.changed()

    def save_manifest(self) -> None:
        preview = self.manifest_preview
        if preview is None or not self._can_prepare_manifest():
            return
        token = self._generation
        self._acceptance_dialog_open = True
        self.refresh(self._ready)
        try:
            confirmed = self.confirm_manifest_choice(preview)
        except Exception:  # noqa: BLE001 - dialog failure never supplies a confirmation.
            confirmed = False
        finally:
            self._acceptance_dialog_open = False
            self.refresh(self._ready)
        if (confirmed is not True or not self._ready or preview is not self.manifest_preview
                or not self._manifest_matches(token, preview.selection)):
            return
        self._generation += 1
        token = self._generation
        self._manifest_preview = None
        self.status.set("Повторно сверяю данные и сохраняю новый файл…")
        self._render()
        self.start(partial(save_manifest_selection, preview), partial(self._manifest_saved, token, preview),
                   failure=partial(self._manifest_failed, token))

    def _manifest_saved(self, token: int, preview: ManifestPreview, result: BoundPlanBytes) -> None:
        if self._manifest_matches(token, preview.selection):
            if result.digest != preview.digest:
                self._manifest_failed(token, "")
                return
            self.status.set("Новый комплект записан. Наблюдаемый SHA-256 (не независимый пин): " +
                            result.digest + ". Не подключён.")
            self._render()
        self.changed()

    def _manifest_failed(self, token: int, _message: str) -> None:
        if token == self._generation:
            self._manifest_preview = None
            self.status.set("RECHECK: Комплект не подтверждён. Проверьте выбранное имя и исходные данные; "
                            "при сохранении файл мог быть создан. Не повторяйте запись наугад.")
            self._render()
        self.changed()

    def _same_comparison(self, token: int, project: Project, plan: PlanObservation) -> bool:
        return (token == self._generation and self.project == project and self.observation == plan
                and self.editor is None)

    def compare_saved_plan(self) -> None:
        project, plan, generation = self.project, self.observation, self._generation
        if not self._ready or self._acceptance_dialog_open or project is None or plan is None or self.editor is not None:
            return
        path = self._choose("comparison", generation, project)
        if not path or not self._ready or not self._same_comparison(generation, project, plan):
            return
        handoff = self.assignment_handoff
        self._assignment_handoff = None
        self._generation += 1
        token = self._generation
        self.plan_comparison = None
        self._comparison_error = ""
        self.status.set("Сравниваю два сохранённых снимка плана…")
        self._render()
        self.start(partial(_observe_with_handoff, partial(compare_saved_plans, project, plan, path), handoff),
                   partial(self._compared, token, project, plan, handoff),
                   failure=partial(self._comparison_failed, token, project, plan, handoff))

    def _compared(self, token: int, project: Project, plan: PlanObservation, expected: AssignmentHandoff | None,
                  observation: tuple[PlanComparison, AssignmentHandoff | None]) -> None:
        value, handoff = observation
        if self._same_comparison(token, project, plan) and value.current == plan:
            self.plan_comparison = value
            self.status.set("Сравнение снимков завершено. Свежесть подтверждений не оценивалась." if expected is None else
                            "Сравнение снимков завершено. Свежесть подтверждений в сравнении не оценивалась.")
            self._restore_observed_handoff(token, expected, handoff)
            self._render()
            self.review_text.see("end")
        self.changed()

    def _comparison_failed(self, token: int, project: Project, plan: PlanObservation,
                           handoff: AssignmentHandoff | None, message: str) -> None:
        if self._same_comparison(token, project, plan):
            self.plan_comparison = None
            self._comparison_error = "Сравнение не подтверждено. " + message
            self.status.set("RECHECK: " + self._comparison_error + (_HANDOFF_UNCONFIRMED if handoff is not None else ""))
            self._render()
            self.review_text.see("end")
        self.changed()

    def clear_comparison(self) -> None:
        if not self._ready or self.editor is not None:
            return
        self.plan_comparison = None
        self._comparison_error = ""
        self.status.set("Сравнение скрыто; выбранный план не изменён.")
        self._render()

    def toggle_review_details(self) -> None:
        self._review_detailed = not self._review_detailed
        self._render_review()

    def _assignment_text(self) -> str:
        task = self._selected()
        if task is None or not task.assignment_candidate:
            return ""
        if self.review_bundle is None:
            return "\n\nДля декларации назначения готовой задачи выберите закреплённый комплект до получения результата."
        preview = self.assignment_preview
        if preview is not None:
            return "\n\n" + assignment_preview_text(preview, detailed=self._review_detailed)
        return "\n\nГотовой задаче можно явно объявить назначение в новой копии. Запуск не выполняется."

    def _receipt_text(self) -> str:
        task = self._selected()
        if task is None or not task.change_set:
            return ""
        if task.repair_assignment is not None:
            receipt = self.receipt_preview
            return "\n\n" + receipt_preview_text(receipt, detailed=self._review_detailed) if receipt is not None else ""
        if task.receipt_assignment is None:
            return ("\n\nЗапись результата требует уже назначенной текущей задачи без результата и ревью. "
                    "Редактор определений не создаёт назначения.")
        if self.review_bundle is None:
            return "\n\nДля записи полученного результата назначенной задачи выберите закреплённый комплект."
        receipt = self.receipt_preview
        return "\n\n" + receipt_preview_text(receipt, detailed=self._review_detailed) if receipt is not None else ""

    def _render_review(self) -> None:
        if self.result_observation is not None:
            text = review_text(self.result_observation, detailed=self._review_detailed)
        elif self.review_bundle is not None:
            text = "Комплект выбран. Нажмите «Проверить план и результат»."
            if self._review_detailed:
                bundle = self.review_bundle
                origin = ("SHA-256 локально созданной копии" if bundle.plan_pin_origin == "locally_generated"
                          else "Независимо ожидаемый SHA-256 плана")
                text += (f"\nОтпечаток снимка: {bundle.plan.digest}\n"
                         f"{origin}: {bundle.plan_pin}\n"
                         f"Ожидаемый отпечаток комплекта качества: {bundle.manifest_pin}")
        else:
            text = ("Выберите текущий план, затем комплект подтверждений внутри папки проекта. "
                    "Ожидаемые SHA-256 получайте независимо от проверяемых файлов. "
                    "Здесь доступны сведения о готовности и проверка многофайлового результата; "
                    "приёмка новой копии требует отдельного подтверждения, а строгий черновик готовится в области «Показать черновик». "
                    "Сравнить два сохранённых плана можно отдельно, без комплекта подтверждений.")
        text += self._assignment_text() + self._receipt_text() + self._review_receipt_text() + self._repair_text()
        if self.base_binding_preview is not None:
            text += "\n\n" + base_binding_preview_text(self.base_binding_preview)
        if self.manifest_preview is not None:
            text += "\n\n" + manifest_preview_text(self.manifest_preview)
        if self.acceptance_preview is not None:
            text += "\n\n" + acceptance_preview_text(self.acceptance_preview)
        if self.plan_comparison is not None:
            text += "\n\n" + self.plan_comparison.text
        elif self._comparison_error:
            text += "\n\n" + self._comparison_error
        self.review_details.configure(text="Скрыть точные отпечатки" if self._review_detailed else "Показать точные отпечатки")
        self.review_text.configure(state="normal")
        self.review_text.delete("1.0", "end")
        self.review_text.insert("1.0", text)
        self.review_text.configure(state="disabled")

    def _copy_shortcut(self, _event=None) -> str:
        self.copy_draft()
        return "break"

    def _resize(self, event) -> None:
        self.summary_label.configure(wraplength=max(1, event.width))
        self.status_label.configure(wraplength=max(1, event.width))
        self.scope_label.configure(wraplength=max(1, event.width))
        self.draft_heading.configure(wraplength=max(1, event.width - 8))
        self.draft_trust_notice.configure(wraplength=max(1, event.width - 8))
        self.review_trust_notice.configure(wraplength=max(1, event.width - 8))
        if event.width < self.prepare_draft_button.winfo_reqwidth() + self.copy_draft_button.winfo_reqwidth() + 16:
            self.copy_draft_button.grid(row=1, column=0, sticky="w", padx=0, pady=(4, 0))
        else:
            self.copy_draft_button.grid(row=0, column=1, sticky="w", padx=6, pady=0)
    def layout_for_width(self, width: int) -> None:
        wide = width >= self.root.winfo_fpixels("435p")
        self._layout_plan(wide=wide)
        buttons = max(self.choose.winfo_reqwidth() + self.create.winfo_reqwidth(),
                      self.reload.winfo_reqwidth() + self.edit.winfo_reqwidth())
        self._layout_plan_toolbar(wide=width >= buttons + 16)
        self._resize_review_controls(width)

    def _pick(self, kind: str, folder: str) -> str:
        from tkinter import filedialog

        filters = [("JSON", "*.json")] if kind in ("plan", "policy", "manifest", "ci", "comparison", "review-response") else [("Python", "*.py")]
        value = filedialog.askopenfilename(parent=self.root, initialdir=folder, title=_TITLES[kind],
                                           filetypes=(*filters, ("Все файлы", "*")))
        return value if isinstance(value, str) else ""

    def _selected(self) -> TaskObservation | None:
        if self.observation is None:
            return None
        return next((task for task in self.observation.tasks if task.id == self.task_id), None)

    def bind_project(self, project: Project | None) -> None:
        self.project = project
        self.plan_path = None
        self._generation += 1
        self._clear_observation()
        self.status.set("")
        self._render()

    def _clear_observation(self) -> None:
        self._repair_preview = None
        self._review_receipt_preview = None
        self._assignment_preview = self._assignment_handoff = None
        self._receipt_preview = None
        self._manifest_preview = self._base_binding_preview = None
        self.observation = self.quality = self.draft = None
        self.strict_draft = None
        self.review_bundle = self.result_observation = None
        self.acceptance_preview = None
        self.plan_comparison = None
        self._comparison_error = ""
        self.task_id = None
        self.label = ""
        self.scope.set("")
        self.scope_combo.configure(values=())
        self.tree.delete(*self.tree.get_children())

    def _choose(self, kind: str, generation: int, project: Project) -> str:
        try:
            path = self.choose_file(kind, project.path)
        except Exception:  # noqa: BLE001 - picker errors do not expose internal paths.
            self.status.set("Не удалось открыть выбор файла.")
            return ""
        if self._generation != generation or self.project != project or not self._ready:
            return ""
        return path

    def _open_editor(self, project: Project, draft: PlanDraft, source: PlanObservation | None) -> None:
        self._repair_preview = None
        self._review_receipt_preview = None
        self._assignment_preview = self._assignment_handoff = None
        self._receipt_preview = None
        self._manifest_preview = self._base_binding_preview = None
        self.acceptance_preview = None
        self.strict_draft = None
        self._render()
        self.editor = PlanEditor(self.tk, self.ttk, self.root, project, draft, source=source,
                                 submit=self._save_editor, closed=self._editor_closed, start=self.start,
                                 context=self._editor_context, changed=self.changed)
        self.status.set("Редактор плана открыт. Файл записывается только при явном сохранении.")
        self.changed()

    def create_plan(self) -> None:
        if self._ready and self.project is not None and self.editor is None:
            self._open_editor(self.project, PlanDraft(self.project.id), None)

    def edit_copy(self) -> None:
        project, source = self.project, self.observation
        if not self._ready or self.editor is not None or project is None or source is None:
            return
        self._generation += 1
        token = self._generation
        self.status.set("Читаю определения из точного выбранного снимка…")
        self.start(partial(copy_plan, project, source), partial(self._copied, token, project, source),
                   failure=partial(self._failure, token))

    def _copied(self, token: int, project: Project, source: PlanObservation, draft: PlanDraft) -> None:
        if (token == self._generation and self.project == project and self.observation == source
                and self.editor is None):
            self._open_editor(project, draft, source)
        else:
            self.changed()

    def _editor_context(self, editor: PlanEditor) -> int | None:
        return self._generation if self.editor is editor and self.project == editor.project else None

    def _editor_closed(self, editor: PlanEditor, saved: bool) -> None:
        if self.editor is editor:
            self.editor = None
            if not saved and self.project == editor.project and not self.status.get().startswith("RECHECK:"):
                self.status.set("Редактор закрыт. Выбранный снимок не обновлялся.")
        self.changed()

    def _save_editor(self, editor: PlanEditor, draft: PlanDraft, path: str,
                     after: Callable[[], None] | None) -> None:
        if self.editor is not editor or self.project != editor.project or not self._ready:
            editor.failed("Проект или выбранный снимок изменился. Черновик не записан.")
            return
        self._generation += 1
        token = self._generation
        self.start(partial(save_plan, editor.project, draft, path, source=editor.source),
                   partial(self._editor_saved, token, editor, after),
                   failure=partial(self._editor_failed, token, editor))

    def _editor_saved(self, token: int, editor: PlanEditor, after: Callable[[], None] | None,
                      observation: PlanObservation) -> None:
        if (token != self._generation or self.editor is not editor or self.project != editor.project
                or observation.project_id != editor.project.id):
            if self.editor is editor:
                editor.failed("Сохранение относится к другому выбору. Проверьте новое имя и откройте план заново.")
            self.changed()
            return
        self._clear_observation()
        self.plan_path = str(Path(editor.project.path) / observation.relative_path)
        self._loaded(token, observation)
        self.status.set("Новый план сохранён и заново открыт. Назначения, приёмка и запуск не разрешены.")
        editor.finished(after, saved=True)

    def _editor_failed(self, token: int, editor: PlanEditor, message: str) -> None:
        if self.editor is editor:
            current = token == self._generation and self.project == editor.project
            if current and editor.source is not None:
                # A failed copy save may have invalidated the observed original.
                self._clear_observation()
                self.status.set("RECHECK: Сохранение копии не подтверждено. Обновите исходный снимок перед проверкой.")
                self._render()
            editor.failed(message if current else
                          "Выбор изменился; результат не подтверждён. Черновик остался в редакторе.")
        self.changed()

    def choose_plan(self, *, observed: Callable[[PlanObservation | None, str], None] | None = None) -> bool:
        if not self._ready or self.editor is not None or self.project is None:
            return False
        path = self._choose("plan", self._generation, self.project)
        if not path:
            return False
        self.plan_path = path
        return self.refresh_plan(observed=observed)

    def refresh_plan(self, *, observed: Callable[[PlanObservation | None, str], None] | None = None) -> bool:
        if not self._ready or self.editor is not None or self.project is None or self.plan_path is None:
            return False
        self._generation += 1
        token = self._generation
        self._clear_observation()
        self.status.set("Читаю новый снимок плана…")
        self._render()

        def loaded(value: PlanObservation) -> None:
            self._loaded(token, value)
            if observed is not None:
                current = token == self._generation and self.observation is value
                observed(value if current else None, self.status.get() if current else "Выбор изменился.")

        def failed(message: str) -> None:
            self._failure(token, message)
            if observed is not None:
                observed(None, self.status.get() if token == self._generation else "Выбор изменился.")

        self.start(partial(load_plan, self.project, self.plan_path), loaded, failure=failed)
        return True

    def _loaded(self, token: int, observation: PlanObservation) -> None:
        if token == self._generation and self.project is not None and observation.project_id == self.project.id:
            self._populate_plan(observation)
            self.status.set("Снимок плана получен. Никакой запуск или приёмка не разрешены.")
            self._render()
        self.changed()

    def _populate_plan(self, observation: PlanObservation, task_id: str | None = None) -> None:
        self.observation = observation
        for task in observation.tasks:
            first_line = " ".join(task.goal.split())[:80]
            self.tree.insert("", "end", iid=task.id, text=f"{task.id} · {_ACTIONS[task.action]} · {first_line}")
        if observation.tasks:
            selected = next((task for task in observation.tasks if task.id == task_id), observation.tasks[0])
            self._set_task(selected)

    def _failure(self, token: int, message: str) -> None:
        if token == self._generation:
            self._clear_observation()
            self.status.set("RECHECK: " + message.removeprefix("RECHECK: "))
            self._render()
        self.changed()

    def _set_task(self, task: TaskObservation) -> None:
        self.task_id = task.id
        self.quality = self.draft = None
        self.strict_draft = None
        self.result_observation = None
        self.acceptance_preview = None
        self.tree.selection_set(task.id)
        self.scope_combo.configure(values=task.labels)
        self.scope_label.configure(text="Область многофайловой задачи" if task.change_set else "Область выбранной задачи · один Python-файл")
        self.label = task.labels[0] if task.labels else ""
        self.scope.set(self.label)

    def review_task_selected(self, _event=None) -> None:
        selection = self.review_task.get().partition(" · ")[0]
        if self.observation is not None and selection in {task.id for task in self.observation.tasks}:
            self.tree.selection_set(selection)
            self.task_selected()
        self._sync_review_task()

    def task_selected(self, _event=None) -> None:
        selection = self.tree.selection()
        if not selection or selection[0] == self.task_id or self.observation is None:
            return
        if not self._ready or self.editor is not None:
            self.tree.selection_set(self.task_id or ())
            return
        task = next((item for item in self.observation.tasks if item.id == selection[0]), None)
        if task is not None:
            self._generation += 1
            self._set_task(task)
            self.status.set("Выбрана задача. Проверка не выполнялась для этого выбора.")
            self._render()
            self.changed()

    def scope_selected(self, _event=None) -> None:
        task = self._selected()
        label = self.scope.get()
        if not self._ready or self.editor is not None or task is None or label not in task.labels:
            self.scope.set(self.label)
        elif label != self.label:
            self._generation += 1
            self.label = label
            self.quality = self.draft = None
            self.strict_draft = None
            self.result_observation = None
            self.acceptance_preview = None
            self.status.set("Выбран файл. Проверка ещё не выполнялась.")
            self._render()

    def check_quality(self) -> None:
        project, observation, task = self.project, self.observation, self._selected()
        if not self._ready or self.editor is not None or project is None or observation is None or task is None or not self.label:
            return
        if self.review_bundle is not None:
            self.status.set("Используйте проверку закреплённого комплекта.")
            return
        if task.unavailable:
            self.status.set(task.unavailable)
            return
        before = self._generation
        paths = []
        for kind in ("policy", "original", "candidate"):
            path = self._choose(kind, before, project)
            if not path:
                return
            paths.append(path)
        self._generation += 1
        token = self._generation
        self.quality = self.draft = None
        self.strict_draft = None
        self.status.set("Проверяю один файл по закреплённому локальному правилу…")
        self._render()
        work = partial(check_task, project, observation, task_id=task.id, label=self.label,
                       policy_path=paths[0], original_path=paths[1], candidate_path=paths[2])
        self.start(work, partial(self._checked, token), failure=partial(self._failure, token))

    def _checked(self, token: int, quality: QualityObservation) -> None:
        if (token == self._generation and self.project is not None and self.observation is not None
                and quality.project_id == self.project.id and quality.plan_digest == self.observation.digest
                and quality.task_id == self.task_id and quality.label == self.label):
            self.quality = quality
            self.status.set(quality.explanation)
            self._render()
        self.changed()

    def _strict_matches(self, token: int, value: StrictDraftObservation) -> bool:
        selected = self._selected()
        return (self._same_review(token, value.bundle, value.task_id) and selected is not None
                and value.input_revision == selected.input_revision)

    def _prepare_strict(self, bundle: ReviewBundle, task_id: str) -> None:
        if not self._ready or self._acceptance_dialog_open or not self._same_review(self._generation, bundle, task_id):
            return
        self._generation += 1
        token = self._generation
        self.strict_draft = self.draft = None
        self.result_observation = self.acceptance_preview = None
        self.status.set("Сверяю текущие обязательные подтверждения строгого черновика…")
        self._render()
        self.start(partial(prepare_strict_observed_draft, bundle, task_id), partial(self._strict_prepared, token),
                   failure=partial(self._strict_failed, token))

    def _strict_prepared(self, token: int, value: StrictDraftObservation) -> None:
        if token != self._generation:
            self.changed()
            return
        if not self._strict_matches(token, value):
            self._strict_failed(token, "Выбор задачи или черновик не подтверждены.")
            return
        self.strict_draft = value
        self.status.set("Строгий черновик подготовлен только для ручной проверки." if value.copyable else
                        "Строгий черновик недоступен. Причины показаны в области «Показать черновик».")
        self._render()
        self.changed()

    def _strict_failed(self, token: int, _message: str) -> None:
        if token == self._generation:
            self.strict_draft = self.draft = None
            self.result_observation = self.acceptance_preview = None
            self.status.set("RECHECK: Подтверждения или черновик изменились. Обновите снимок и подготовьте заново.")
            self._render()
        self.changed()

    def _can_copy_strict(self) -> bool:
        value = self.strict_draft
        return (self._ready and not self._acceptance_dialog_open and value is not None and value.copyable and
                self._strict_matches(self._generation, value))

    def _copy_strict(self) -> None:
        current = self.strict_draft
        if not self._can_copy_strict() or current is None:
            return
        self._generation += 1
        token = self._generation
        self.strict_draft = None
        self.result_observation = self.acceptance_preview = None
        self.status.set("Заново сверяю весь применимый комплект перед копированием…")
        self._render()
        self.start(partial(prepare_strict_observed_draft, current.bundle, current.task_id,
                           expected_stamps=current.stamps),
                   partial(self._strict_copied, token, current), failure=partial(self._strict_failed, token))

    def _strict_copied(self, token: int, expected: StrictDraftObservation, observed: StrictDraftObservation) -> None:
        if token != self._generation:
            self.changed()
            return
        if (not self._strict_matches(token, observed) or not observed.copyable
                or observed != expected or observed.text is None):
            self._strict_failed(token, "Черновик не совпадает с текущими подтверждениями.")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(observed.text)
        except Exception:  # noqa: BLE001 - a failed explicit copy is not a success.
            self.strict_draft = None
            self.status.set("Не удалось скопировать. Подготовьте строгий черновик заново.")
        else:
            self.strict_draft = observed
            self.status.set("Строгий черновик скопирован для ручной проверки. Ничего не отправлено.")
        self._render()
        self.changed()

    def _draft_matches(self, token: int, value: DraftObservation) -> bool:
        task = self._selected()
        return (token == self._generation and self.project is not None and self.observation is not None
                and task is not None and value.project_id == self.project.id
                and value.plan_digest == self.observation.digest and value.task_id == task.id
                and value.input_revision == task.input_revision and value.authorization == "not_evaluated")

    def prepare_draft(self) -> None:
        if self.assignment_handoff is not None:
            return
        project, observation, task = self.project, self.observation, self._selected()
        if not self._ready or self.editor is not None or project is None or observation is None or task is None:
            return
        if self.review_bundle is not None:
            self._prepare_strict(self.review_bundle, task.id)
            return
        self._generation += 1
        token = self._generation
        self.draft = None
        self.status.set("Сверяю наблюдаемый план для ручного черновика…")
        self._render()
        self.start(partial(prepare_observed_draft, project, observation, task.id), partial(self._drafted, token),
                   failure=partial(self._failure, token))

    def _drafted(self, token: int, draft: DraftObservation) -> None:
        if token == self._generation:
            if not self._draft_matches(token, draft):
                self._failure(token, "Выбор задачи или черновик не подтверждены.")
                return
            self.draft = draft
            self.status.set("Черновик подготовлен только для ручной проверки." if draft.text is not None else
                            "Черновик недоступен. Причина показана в области «Показать черновик».")
            self._render()
        self.changed()

    def copy_draft(self) -> None:
        if self.assignment_handoff is not None:
            self._copy_assignment()
            return
        if self.review_bundle is not None:
            self._copy_strict()
            return
        project, observation, draft = self.project, self.observation, self.draft
        if (not self._ready or self.editor is not None or project is None or observation is None
                or self.review_bundle is not None
                or draft is None or draft.text is None or not self._draft_matches(self._generation, draft)):
            return
        self._generation += 1
        token = self._generation
        self.draft = None
        self.status.set("Повторно сверяю снимок перед копированием…")
        self._render()
        self.start(partial(prepare_observed_draft, project, observation, draft.task_id),
                   partial(self._copied_draft, token, draft), failure=partial(self._failure, token))

    def _copied_draft(self, token: int, expected: DraftObservation, observed: DraftObservation) -> None:
        if token != self._generation:
            self.changed()
            return
        if not self._draft_matches(token, observed) or observed != expected or observed.text is None:
            self._failure(token, "Черновик не совпадает с повторно подтверждённым снимком.")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(observed.text)
        except Exception:  # noqa: BLE001 - a failed explicit copy must never appear successful.
            self.draft = None
            self.status.set("Не удалось скопировать. Подготовьте черновик заново.")
        else:
            self.draft = observed
            self.status.set("Черновик скопирован для ручной проверки. Ничего не отправлено.")
        self._render()
        self.changed()

    def refresh(self, ready: bool) -> None:
        self._ready = ready
        task = self._selected()
        enabled = ready and self.project is not None and self.editor is None
        self.create.configure(state="normal" if enabled else "disabled")
        self.edit.configure(state="normal" if enabled and self.observation is not None else "disabled")
        self.choose.configure(state="normal" if enabled else "disabled")
        self.reload.configure(state="normal" if enabled and self.plan_path is not None else "disabled")
        self.scope_combo.configure(state="readonly" if enabled and task and task.labels else "disabled")
        self.review_task_combo.configure(state="readonly" if enabled and self.observation is not None else "disabled")
        ordinary = enabled and self.review_bundle is None
        self.check_button.configure(state="normal" if ordinary and task and self.label and not task.unavailable else "disabled")
        handoff = self.assignment_handoff
        mode = "assignment" if handoff is not None else "strict" if self.review_bundle is not None else "ordinary"
        if mode != self._draft_mode:
            self.prepare_draft_button.configure(text="Подготовить строгий черновик" if mode != "ordinary" else "Подготовить черновик")
            copy_label = {"assignment": "Копировать пакет назначения", "strict": "Копировать строгий черновик",
                          "ordinary": "Копировать черновик"}[mode]
            self.copy_draft_button.configure(text=copy_label)
            self._draft_mode = mode
        self.prepare_draft_button.configure(state="normal" if enabled and task is not None and handoff is None and
                                            not self._acceptance_dialog_open else "disabled")
        self.review_choose.configure(state="normal" if enabled and self.observation is not None else "disabled")
        self.review_check.configure(state="normal" if enabled and self.review_bundle is not None and task is not None else "disabled")
        self.review_reset.configure(state="normal" if enabled and self.review_bundle is not None else "disabled")
        self.manifest_prepare.configure(state="normal" if self._can_prepare_manifest() else "disabled")
        self.manifest_save.configure(state="normal" if self._can_prepare_manifest() and self.manifest_preview is not None else "disabled")
        self.base_binding_prepare.configure(state="normal" if self._can_prepare_base_binding() else "disabled")
        self.base_binding_confirm.configure(state="normal" if self._can_prepare_base_binding() and self.base_binding_preview is not None else "disabled")
        self.assignment_prepare.configure(state="normal" if self._can_prepare_assignment() else "disabled")
        self.assignment_exception.configure(state="normal" if self._can_prepare_assignment_exception() else "disabled")
        self.assignment_confirm.configure(state="normal" if self._can_confirm_assignment() else "disabled")
        self.receipt_prepare.configure(state="normal" if self._can_prepare_receipt() else "disabled")
        self.receipt_confirm.configure(state="normal" if self._can_confirm_receipt() else "disabled")
        self.repair_prepare.configure(state="normal" if self._can_prepare_repair() else "disabled")
        self.repair_confirm.configure(state="normal" if self._can_confirm_repair() else "disabled")
        self.repair_copy.configure(state="normal" if self._can_prepare_repair(resume=True) else "disabled")
        self.repaired_receipt_prepare.configure(state="normal" if self._can_prepare_receipt(repaired=True) else "disabled")
        self.review_card_copy.configure(state="normal" if self._can_prepare_review_receipt() else "disabled")
        self.ci_card_copy.configure(state="normal" if self._can_copy_ci_card() else "disabled")
        self.review_receipt_prepare.configure(state="normal" if self._can_prepare_review_receipt() else "disabled")
        self.review_receipt_confirm.configure(state="normal" if self._can_confirm_review_receipt() else "disabled")
        self.acceptance_prepare.configure(state="normal" if self._can_preview() else "disabled")
        self.acceptance_confirm.configure(state="normal" if self._can_confirm() else "disabled")
        comparison_enabled = enabled and self.observation is not None and not self._acceptance_dialog_open
        self.compare_button.configure(state="normal" if comparison_enabled else "disabled")
        self.clear_comparison_button.configure(state="normal" if comparison_enabled and
                                              (self.plan_comparison is not None or self._comparison_error) else "disabled")
        can_copy = (ordinary and self.draft is not None and self.draft.text is not None
                    and self._draft_matches(self._generation, self.draft))
        self.copy_draft_button.configure(state="normal" if can_copy or self._can_copy_strict() or self._can_copy_assignment() else "disabled")

    def _render_draft(self) -> None:
        draft = self.draft
        draft_text = (draft.text or draft.explanation) if draft is not None else (
            "Выберите задачу и нажмите «Подготовить черновик». Текст не отправляется и не копируется автоматически. "
            "Разрешение на исполнение не оценено.")
        handoff = self.assignment_handoff
        if handoff is not None:
            self.draft_heading.configure(text="Пакет заявленного назначения · не отправлен, только ручная проверка"
                                         + "\nСтарая ревизия: " + handoff.preview.request.revision)
            draft_text = handoff.text
        elif self.review_bundle is not None:
            checked = self.strict_draft
            self.draft_heading.configure(text="Строгий черновик · только ручная проверка"
                                         + ("\n" + checked.explanation if checked is not None and checked.copyable else ""))
            draft_text = (checked.text or checked.explanation) if checked is not None else (
                "Нажмите «Подготовить строгий черновик». Текущие подтверждения будут проверены заново. "
                "Разрешение на исполнение не оценено.")
        else:
            self.draft_heading.configure(text="Черновик для ручной проверки")
        self.draft_text.configure(state="normal")
        self.draft_text.delete("1.0", "end")
        self.draft_text.insert("1.0", draft_text)
        self.draft_text.configure(state="disabled")

    def _sync_review_task(self) -> None:
        tasks = self.observation.tasks if self.observation is not None else ()
        self.review_task_combo.configure(values=tuple(f"{task.id} · {task.goal}" for task in tasks))
        selected = self._selected()
        self.review_task.set(f"{selected.id} · {selected.goal}" if selected is not None else "")

    def _render(self) -> None:
        if self.project is None:
            summary = "Выберите папку проекта слева."
        elif self.observation is None:
            summary = f"Папка: {self.project.path}\nПлан ещё не выбран или снимок не подтверждён."
            if self.plan_path is not None:
                summary += "\nВыбранный путь: " + self.plan_path
        else:
            summary = (f"План заявляет ID: {self.observation.logical_project} (принадлежность не проверялась)\n"
                       f"Снимок на {_time(self.observation.observed_at)}; текущие изменения не отслеживаются.")
        self.summary.set(summary)
        self._sync_review_task()
        if self.observation is None:
            self.plan_body.grid_remove()
        else:
            self.plan_body.grid()
        if self.observation is None:
            text = ("План ещё не выбран или снимок не подтверждён. Поручение в беседе не становится задачей "
                    "планировщика. Выберите существующий план или нажмите «Создать план…», чтобы заполнить задачи в редакторе. "
                    "Приложение сохранит новый JSON v1 только по вашему выбору и не открывает ссылки из плана.")
            if self.plan_path is not None:
                text += "\n\nВыбранный путь: " + self.plan_path
        else:
            text = (f"Папка проекта: {self.observation.root}\nПлан: {self.observation.relative_path}\n"
                    f"Заявленный ID плана: {self.observation.logical_project}\n"
                    f"SHA-256 снимка: {self.observation.digest}\n\n")
            task = self._selected()
            text += _task_text(task, checked=self.quality is not None) if task is not None else "В плане нет задач."
            if self.quality is not None:
                text += _quality_text(self.quality)
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", text)
        self.details.configure(state="disabled")
        self._render_draft()
        self._render_review()
        self.refresh(self._ready)
