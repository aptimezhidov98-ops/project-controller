"""Rooted workspace declaration and explicit manual handoff observation."""

from dataclasses import dataclass
from pathlib import Path

from .handoff import looks_sensitive
from .manual_assignment import (
    EXCEPTION_KIND,
    AssignmentExecution,
    AssignmentIO,
    AssignmentRequest,
    OriginalException,
    execute_assignment,
    preview_assignment,
    reconfirm_assignment_handoff,
    valid_exception_reason,
)
from .project_plan_view import (
    BoundPlanBytes,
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
)
from .project_strict_draft import render_manual_payload
from .source_paths import permitted_manifest_path
from .task_plan import is_input_revision, is_task_id


@dataclass(frozen=True)
class AssignmentPreview:
    bundle: ReviewBundle
    task_id: str
    assignment_id: str
    output: str
    request: AssignmentRequest
    report: dict[str, object]
    code: int
    confirmation: str | None


@dataclass(frozen=True)
class AssignmentHandoff:
    preview: AssignmentPreview
    bundle: ReviewBundle
    published: BoundPlanBytes
    packet: dict[str, object]
    text: str


@dataclass(frozen=True)
class AssignedPlanOutcome:
    report: dict[str, object]
    code: int
    new_bundle: ReviewBundle | None = None
    new_review: ResultPanelObservation | None = None
    handoff: AssignmentHandoff | None = None


def _request(bundle: ReviewBundle, task_id: str, assignment_id: str, output: str,
             exception: OriginalException | None = None) -> AssignmentRequest:
    selected = next((task for task in bundle.plan.tasks if task.id == task_id), None)
    if (selected is None or not selected.assignment_candidate or selected.input_revision is None
            or looks_sensitive(task_id)):
        raise PlanViewError("Нужна текущая готовая многофайловая задача без назначения и результата.")
    if not is_task_id(assignment_id) or looks_sensitive(assignment_id):
        raise PlanViewError("Укажите допустимый ID заявленного назначения.")
    relative = selected_project_path(bundle.project, output)
    source = Path(bundle.plan.relative_path)
    if (relative.parent != source.parent or relative.name.casefold() == source.name.casefold()
            or relative.suffix.lower() != ".json" or not permitted_manifest_path(relative.as_posix())):
        raise PlanViewError("Выберите отдельное новое имя .json рядом с исходным планом.")
    return AssignmentRequest(str(Path(bundle.project.path) / source), task_id, selected.input_revision,
                             bundle.manifest, bundle.manifest_pin, bundle.plan_pin, bundle.project.path,
                             bundle.ci, assignment_id, str(Path(bundle.project.path) / relative), exception)


def _manual_fields(report: dict[str, object]) -> dict:
    manual = report.get("manual_assignment")
    return manual if isinstance(manual, dict) else {}


def assignment_status(report: dict[str, object]) -> str:
    status = _manual_fields(report).get("status")
    return status if isinstance(status, str) else "incomplete"


def _io(bundle: ReviewBundle) -> AssignmentIO:
    return AssignmentIO(bundle.project, bundle.plan.stamp)


def preview_selected_assignment(bundle: ReviewBundle, task_id: str, assignment_id: str, output: str, *,
                                exception: OriginalException | None = None) -> AssignmentPreview:
    request = _request(bundle, task_id, assignment_id, output, exception)
    with project_root_access(bundle.project):
        read_observed_plan(bundle.project, bundle.plan)
        report, code = preview_assignment(request, io=_io(bundle))
        confirmation = _manual_fields(report).get("confirmation_sha256")
        if code == 0 or "original_exception_offer" in report:
            read_observed_plan(bundle.project, bundle.plan)
        if code == 0:
            if not isinstance(confirmation, str) or not is_input_revision(confirmation):
                raise PlanViewError("Предпросмотр назначения не подтверждён.")
        else:
            confirmation = None
    require_project_available(bundle.project)
    return AssignmentPreview(bundle, task_id, assignment_id, request.output, request, report, code, confirmation)


