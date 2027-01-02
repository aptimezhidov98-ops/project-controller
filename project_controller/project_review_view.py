"""Workspace review and explicit manual acceptance using the existing local core."""

from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal

from .admission import (
    AcceptanceAssessment,
    Admission,
    read_reviewed_checks,
    relevant_tasks,
)
from .change_set_report import result_view
from .ci_admission import CIProof
from .handoff import looks_sensitive
from .manual_acceptance import (
    AcceptanceExecution,
    AcceptanceIO,
    AcceptanceRequest,
    execute_acceptance,
    preview_acceptance,
)
from .plan_readiness import MAX_MEMBER_VISITS, ReadinessReport, readiness_view
from .project_plan_view import (
    EvidenceStamps,
    PlanObservation,
    PlanViewError,
    ProjectEvidenceReader,
    load_plan,
    project_root_access,
    read_observed_plan,
    require_project_available,
    selected_project_path,
)
from .source_paths import permitted_manifest_path
from .task_plan import decode_snapshot, inspect_plan, is_input_revision
from .workspace_presentation import (
    compilation_observation_text,
    compiler_requirement_lines,
    original_applicability_lines,
)
from .workspace_store import Project


@dataclass(frozen=True)
class ReviewBundle:
    project: Project
    plan: PlanObservation
    plan_pin: str
    manifest: str
    manifest_pin: str
    ci: CIProof | None
    plan_pin_origin: Literal["independent_expected", "locally_generated"] = "independent_expected"

    def __post_init__(self) -> None:
        if ((self.project.id, self.project.path, self.project.device, self.project.inode)
                != (self.plan.project_id, self.plan.root, self.plan.device, self.plan.inode)
                or self.plan.digest != self.plan_pin or not is_input_revision(self.plan_pin)):
            raise PlanViewError("Ожидаемый SHA-256 не совпадает с текущим снимком плана.")
        self._validate_file(self.manifest, self.manifest_pin)
        if self.ci is not None:
            self._validate_file(self.ci.path, self.ci.pin)
            if self.ci.repository_path != self.project.path:
                raise PlanViewError("Подтверждения должны относиться к выбранной папке.")

    def _validate_file(self, path: str, pin: str) -> None:
        relative = selected_project_path(self.project, path)
        if not is_input_revision(pin) or not permitted_manifest_path(relative.as_posix()):
            raise PlanViewError("Выберите безопасный файл внутри проекта и независимо ожидаемый SHA-256.")


@dataclass(frozen=True)
class ResultPanelObservation:
    bundle: ReviewBundle
    task_id: str
    readiness: ReadinessReport
    result: dict[str, object] | None = None
    admission: Admission | None = None
    eligibility: AcceptanceAssessment | None = None
    limit_reached: bool = False


def _observe(bundle: ReviewBundle, task_id: str, reader: ProjectEvidenceReader) -> ResultPanelObservation:
    document = decode_snapshot(read_observed_plan(bundle.project, bundle.plan))
    plan = inspect_plan(document)
    selected = next((task for task in bundle.plan.tasks if task.id == task_id), None)
    if selected is None or looks_sensitive(task_id):
        raise PlanViewError("Выбранная задача не подтверждена.")
    try:
        checks = read_reviewed_checks(document, plan, bundle.manifest, bundle.manifest_pin, bundle.ci,
                                      change_repository=bundle.project.path, reader=reader,
                                      root_check=partial(require_project_available, bundle.project))
    except (OSError, ValueError):
        report = readiness_view(document, plan, None, issue="quality_manifest_unconfirmed")
        return ResultPanelObservation(bundle, task_id, report)
    admissions: dict[str, Admission] = {}
    report = readiness_view(document, plan, checks, admissions=admissions)
    result, eligibility = None, None
    limited = False
    if selected.change_set and selected.input_revision is not None:
        remaining = MAX_MEMBER_VISITS - report["member_visits"]
        cost = len(relevant_tasks(task_id, checks.tasks))
        if remaining:
            result, _ = result_view(checks, task_id, selected.input_revision, bundle.plan_pin)
            # Charge the entire closure, just as readiness does. Never extend
            # the plan-wide budget to produce a positive eligibility claim.
            if cost <= remaining:
                eligibility = checks.acceptance_candidate(task_id)
        limited = cost > remaining
    return ResultPanelObservation(bundle, task_id, report, result, admissions.get(task_id), eligibility, limited)


