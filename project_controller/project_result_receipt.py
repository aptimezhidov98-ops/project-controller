"""Rooted workspace adapter for explicit receipt of a result, not acceptance."""

from dataclasses import dataclass
from pathlib import Path

from .handoff import looks_sensitive
from .manual_result import (
    ResultExecution,
    ResultIO,
    ResultRequest,
    execute_result,
    preview_result,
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
    observe_review,
    result_observation_lines,
)
from .source_paths import permitted_manifest_path
from .task_plan import is_input_revision, is_task_id


@dataclass(frozen=True)
class ReceiptPreview:
    bundle: ReviewBundle
    task_id: str
    author: str
    output: str
    request: ResultRequest
    report: dict[str, object]
    code: int
    confirmation: str | None


@dataclass(frozen=True)
class ReceivedPlanOutcome:
    report: dict[str, object]
    code: int
    new_bundle: ReviewBundle | None = None
    new_review: ResultPanelObservation | None = None


def _request(bundle: ReviewBundle, task_id: str, author: str, output: str, *, repaired: bool = False) -> ResultRequest:
    selected = next((task for task in bundle.plan.tasks if task.id == task_id), None)
    if (selected is None or not selected.change_set or selected.input_revision is None
            or (selected.repair_assignment if repaired else selected.receipt_assignment) is None or looks_sensitive(task_id)):
        raise PlanViewError("Нужна текущая назначенная многофайловая задача без результата и ревью.")
    if not is_task_id(author) or looks_sensitive(author):
        raise PlanViewError("Укажите допустимый заявленный ID автора.")
    relative = selected_project_path(bundle.project, output)
    source = Path(bundle.plan.relative_path)
    if (relative.parent != source.parent or relative.name.casefold() == source.name.casefold()
            or relative.suffix.lower() != ".json" or not permitted_manifest_path(relative.as_posix())):
        raise PlanViewError("Выберите отдельное новое имя .json рядом с исходным планом.")
    return ResultRequest(str(Path(bundle.project.path) / source), task_id, selected.input_revision,
                         bundle.manifest, bundle.manifest_pin, bundle.plan_pin, bundle.project.path,
                         author, str(Path(bundle.project.path) / relative), repaired=repaired)


def _manual_fields(report: dict[str, object]) -> dict:
    manual = report.get("manual_result")
    return manual if isinstance(manual, dict) else {}


def receipt_status(report: dict[str, object]) -> str:
    status = _manual_fields(report).get("status")
    return status if isinstance(status, str) else "incomplete"


def preview_selected_receipt(bundle: ReviewBundle, task_id: str, author: str, output: str, *,
                             repaired: bool = False) -> ReceiptPreview:
    request = _request(bundle, task_id, author, output, repaired=repaired)
    with project_root_access(bundle.project):
        read_observed_plan(bundle.project, bundle.plan)
        report, code = preview_result(request, io=ResultIO(bundle.project, bundle.plan.stamp))
        confirmation = _manual_fields(report).get("confirmation_sha256")
        if code == 0:
            read_observed_plan(bundle.project, bundle.plan)
            if not isinstance(confirmation, str) or not is_input_revision(confirmation):
                raise PlanViewError("Предпросмотр записи результата не подтверждён.")
        else:
            confirmation = None
    require_project_available(bundle.project)
    return ReceiptPreview(bundle, task_id, author, request.output, request, report, code, confirmation)


def _uncertain(execution: ResultExecution) -> ReceivedPlanOutcome:
    manual = {**_manual_fields(execution.report), "status": "publication_unconfirmed",
              "reason": "workspace_reopen_unconfirmed", "output_sha256": None}
    return ReceivedPlanOutcome({**execution.report, "manual_result": manual}, 4)


def _open_received(preview: ReceiptPreview, execution: ResultExecution) -> ReceivedPlanOutcome:
    bundle, published = preview.bundle, execution.published
    if published is None:
        return _uncertain(execution)
    opened = load_plan(bundle.project, preview.output)
    if (opened.stamp != published.stamp or opened.digest != published.digest
            or opened.digest != _manual_fields(execution.report).get("output_sha256")):
        return _uncertain(execution)
    new_bundle = ReviewBundle(bundle.project, opened, opened.digest, bundle.manifest, bundle.manifest_pin,
                              bundle.ci, plan_pin_origin="locally_generated")
    try:
        # Only re-observe the already explicitly supplied evidence; no CI is run.
        observation = observe_review(new_bundle, preview.task_id)
    except (OSError, ValueError):
        observation = None
    read_observed_plan(bundle.project, opened)
    return ReceivedPlanOutcome(execution.report, 0, new_bundle, observation)


def confirm_selected_receipt(preview: ReceiptPreview) -> ReceivedPlanOutcome:
    bundle = preview.bundle
    request = _request(bundle, preview.task_id, preview.author, preview.output, repaired=preview.request.repaired)
    if (preview.code != 0 or preview.confirmation is None or request != preview.request
            or not is_input_revision(preview.confirmation)):
        raise PlanViewError("Заново подготовьте запись результата.")
    execution = None
    try:
        with project_root_access(bundle.project):
            read_observed_plan(bundle.project, bundle.plan)
            execution = execute_result(request, preview.confirmation, io=ResultIO(bundle.project, bundle.plan.stamp))
            if execution.code != 0:
                return ReceivedPlanOutcome(execution.report, execution.code)
            outcome = _open_received(preview, execution)
        require_project_available(bundle.project)
        return outcome
    except Exception:  # noqa: BLE001 - if publication succeeded, reopening can remain unconfirmed.
        if execution is not None and execution.code == 0:
            return _uncertain(execution)
        raise


def receipt_preview_text(preview: ReceiptPreview, *, detailed: bool = False) -> str:
    report = preview.report
    if preview.code != 0 or preview.confirmation is None:
        lines = ["Запись полученного результата не подтверждена. Файл не создан."]
    else:
        selected = next(task for task in preview.bundle.plan.tasks if task.id == preview.task_id)
        assignment = selected.repair_assignment if preview.request.repaired else selected.receipt_assignment
        lines = ["Предпросмотр записи результата · задача " + preview.task_id,
                 "Заявленный автор: " + preview.author,
                 "Назначение: " + (assignment if assignment and not looks_sensitive(assignment) else "скрытый ID"),
                 "Коммит результата: " + str(report["result_commit"]),
                 "Новое имя: " + Path(preview.output).name,
                 "Только запись полученного результата (produced), не приёмка. Файл ещё не создан."]
        if detailed:
            lines.extend(("Ревизия входа: " + preview.request.revision,
                          "SHA-256 агрегата: " + str(report["artifact_sha256"]),
                          "Дерево результата: " + str(report["tree"]),
                          "SHA-256 ожидаемых байтов новой копии: " + str(_manual_fields(report)["prospective_sha256"])))
    if preview.request.repaired:
        lines.append("Запись исправленного результата требует отличающегося дерева. В новой копии "
                     "устаревший результат будет заменён, старое ревью не переносится.")
    if report.get("task") is not None:
        lines.extend(result_observation_lines(report, detailed=detailed))
    lines.append("Нарушения и непроверенные файлы не становятся принятыми. CI и исполнители не запускаются.")
    return "\n".join(lines)
