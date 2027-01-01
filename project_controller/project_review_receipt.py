"""Workspace adapter for an explicitly received independent review declaration."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .handoff import looks_sensitive
from .manual_review import (
    ReviewExecution,
    ReviewIO,
    ReviewRequest,
    ReviewTarget,
    ci_card,
    execute_review,
    preview_review,
    render_review_card,
    review_card,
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
from .task_plan import is_input_revision


@dataclass(frozen=True)
class ReviewCard:
    bundle: ReviewBundle
    task_id: str
    text: str
    advisory_omitted: bool = False


@dataclass(frozen=True)
class ReviewReceiptPreview:
    bundle: ReviewBundle
    task_id: str
    request: ReviewRequest
    report: dict[str, object]
    code: int
    confirmation: str | None


@dataclass(frozen=True)
class ReviewedPlanOutcome:
    report: dict[str, object]
    code: int
    new_bundle: ReviewBundle | None = None
    new_review: ResultPanelObservation | None = None


def _target(bundle: ReviewBundle, task_id: str) -> ReviewTarget:
    selected = next((task for task in bundle.plan.tasks if task.id == task_id), None)
    if selected is None or not selected.review_candidate or selected.input_revision is None or looks_sensitive(task_id):
        raise PlanViewError("Нужен текущий полученный многофайловый результат без ревью.")
    return ReviewTarget(str(Path(bundle.project.path) / bundle.plan.relative_path), task_id, selected.input_revision,
                        bundle.manifest, bundle.manifest_pin, bundle.plan_pin, bundle.project.path, bundle.ci)


def _request(bundle: ReviewBundle, task_id: str, response: str, output: str) -> ReviewRequest:
    target = _target(bundle, task_id)
    source = Path(bundle.plan.relative_path)
    selected = selected_project_path(bundle.project, output)
    received = selected_project_path(bundle.project, response)
    if (selected.parent != source.parent or selected.name.casefold() == source.name.casefold()
            or selected.suffix.lower() != ".json" or not permitted_manifest_path(selected.as_posix())
            or not permitted_manifest_path(received.as_posix())):
        raise PlanViewError("Выберите полученное JSON-заключение в проекте и отдельную новую копию плана.")
    return ReviewRequest(target, str(Path(bundle.project.path) / received), str(Path(bundle.project.path) / selected))


def _io(bundle: ReviewBundle) -> ReviewIO:
    return ReviewIO(bundle.project, bundle.plan.stamp)


def selected_review_card(bundle: ReviewBundle, task_id: str) -> ReviewCard:
    target = _target(bundle, task_id)
    with project_root_access(bundle.project):
        read_observed_plan(bundle.project, bundle.plan)
        report, code = review_card(target, io=_io(bundle))
        card = report.get("review_card")
        if code != 0 or not isinstance(card, dict):
            raise PlanViewError("Карточка независимой проверки не подтверждена.")
        read_observed_plan(bundle.project, bundle.plan)
        text = render_review_card(card)
    require_project_available(bundle.project)
    return ReviewCard(bundle, task_id, text, report.get("contract_review_status") == "omitted_output_limit")


def selected_ci_card(bundle: ReviewBundle, task_id: str, ids: Sequence[str]) -> ReviewCard:
    if bundle.ci is not None or not any(task.id == task_id and task.ci_required for task in bundle.plan.tasks):
        raise PlanViewError("Выберите комплект без CI для задачи с обязательными проверками.")
    target = _target(bundle, task_id)
    with project_root_access(bundle.project):
        read_observed_plan(bundle.project, bundle.plan)
        text, code = ci_card(target, ids, io=_io(bundle))
        if code != 0:
            raise PlanViewError("Карточка CI не подтверждена.")
        read_observed_plan(bundle.project, bundle.plan)
    require_project_available(bundle.project)
    return ReviewCard(bundle, task_id, text)


def _manual_fields(report: dict[str, object]) -> dict:
    manual = report.get("manual_review")
    return manual if isinstance(manual, dict) else {}


def review_receipt_status(report: dict[str, object]) -> str:
    status = _manual_fields(report).get("status")
    return status if isinstance(status, str) else "incomplete"


def preview_selected_review(bundle: ReviewBundle, task_id: str, response: str, output: str) -> ReviewReceiptPreview:
    request = _request(bundle, task_id, response, output)
    with project_root_access(bundle.project):
        read_observed_plan(bundle.project, bundle.plan)
        report, code = preview_review(request, io=_io(bundle))
        confirmation = _manual_fields(report).get("confirmation_sha256")
        if code == 0:
            read_observed_plan(bundle.project, bundle.plan)
            if not isinstance(confirmation, str) or not is_input_revision(confirmation):
                raise PlanViewError("Предпросмотр ревью не подтверждён.")
        else:
            confirmation = None
    require_project_available(bundle.project)
    return ReviewReceiptPreview(bundle, task_id, request, report, code, confirmation)


def _uncertain(execution: ReviewExecution) -> ReviewedPlanOutcome:
    manual = {**_manual_fields(execution.report), "status": "publication_unconfirmed",
              "reason": "workspace_reopen_unconfirmed", "output_sha256": None}
    return ReviewedPlanOutcome({**execution.report, "manual_review": manual}, 4)


def _open_reviewed(preview: ReviewReceiptPreview, execution: ReviewExecution) -> ReviewedPlanOutcome:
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
    return ReviewedPlanOutcome(execution.report, 0, new_bundle, observation)


def confirm_selected_review(preview: ReviewReceiptPreview, *, attested_source: bool) -> ReviewedPlanOutcome:
    bundle = preview.bundle
    request = _request(bundle, preview.task_id, preview.request.response, preview.request.output)
    if (attested_source is not True or preview.code != 0 or preview.confirmation is None
            or request != preview.request or not is_input_revision(preview.confirmation)):
        raise PlanViewError("Заново подготовьте запись полученного ревью и подтвердите источник.")
    execution = None
    try:
        with project_root_access(bundle.project):
            read_observed_plan(bundle.project, bundle.plan)
            execution = execute_review(request, preview.confirmation, attested_source=True, io=_io(bundle))
            if execution.code != 0:
                return ReviewedPlanOutcome(execution.report, execution.code)
            outcome = _open_reviewed(preview, execution)
        require_project_available(bundle.project)
        return outcome
    except Exception:  # noqa: BLE001 - if publication succeeded, reopening can remain unconfirmed.
        if execution is not None and execution.code == 0:
            return _uncertain(execution)
        raise


def criteria_review_incomplete(report: dict[str, object]) -> bool:
    manual = _manual_fields(report)
    return manual.get("status") == "incomplete" and manual.get("reason") == "criteria_review_incomplete"


def review_receipt_text(preview: ReviewReceiptPreview, *, detailed: bool = False) -> str:
    manual, report = _manual_fields(preview.report), preview.report
    if preview.confirmation is None:
        if criteria_review_incomplete(report):
            lines = ["Неполное заключение: для reviewed все критерии должны быть отмечены met.",
                     "Дополните ответ к тому же текущему результату. Заключение не записано, файл не создан."]
        else:
            lines = ["Заключение не подтверждено; файл не создан.",
                     "Нужны полученное заключение, точный текущий результат и совпадающие отпечатки."]
    else:
        decision = "Проверено (reviewed)" if manual.get("decision") == "reviewed" else "Требуются исправления (changes_requested)"
        lines = ["Предпросмотр записи полученного ревью · задача " + preview.task_id,
                 "Заявленный проверяющий: " + str(manual["reviewer"]), "Заключение: " + decision,
                 "Новое имя: " + Path(preview.request.output).name,
                 "Файл ещё не создан. Личность и независимость проверяющего системой не удостоверяются."]
        if detailed:
            lines.extend(("SHA-256 полученного заключения: " + str(manual["response_sha256"]),
                          "Ревизия входа: " + preview.request.target.revision,
                          "SHA-256 ожидаемой копии: " + str(manual["prospective_sha256"])))
    if report.get("task") is not None:
        lines.extend(result_observation_lines(report, detailed=detailed))
    lines.append("Ревью не заменяет проверку качества, CI или отдельную ручную приёмку.")
    return "\n".join(lines)