def observe_review(bundle: ReviewBundle, task_id: str) -> ResultPanelObservation:
    """One local read-only snapshot; never call a model or write a plan."""
    reader = ProjectEvidenceReader(bundle.project)
    with project_root_access(bundle.project):
        observed = _observe(bundle, task_id, reader)
        reader.confirm()
        read_observed_plan(bundle.project, bundle.plan)
    require_project_available(bundle.project)
    return observed


@dataclass(frozen=True)
class AcceptancePreview:
    bundle: ReviewBundle
    task_id: str
    output: str
    request: AcceptanceRequest
    report: dict[str, object]
    code: int
    confirmation: str | None
    stamps: EvidenceStamps


@dataclass(frozen=True)
class AcceptedPlanOutcome:
    report: dict[str, object]
    code: int
    new_bundle: ReviewBundle | None = None
    new_review: ResultPanelObservation | None = None


def _acceptance_request(bundle: ReviewBundle, task_id: str, output: str) -> AcceptanceRequest:
    selected = next((task for task in bundle.plan.tasks if task.id == task_id), None)
    if selected is None or not selected.change_set or selected.input_revision is None or looks_sensitive(task_id):
        raise PlanViewError("Для выбранной задачи ручная приёмка не подтверждена.")
    relative = selected_project_path(bundle.project, output)
    source = Path(bundle.plan.relative_path)
    if (relative.parent != source.parent or relative.name.casefold() == source.name.casefold()
            or relative.suffix.lower() != ".json" or not permitted_manifest_path(relative.as_posix())):
        raise PlanViewError("Выберите отдельное новое имя .json рядом с исходным планом.")
    return AcceptanceRequest(str(Path(bundle.project.path) / source), task_id, selected.input_revision,
                             bundle.manifest, bundle.manifest_pin, bundle.plan_pin, bundle.project.path,
                             bundle.ci, str(Path(bundle.project.path) / relative))


def _acceptance_io(bundle: ReviewBundle, reader: ProjectEvidenceReader) -> AcceptanceIO:
    return AcceptanceIO(bundle.plan.stamp, reader, partial(require_project_available, bundle.project), reader.confirm)


def _manual_fields(report: dict[str, object]) -> dict:
    manual = report.get("manual_acceptance")
    return manual if isinstance(manual, dict) else {}


def preview_selected_acceptance(bundle: ReviewBundle, task_id: str, output: str) -> AcceptancePreview:
    request = _acceptance_request(bundle, task_id, output)
    reader = ProjectEvidenceReader(bundle.project)
    with project_root_access(bundle.project):
        read_observed_plan(bundle.project, bundle.plan)
        report, code = preview_acceptance(request, io=_acceptance_io(bundle, reader))
        confirmation = _manual_fields(report).get("confirmation_sha256")
        if code == 0:
            reader.confirm()
            read_observed_plan(bundle.project, bundle.plan)
            if not isinstance(confirmation, str) or not is_input_revision(confirmation):
                raise PlanViewError("Предварительный просмотр не подтверждён.")
        else:
            confirmation = None
    require_project_available(bundle.project)
    return AcceptancePreview(bundle, task_id, request.output, request, report, code, confirmation, reader.snapshot())


def _uncertain(execution: AcceptanceExecution) -> AcceptedPlanOutcome:
    manual = {**_manual_fields(execution.report), "status": "publication_unconfirmed",
              "reason": "workspace_reopen_unconfirmed", "output_sha256": None}
    return AcceptedPlanOutcome({**execution.report, "manual_acceptance": manual}, 4)


def _open_accepted(preview: AcceptancePreview, execution: AcceptanceExecution) -> AcceptedPlanOutcome:
    bundle = preview.bundle
    published = execution.published
    if published is None:
        return _uncertain(execution)
    opened = load_plan(bundle.project, preview.output)
    if (opened.stamp != published.stamp or opened.digest != published.digest
            or opened.digest != _manual_fields(execution.report).get("output_sha256")):
        return _uncertain(execution)
    new_bundle = ReviewBundle(bundle.project, opened, opened.digest, bundle.manifest, bundle.manifest_pin,
                              bundle.ci, plan_pin_origin="locally_generated")
    try:
        observation = observe_review(new_bundle, preview.task_id)
    except (OSError, ValueError):
        # The writer confirmed the local copy. Later evidence may have
        # changed; readiness is a separate observation, not a second write.
        observation = None
    read_observed_plan(bundle.project, opened)
    return AcceptedPlanOutcome(execution.report, 0, new_bundle, observation)