def original_exception_issue(preview: AssignmentPreview) -> str | None:
    offer = preview.report.get("original_exception_offer")
    if (preview.code != 4 or preview.confirmation is not None or preview.request.exception is not None
            or not isinstance(offer, dict) or offer.get("kind") != EXCEPTION_KIND):
        return None
    issue = offer.get("issue_sha256")
    return issue if isinstance(issue, str) and is_input_revision(issue) else None


def preview_original_exception(preview: AssignmentPreview, reason: str) -> AssignmentPreview:
    issue = original_exception_issue(preview)
    if issue is None or not valid_exception_reason(reason):
        raise PlanViewError("Нужны актуальное замечание исходника и явная ограниченная причина.")
    return preview_selected_assignment(preview.bundle, preview.task_id, preview.assignment_id, preview.output,
                                       exception=OriginalException(issue, reason))


def _uncertain(execution: AssignmentExecution) -> AssignedPlanOutcome:
    manual = {**_manual_fields(execution.report), "status": "publication_unconfirmed",
              "reason": "workspace_reopen_unconfirmed", "output_sha256": None}
    return AssignedPlanOutcome({**execution.report, "manual_assignment": manual, "handoff": None}, 4)


def _packet(preview: AssignmentPreview, new_bundle: ReviewBundle, execution: AssignmentExecution) -> AssignmentHandoff | None:
    packet, published = execution.report.get("handoff"), execution.published
    if not isinstance(packet, dict) or published is None or not isinstance(packet.get("draft"), dict):
        return None
    draft = packet["draft"]
    task = next((task for task in new_bundle.plan.tasks if task.id == preview.task_id), None)
    if (task is None or task.receipt_assignment != preview.assignment_id
            or draft.get("assignment_id") != task.receipt_assignment or draft.get("input_revision") != task.input_revision
            or packet.get("source_input_revision") != preview.request.revision
            or packet.get("kind") != "manual_declared_assignment_v1" or packet.get("status") != "manual_review_only"
            or packet.get("authorization") != "not_evaluated" or packet.get("dispatch") != "not_observed"):
        return None
    text = render_manual_payload(draft)
    return AssignmentHandoff(preview, new_bundle, published, packet, text) if text is not None else None


def _open_assigned(preview: AssignmentPreview, execution: AssignmentExecution) -> AssignedPlanOutcome:
    bundle, published = preview.bundle, execution.published
    if published is None:
        return _uncertain(execution)
    opened = load_plan(bundle.project, preview.output)
    if (opened.stamp != published.stamp or opened.digest != published.digest
            or opened.digest != _manual_fields(execution.report).get("output_sha256")):
        return _uncertain(execution)
    new_bundle = ReviewBundle(bundle.project, opened, opened.digest, bundle.manifest, bundle.manifest_pin,
                              bundle.ci, plan_pin_origin="locally_generated")
    handoff = _packet(preview, new_bundle, execution)
    try:
        observation = observe_review(new_bundle, preview.task_id)
    except (OSError, ValueError):
        observation = None
    read_observed_plan(bundle.project, opened)
    return AssignedPlanOutcome(execution.report, 0, new_bundle, observation, handoff)


def confirm_selected_assignment(preview: AssignmentPreview) -> AssignedPlanOutcome:
    bundle = preview.bundle
    request = _request(bundle, preview.task_id, preview.assignment_id, preview.output, preview.request.exception)
    if (preview.code != 0 or preview.confirmation is None or request != preview.request
            or not is_input_revision(preview.confirmation)):
        raise PlanViewError("Заново подготовьте заявленное назначение.")
    execution = None
    try:
        with project_root_access(bundle.project):
            read_observed_plan(bundle.project, bundle.plan)
            execution = execute_assignment(request, preview.confirmation, io=_io(bundle))
            if execution.code != 0:
                return AssignedPlanOutcome(execution.report, execution.code)
            outcome = _open_assigned(preview, execution)
        require_project_available(bundle.project)
        return outcome
    except Exception:  # noqa: BLE001 - if publication succeeded, reopening can remain unconfirmed.
        if execution is not None and execution.code == 0:
            return _uncertain(execution)
        raise


