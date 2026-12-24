"""Rooted workspace entry points for manual repair and restart-safe handoff."""

from dataclasses import dataclass
from pathlib import Path

from .handoff import looks_sensitive
from .manual_repair import (
    RepairExecution,
    RepairIO,
    RepairRequest,
    RepairTarget,
    execute_repair,
    observe_repair_handoff,
    preview_repair,
)
from .project_plan_view import (
    PlanViewError,
    load_plan,
    project_root_access,
    read_observed_plan,
    require_project_available,
    selected_project_path,
)
from .project_review_view import (
    ResultPanelObservation,
    ReviewBundle,
    describe_admission,
    observe_review,
    result_observation_lines,
)
from .project_strict_draft import render_manual_payload
from .source_paths import permitted_manifest_path
from .task_plan import is_input_revision


@dataclass(frozen=True)
class RepairPreview:
    bundle: ReviewBundle
    task_id: str
    request: RepairRequest
    report: dict[str, object]
    code: int
    confirmation: str | None


@dataclass(frozen=True)
class RepairedPlanOutcome:
    report: dict[str, object]
    code: int
    new_bundle: ReviewBundle | None = None
    new_review: ResultPanelObservation | None = None


@dataclass(frozen=True)
class RepairHandoff:
    bundle: ReviewBundle
    task_id: str
    text: str


def _target(bundle: ReviewBundle, task_id: str, *, resume: bool) -> RepairTarget:
    selected = next((task for task in bundle.plan.tasks if task.id == task_id), None)
    if (selected is None or selected.input_revision is None or looks_sensitive(task_id)
            or not (selected.repair_assignment is not None if resume else selected.repair_candidate)):
        raise PlanViewError("Нужен подтверждаемый непринятый результат или записанная попытка исправления.")
    return RepairTarget(str(Path(bundle.project.path) / bundle.plan.relative_path), task_id, selected.input_revision,
                        bundle.manifest, bundle.manifest_pin, bundle.plan_pin, bundle.project.path, bundle.ci)


def _request(bundle: ReviewBundle, task_id: str, output: str) -> RepairRequest:
    target = _target(bundle, task_id, resume=False)
    relative = selected_project_path(bundle.project, output)
    source = Path(bundle.plan.relative_path)
    if (relative.parent != source.parent or relative.name.casefold() == source.name.casefold()
            or relative.suffix.lower() != ".json" or not permitted_manifest_path(relative.as_posix())):
        raise PlanViewError("Выберите отдельное новое имя .json рядом с исходным планом.")
    return RepairRequest(target, str(Path(bundle.project.path) / relative))


def _io(bundle: ReviewBundle) -> RepairIO:
    return RepairIO(bundle.project, bundle.plan.stamp)


def _manual_fields(report: dict[str, object]) -> dict:
    manual = report.get("manual_repair")
    return manual if isinstance(manual, dict) else {}


def repair_status(report: dict[str, object]) -> str:
    status = _manual_fields(report).get("status")
    return status if isinstance(status, str) else "incomplete"


def preview_selected_repair(bundle: ReviewBundle, task_id: str, output: str) -> RepairPreview:
    request = _request(bundle, task_id, output)
    with project_root_access(bundle.project):
        read_observed_plan(bundle.project, bundle.plan)
        report, code = preview_repair(request, io=_io(bundle))
        confirmation = _manual_fields(report).get("confirmation_sha256")
        if code == 0:
            read_observed_plan(bundle.project, bundle.plan)
            if not isinstance(confirmation, str) or not is_input_revision(confirmation):
                raise PlanViewError("Предпросмотр исправления не подтверждён.")
        else:
            confirmation = None
    require_project_available(bundle.project)
    return RepairPreview(bundle, task_id, request, report, code, confirmation)


def _uncertain(execution: RepairExecution) -> RepairedPlanOutcome:
    manual = {**_manual_fields(execution.report), "status": "publication_unconfirmed",
              "reason": "workspace_reopen_unconfirmed", "output_sha256": None}
    return RepairedPlanOutcome({**execution.report, "manual_repair": manual, "handoff": None}, 4)