def confirm_selected_acceptance(preview: AcceptancePreview) -> AcceptedPlanOutcome:
    """Consume only a fresh explicit preview; use the shared no-clobber writer."""
    bundle = preview.bundle
    request = _acceptance_request(bundle, preview.task_id, preview.output)
    if (preview.code != 0 or preview.confirmation is None or request != preview.request
            or not is_input_revision(preview.confirmation)):
        raise PlanViewError("Нужно заново подготовить и подтвердить приёмку.")
    reader = ProjectEvidenceReader(bundle.project, expected=preview.stamps)
    execution = None
    try:
        with project_root_access(bundle.project):
            read_observed_plan(bundle.project, bundle.plan)
            execution = execute_acceptance(request, preview.confirmation, io=_acceptance_io(bundle, reader))
            if execution.code != 0:
                return AcceptedPlanOutcome(execution.report, execution.code)
            outcome = _open_accepted(preview, execution)
        require_project_available(bundle.project)
        return outcome
    except Exception:  # noqa: BLE001 - any known publication must not be reported as a failed write.
        if execution is not None and execution.code == 0:
            return _uncertain(execution)
        raise


def acceptance_status(report: dict[str, object]) -> str:
    status = _manual_fields(report).get("status")
    return status if isinstance(status, str) else "incomplete"


def acceptance_preview_text(preview: AcceptancePreview) -> str:
    if preview.code == 0 and preview.confirmation is not None:
        commit = preview.report.get("result_commit")
        return (f"Предварительный просмотр · задача {preview.task_id}\n"
                f"Коммит результата: {commit}\nНовое имя: {Path(preview.output).name}\n"
                "Только решение reviewed → accepted в новой копии. "
                "До вашего отдельного подтверждения запись не выполняется.")
    return "Предварительный просмотр не подтверждён. Копия не создана." + acceptance_failure_text(preview.report)


def acceptance_failure_text(report: dict[str, object]) -> str:
    parts: list[str] = []
    findings = _manual_fields(report).get("findings")
    if isinstance(findings, list):
        parts.extend(_id(item["task"]) + ": " + _reason(item["reason"]) for item in findings)
    return "\n" + "\n".join(parts) if parts else ""