def reconfirm_selected_handoff(value: AssignmentHandoff) -> AssignmentHandoff:
    """Reread the exact source, saved copy and evidence before an explicit clipboard action."""
    preview, bundle = value.preview, value.bundle
    previous = preview.bundle
    if (preview.confirmation is None or not is_input_revision(preview.confirmation)
            or _request(previous, preview.task_id, preview.assignment_id, preview.output,
                        preview.request.exception) != preview.request
            or (bundle.project, bundle.manifest, bundle.manifest_pin, bundle.ci)
            != (previous.project, previous.manifest, previous.manifest_pin, previous.ci)
            or bundle.plan_pin_origin != "locally_generated"
            or bundle.plan.digest != value.published.digest or bundle.plan.stamp != value.published.stamp):
        raise PlanViewError("Пакет назначения не подтверждён.")
    with project_root_access(bundle.project):
        read_observed_plan(bundle.project, bundle.plan)
        read_observed_plan(preview.bundle.project, preview.bundle.plan)
        packet = reconfirm_assignment_handoff(preview.request, preview.confirmation, value.published, io=_io(preview.bundle))
        draft = packet.get("draft")
        if packet != value.packet or not isinstance(draft, dict) or render_manual_payload(draft) != value.text:
            raise PlanViewError("Пакет назначения изменился.")
        read_observed_plan(bundle.project, bundle.plan)
    require_project_available(bundle.project)
    return value


_REASONS = {
    "ready_task_unconfirmed": "Задача не готова к декларации или выбранный ID уже использован.",
    "prework_manifest_unconfirmed": "Нужен закреплённый комплект до получения результата (результирующий коммит не выбран).",
    "strict_preparation_unconfirmed": "Обязательные подтверждения строгой подготовки не пройдены.",
    "pinned_inputs_unconfirmed": "Закреплённые входы или новое имя не подтверждены.",
}


def assignment_preview_text(preview: AssignmentPreview, *, detailed: bool = False) -> str:
    manual = _manual_fields(preview.report)
    if preview.confirmation is None:
        lines = ["Предпросмотр назначения не подтверждён. Файл не создан.",
                 _REASONS.get(manual.get("reason", ""), "Требуется перепроверка.")]
    else:
        lines = ["Предпросмотр заявленного назначения · задача " + preview.task_id,
                 "Заявленный ID: " + preview.assignment_id,
                 "Новое имя: " + Path(preview.output).name,
                 "Изменится входная ревизия. Ручной пакет появится только после подтверждённой записи новой копии."]
        if detailed:
            lines.extend(("Старая ревизия входа: " + preview.request.revision,
                          "Новая ревизия входа: " + str(manual["new_input_revision"]),
                          "SHA-256 ожидаемой копии: " + str(manual["prospective_sha256"])))
    if original_exception_issue(preview) is not None:
        lines.append("Допустим отдельный предпросмотр ручного исключения для этой задачи. "
                     "Укажите причину; обычная строгая подготовка остаётся неподтверждённой.")
    if preview.confirmation is not None and preview.request.exception is not None:
        lines.append("Ручное исключение только для этого назначения. Применимость исходника не подтверждена; "
                     "проверка результата и приёмка не обходятся.")
    preparation = preview.report.get("preparation")
    if isinstance(preparation, dict):
        lines.extend(describe_admission(preparation["admission"]))
    lines.append("Это только декларация в плане, не разрешение на запуск, физическое назначение или резервирование.")
    return "\n".join(lines)
