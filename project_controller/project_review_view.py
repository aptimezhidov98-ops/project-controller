"""Read-only workspace review of the same pinned inputs used by the local CLI."""

from dataclasses import dataclass
from functools import partial

from .admission import (
    AcceptanceAssessment,
    Admission,
    read_reviewed_checks,
    relevant_tasks,
)
from .change_set_report import result_view
from .ci_admission import CIProof
from .handoff import looks_sensitive
from .plan_readiness import MAX_MEMBER_VISITS, ReadinessReport, readiness_view
from .project_plan_view import (
    PlanObservation,
    PlanViewError,
    ProjectEvidenceReader,
    project_root_access,
    read_observed_plan,
    require_project_available,
    selected_project_path,
)
from .source_paths import permitted_manifest_path
from .task_plan import decode_snapshot, inspect_plan, is_input_revision
from .workspace_store import Project


@dataclass(frozen=True)
class ReviewBundle:
    project: Project
    plan: PlanObservation
    plan_pin: str
    manifest: str
    manifest_pin: str
    ci: CIProof | None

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


def _row_text(row) -> str:
    state = _PREPARATION[row["preparation"]]
    if row["preparation"] == "not_prepared_in_plan" and row["plan_reason"] == "dependency_unaccepted":
        state = "ожидание по плану"
    elif row["preparation"] == "not_prepared_in_plan" and row["plan_reason"] == "accepted_in_plan":
        state = "приёмка указана в плане"
    return f"{_id(row['id'])}: {state} — {_reason(row['reason'])}"


def _result_text(result: dict[str, object], *, detailed: bool) -> list[str]:
    verdict = {"blocked": "остановлено", "recheck": "требуется перепроверка", "verified_for_scope": "подтверждено для области"}
    parts = ["", "Выбранный многофайловый результат: " + verdict[str(result["verdict"])], _reason(str(result["reason"])),
             _REVIEW.get(str(result["review_status"]), "Ревью не подтверждено")]
    ci = result["ci"]
    if isinstance(ci, dict):
        parts.append("CI: " + _CI.get(ci["status"], "не подтверждено"))
    if result["rule"] is not None:
        parts.append("Правило: " + str(result["rule"]))
    files = result["files"]
    if isinstance(files, list):
        for file in files:
            parts.append(f"{file['file']}: {_FILE[file['verdict']]} — {_reason(file['reason'])}")
            if file["lines"]:
                parts.append("  строки: " + ", ".join(map(str, file["lines"])))
            if file["omitted"]:
                parts.append(f"  Дальнейших замечаний: {file['omitted']}")
            if file["issues"]:
                parts.append("  Разбор неполный: " + ", ".join(file["issues"]))
            if detailed:
                parts.append("  SHA-256 исходника: " + (file["original_sha256"] or "не подтверждено"))
                parts.append("  SHA-256 результата: " + (file["candidate_sha256"] or "не подтверждено"))
    if result["repair_draft"] is not None:
        parts.append("Исправьте указанные строки; затем перепроверьте всё изменение и получите свежее ревью.")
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
             "Независимо ожидаемый SHA-256 плана: " + bundle.plan_pin,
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
        parts.extend(_result_text(value.result, detailed=detailed))
    if value.eligibility is not None:
        parts.append(_ELIGIBILITY[value.eligibility.status])
    parts.extend(_finding_text(value))
    if value.limit_reached:
        parts.append("Оценка выбранного результата/приёмки ограничена общим пределом наблюдения.")
    if detailed:
        parts.extend(_details(value))
    parts.extend(("", "Наблюдение не удостоверяет личность проверяющего. Проверки CI не запускались.",
                  "Разрешение на исполнение не оценено. Приёмка, запись и строгий черновик здесь ещё не выполняются."))
    return "\n".join(parts)