_PREPARATION = {
    "stopped": "остановлено",
    "requires_recheck": "требуется перепроверка",
    "not_evaluated": "не оценено",
    "not_prepared_in_plan": "не готово по плану",
    "not_prepared": "черновик не готов",
    "ready_for_manual_draft": "готовность к ручному черновику",
}
_REASONS = {
    "mandatory_check_blocked": "Обязательное правило нарушено или ревью требует изменений",
    "mandatory_check_unconfirmed": "Обязательная проверка качества не подтверждена",
    "mandatory_ci_failed": "Обязательная проверка CI завершилась ошибкой",
    "mandatory_ci_unconfirmed": "Обязательная проверка CI не подтверждена",
    "mandatory_quality_unknown": "Нет сведений об обязательной проверке",
    "quality_requirement_conflict": "Обязательное правило отсутствует в комплекте",
    "quality_evidence_unconfirmed": "Файлы проверки не подтверждены",
    "quality_manifest_unconfirmed": "Комплект качества не подтверждён",
    "reviewed_ci_unconfirmed": "Документ CI не подтверждён полностью",
    "preparation_inputs_unconfirmed": "Данные для подготовки не подтверждены",
    "original_applicability_unconfirmed": "Применимость закреплённого исходника не подтверждена",
    "compiler_runtime_unconfirmed": "Точная версия обязательного компилятора CPython не подтверждена",
    "current_result_unconfirmed": "Текущий результат не подтверждён",
    "dependency_unaccepted": "Зависимость ещё не принята по плану",
    "observation_budget_exhausted": "Достигнут предел проверки",
    "accepted_in_plan": "Приёмка указана в плане",
    "incomplete_observation": "Некоторые сведения не подтверждены",
    "empty_plan": "В плане нет задач",
    "plan_observed": "Сведения о готовности получены",
    "planning_only": "Готовность только по плану",
    "prepared": "Обязательные сведения подтверждены для подготовки",
    "acceptance_unconfirmed": "Приёмка результата не подтверждена",
    "result_unverified": "Применимость результата не подтверждена",
    "dispatch_unconfirmed": "Назначение записано, отправка не подтверждена",
    "stale_result": "Результат устарел относительно плана",
    "unknown_input": "Неизвестны входные данные",
    "review_mismatch": "Ревью не совпадает с текущим результатом",
    "changes_requested": "Запрошены изменения",
    "input_revision_mismatch": "Ревизия выбранной задачи изменилась",
    "draft_too_large": "Черновик превышает предел размера",
    "mandatory_quality_stop": "Остановлено обязательной проверкой",
    "mandatory_quality_recheck": "Обязательные сведения требуют перепроверки",
    "plan_state_unverified": "Состояние задачи не подтверждено",
    "unsafe_copy_content": "Текст черновика не может быть безопасно представлен",
    "not_selected": "не выбран для проверки",
    "blob_unverified": "байты не подтверждены",
    "change_unverified": "изменение не подтверждено",
    "rule_observed": "правило проверено",
    "inputs_unconfirmed": "Входы результата не подтверждены",
    "reviewed_inputs_unconfirmed": "Закреплённые входы не подтверждены",
    "result_not_selected": "Результат не выбран",
    "scope_or_identity_unconfirmed": "Область или точный результат не подтверждены",
    "change_set_observed": "Изменение наблюдалось",
}
_REVIEW = {
    "accepted": "Приёмка заявлена в закреплённом плане",
    "reviewed": "Независимое ревью заявлено в закреплённом плане. Ручная приёмка пока не выполнена",
    "changes_requested": "Ревью требует изменений",
    "unverified": "Ревью не подтверждено для текущего результата",
}
_CI = {
    "stop": "обязательная проверка завершилась ошибкой",
    "recheck": "не подтверждено",
    "no_local_veto": "сведения совпадают с закреплённым результатом",
    "not_required": "не требуется по плану",
    "not_evaluated": "не оценивалось",
}
_FILE = {"clear": "нарушений выбранного правила нет", "rejected": "нарушено правило", "unverified": "не проверено"}
_ELIGIBILITY = {
    "eligible": "Готов к отдельной ручной приёмке по наблюдаемым данным. Новое имя и запись ещё не проверены.",
    "blocked": "Ручная приёмка остановлена",
    "incomplete": "Для ручной приёмки нужны подтверждения",
    "already_accepted": "Приёмка уже указана в проверенном плане; новая копия не создавалась",
}
_CI_ISSUE = {"unavailable": "не удалось прочитать", "pin_mismatch": "SHA-256 не совпадает",
             "invalid_document": "некорректный документ", "surplus_task_ids": "лишние записи"}


def _id(value: str | None) -> str:
    return value if value is not None and not looks_sensitive(value) else "скрытый ID"


def _reason(code: str) -> str:
    return _REASONS.get(code, "Состояние требует сверки")


def describe_admission(admission: dict) -> list[str]:
    lines = []
    if "ci_document_issue" in admission:
        lines.append("Документ CI: " + _CI_ISSUE[admission["ci_document_issue"]])
    lines.extend(_id(item["task"]) + ": " + _reason(item["reason"]) for item in admission["findings"])
    if "original_issues" in admission:
        lines.extend(original_applicability_lines(admission["original_issues"]))
    return lines


def describe_strict_draft(report: dict, *, rendered: bool, future_ci: bool) -> str:
    if rendered:
        lines = ["Строгий черновик подготовлен по текущим подтверждениям."]
    elif report["status"] == "prepared":
        lines = ["Черновик превышает предел размера представления. Текст не обрезается."]
    else:
        lines = [_reason(report["reason"])]
    lines.extend(describe_admission(report["admission"]))
    draft = report.get("draft")
    if isinstance(draft, dict) and isinstance(draft.get("quality_after_result"), dict):
        target = draft["quality_after_result"].get("quality_python")
        if isinstance(target, str):
            lines.append("Будущая проверка компиляции результата без исполнения: " + target)
    if future_ci:
        lines.append("Будущие проверки CI выбранной задачи не оценивались.")
    lines.append("Только локальный черновик для ручного просмотра; разрешение на исполнение не оценено.")
    return "\n".join(lines)


def _row_text(row) -> str:
    state = _PREPARATION[row["preparation"]]
    if row["preparation"] == "not_prepared_in_plan" and row["plan_reason"] == "dependency_unaccepted":
        state = "ожидание по плану"
    elif row["preparation"] == "not_prepared_in_plan" and row["plan_reason"] == "accepted_in_plan":
        state = "приёмка указана в плане"
    lines = [f"{_id(row['id'])}: {state} — {_reason(row['reason'])}"]
    if "original_issues" in row:
        lines.extend(original_applicability_lines(row["original_issues"]))
    return "\n".join(lines)