def _open_repair(preview: RepairPreview, execution: RepairExecution) -> RepairedPlanOutcome:
    bundle, published = preview.bundle, execution.published
    if published is None:
        return _uncertain(execution)
    opened = load_plan(bundle.project, preview.request.output)
    if (opened.stamp != published.stamp or opened.digest != published.digest
            or opened.digest != _manual_fields(execution.report).get("output_sha256")):
        return _uncertain(execution)
    new_bundle = ReviewBundle(bundle.project, opened, opened.digest, bundle.manifest, bundle.manifest_pin,
                              bundle.ci, plan_pin_origin="locally_generated")
    try:
        observation = observe_review(new_bundle, preview.task_id)
    except (OSError, ValueError):
        observation = None
    read_observed_plan(bundle.project, opened)
    return RepairedPlanOutcome(execution.report, 0, new_bundle, observation)


def confirm_selected_repair(preview: RepairPreview) -> RepairedPlanOutcome:
    bundle = preview.bundle
    request = _request(bundle, preview.task_id, preview.request.output)
    if (preview.code != 0 or preview.confirmation is None
            or request != preview.request or not is_input_revision(preview.confirmation)):
        raise PlanViewError("Заново подготовьте запись попытки исправления.")
    execution = None
    try:
        with project_root_access(bundle.project):
            read_observed_plan(bundle.project, bundle.plan)
            execution = execute_repair(request, preview.confirmation, io=_io(bundle))
            if execution.code != 0:
                return RepairedPlanOutcome(execution.report, execution.code)
            outcome = _open_repair(preview, execution)
        require_project_available(bundle.project)
        return outcome
    except Exception:  # noqa: BLE001 - if publication succeeded, reopening can remain unconfirmed.
        if execution is not None and execution.code == 0:
            return _uncertain(execution)
        raise


def selected_repair_handoff(bundle: ReviewBundle, task_id: str) -> RepairHandoff:
    target = _target(bundle, task_id, resume=True)
    with project_root_access(bundle.project):
        read_observed_plan(bundle.project, bundle.plan)
        report, code = observe_repair_handoff(target, io=_io(bundle))
        value = report.get("handoff")
        draft = value.get("draft") if isinstance(value, dict) else None
        text = render_manual_payload(draft) if isinstance(draft, dict) else None
        if code != 0 or text is None:
            raise PlanViewError("Пакет исправления не подтверждён. Нужен прежний закреплённый комплект результата.")
        read_observed_plan(bundle.project, bundle.plan)
    require_project_available(bundle.project)
    return RepairHandoff(bundle, task_id, text)


def repair_preview_text(preview: RepairPreview, *, detailed: bool = False) -> str:
    manual = _manual_fields(preview.report)
    if preview.confirmation is None:
        lines = ["Попытка исправления не подтверждена; файл не создан.",
                 "Нужны точный прежний результат, подтверждённый отказ и актуальные условия подготовки."]
    else:
        lines = ["Предпросмотр попытки исправления · задача " + preview.task_id,
                 "Новый заявленный ID: " + str(manual["assignment_id"]),
                 "Новое имя: " + Path(preview.request.output).name,
                 "Прежний результат и ревью сохранятся как устаревшие; файл ещё не создан."]
        if detailed:
            lines.extend(("Прежняя входная ревизия: " + preview.request.target.revision,
                          "Новая входная ревизия: " + str(manual["new_input_revision"])))
    previous = preview.report.get("previous_result")
    if isinstance(previous, dict):
        lines.extend(result_observation_lines(previous, detailed=detailed))
    preparation = preview.report.get("preparation")
    if isinstance(preparation, dict):
        lines.extend(describe_admission(preparation))
    lines.append("Для повторной проверки CI той же версии обновите её подтверждения, не объявляя исправление. "
                 "Для исправления нужен новый результат с другим деревом; запуск не выполняется.")
    return "\n".join(lines)