def _repair_budget_values(result: dict[str, object]) -> tuple[int, int, int] | None:
    value = result.get("repair_budget")
    if not isinstance(value, dict) or value.get("scope") != "selected_plan_lineage_only":
        return None
    limit, used, remaining = (value.get(key) for key in ("limit", "used", "remaining"))
    if type(limit) is int and type(used) is int and type(remaining) is int:
        if 0 <= used <= limit and remaining == limit - used:
            return limit, used, remaining
    return None


def repair_budget_exhausted(result: dict[str, object]) -> bool:
    values = _repair_budget_values(result)
    return values is not None and values[2] == 0


def repair_budget_lines(result: dict[str, object]) -> list[str]:
    values = _repair_budget_values(result)
    if values is None:
        return []
    limit, used, remaining = values
    return [f"Лимит ручных исправлений выбранной цепочки. Использовано {used} из {limit}; осталось {remaining}. "
            "Глобальное число попыток не оценено."]


def _repair_progress_lines(result: dict[str, object]) -> list[str]:
    report = result.get("repair_progress")
    if not isinstance(report, dict):
        return []
    status = report.get("status")
    if status == "declared_tree_recurrence":
        entries = report.get("matching_entries")
        labels = (", ".join(str(index) for index in entries) if isinstance(entries, list)
                  and all(type(index) is int and 1 <= index <= 8 for index in entries) else "не подтверждены")
        return ["Текущее отклонённое дерево вновь встречается в заявленной цепочке исправлений. "
                "Текущее нарушение подтверждено локально. Совпадающие записи: " + labels + ".",
                "Причина прежнего отказа и сопоставимость не установлены. Качество модели не оценено.",
                "Перед повтором вручную разберите причину; выбор более подходящей роли — отдельное решение."]
    if status == "no_matching_declared_tree":
        return ["Отклонённое дерево не совпало с прежними в заявленной цепочке; улучшение не подтверждено."]
    if status == "not_comparable":
        return ["Ход исправлений не сопоставлен: текущий результат или полная локальная проверка не подтверждены."]
    return []


_CRITERIA_OBSERVATION = {
    "not_received": "Актуальное заключение не получено либо не подтверждено для текущего результата; актуальных отметок нет.",
    "response_observed": "Полученный ответ наблюдался; это ещё не записанное ревью.",
    "declared": "Заявлено проверяющим для текущего результата; выполнение автоматически не удостоверено.",
}
_CRITERION_STATUS = {"met": "выполнен (met)", "not_met": "не выполнен (not_met)", "unknown": "неизвестно (unknown)"}


def _criteria_lines(result: dict[str, object]) -> list[str]:
    summary = result.get("criteria_review")
    if not isinstance(summary, dict) or not isinstance(summary.get("status"), str):
        return []
    status = summary["status"]
    if status not in _CRITERIA_OBSERVATION or not all(type(summary.get(key)) is int for key in ("total", "met", "not_met", "unknown")):
        return []
    lines = [_CRITERIA_OBSERVATION[status],
             f"Критерии: всего {summary['total']}, выполнено {summary['met']}, не выполнено {summary['not_met']}, неизвестно {summary['unknown']}."]
    checks = summary.get("checks")
    if isinstance(checks, list):
        for mark in checks:
            if not isinstance(mark, dict) or type(mark.get("index")) is not int or not isinstance(mark.get("status"), str):
                continue
            label = _CRITERION_STATUS.get(mark["status"])
            if label is not None:
                if status == "not_received" and mark["status"] == "unknown":
                    label = "нет актуальной отметки (unknown)"
                lines.append(f"Критерий №{mark['index']}: {label}")
    return lines


def _file_heading(file: dict) -> list[str]:
    compilation = file.get("compilation")
    if isinstance(compilation, dict):
        return [f"{file['file']}: импорты — {_FILE[file['import_verdict']]}",
                "  " + compilation_observation_text(compilation)]
    return [f"{file['file']}: {_FILE[file['verdict']]} — {_reason(file['reason'])}"]


def _file_lines(file: dict, *, detailed: bool) -> list[str]:
    parts = _file_heading(file)
    if file["lines"]:
        parts.append("  строки: " + ", ".join(map(str, file["lines"])))
    if file["omitted"]:
        parts.append(f"  Дальнейших замечаний: {file['omitted']}")
    if file["issues"]:
        parts.append("  Разбор неполный: " + ", ".join(file["issues"]))
    if detailed:
        parts.append("  SHA-256 исходника: " + (file["original_sha256"] or "не подтверждено"))
        parts.append("  SHA-256 результата: " + (file["candidate_sha256"] or "не подтверждено"))
    return parts


def result_observation_lines(result: dict[str, object], *, detailed: bool) -> list[str]:
    verdict = {"blocked": "остановлено", "recheck": "требуется перепроверка", "verified_for_scope": "подтверждено для области"}
    parts = ["", "Выбранный многофайловый результат: " + verdict[str(result["verdict"])], _reason(str(result["reason"])),
             _REVIEW.get(str(result["review_status"]), "Ревью не подтверждено")]
    parts.extend(_criteria_lines(result))
    parts.extend(repair_budget_lines(result))
    parts.extend(_repair_progress_lines(result))
    ci = result["ci"]
    if isinstance(ci, dict):
        parts.append("CI: " + _CI.get(ci["status"], "не подтверждено"))
    if result["rule"] is not None:
        parts.append("Правило: " + str(result["rule"]))
    if "quality_mode" in result:
        parts.extend(compiler_requirement_lines(result.get("quality_python"), result.get("compiler_python")))
    files = result["files"]
    if isinstance(files, list):
        for file in files:
            parts.extend(_file_lines(file, detailed=detailed))
    if result["repair_draft"] is not None and not repair_budget_exhausted(result):
        parts.append(("Исправьте указанные проблемы импорта или компиляции; " if "quality_mode" in result
                      else "Исправьте указанные строки; ") + "затем перепроверьте всё изменение и получите свежее ревью.")
    return parts


def _finding_text(value: ResultPanelObservation) -> list[str]:
    if value.eligibility is not None:
        findings = value.eligibility.findings
    elif value.admission is not None:
        findings = tuple(value.admission["findings"])
    else:
        findings = ()
    if value.result is not None and value.eligibility is None:
        # Keep selected-task facts even if the whole eligibility closure was not evaluated.
        source = value.result.get("findings")
        if isinstance(source, list):
            findings = (*findings, *(finding for finding in source if finding not in findings))
    return [_id(finding["task"]) + ": " + _reason(finding["reason"]) for finding in findings]


def _details(value: ResultPanelObservation) -> list[str]:
    bundle = value.bundle
    parts = ["", "Отпечаток наблюдаемого плана: " + bundle.plan.digest,
             ("SHA-256 локально созданной копии: " if bundle.plan_pin_origin == "locally_generated"
              else "Независимо ожидаемый SHA-256 плана: ") + bundle.plan_pin,
             "Ожидаемый SHA-256 комплекта качества: " + bundle.manifest_pin]
    if bundle.ci is not None:
        parts.append("Ожидаемый SHA-256 документа CI: " + bundle.ci.pin)
    if value.result is not None:
        for key, label in (("input_revision", "Ревизия входа"), ("artifact_sha256", "Результат"),
                           ("policy_sha256", "Политика"), ("base_commit", "Исходный коммит"),
                           ("result_commit", "Коммит результата"), ("base_tree", "Исходное дерево"), ("tree", "Дерево результата")):
            parts.append(label + ": " + str(value.result[key] or "не подтверждено"))
    return parts


def review_text(value: ResultPanelObservation, *, detailed: bool = False) -> str:
    report = value.readiness
    parts = ["Готовность по закреплённому комплекту", _reason(report["reason"])]
    if "ci_document_issue" in report:
        parts.append("Документ CI: " + _CI_ISSUE[report["ci_document_issue"]])
    parts.extend(_row_text(row) for row in report["tasks"])
    if value.result is not None:
        parts.extend(result_observation_lines(value.result, detailed=detailed))
    if value.eligibility is not None:
        parts.append(_ELIGIBILITY[value.eligibility.status])
    parts.extend(_finding_text(value))
    if value.limit_reached:
        parts.append("Оценка выбранного результата/приёмки ограничена общим пределом наблюдения.")
    if detailed:
        parts.extend(_details(value))
    parts.extend(("", "Наблюдение не удостоверяет личность проверяющего. Проверки CI не запускались.",
                  "Разрешение на исполнение не оценено. Приёмка записывается только после отдельного подтверждения. Строгий черновик и копирование — отдельным действием в области «Показать черновик»."))
    return "\n".join(parts)
