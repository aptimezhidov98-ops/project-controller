"""Editable definitions only; the existing v1 plan inspector decides readiness."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

from .ci_admission import ci_policy_digest
from .github import GitHubError, is_literal_branch_ref, validate_repository
from .project_plan_view import PlanObservation, PlanViewError, read_observed_plan
from .quality_modes import is_change_set_mode as is_change_set_mode
from .quality_modes import supports_criteria_review
from .task_plan import (
    MANUAL_CRITERIA_REVIEW,
    MANUAL_REPAIR_LIMIT,
    MAX_BYTES,
    MAX_ENTRIES,
    MAX_TASKS,
    PlanError,
    decode_snapshot,
    inspect_plan,
    is_task_id,
)
from .workspace_store import Project


@dataclass(frozen=True)
class TaskDefinition:
    id: str
    goal: str
    role: str
    criteria: tuple[str, ...]
    scope: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    inputs: tuple[tuple[str, str | None], ...] = ()

    def document(self) -> dict[str, object]:
        return {
            "id": self.id, "goal": self.goal, "role": self.role,
            "criteria": list(self.criteria), "scope": list(self.scope),
            "constraints": list(self.constraints), "depends_on": list(self.depends_on),
            "inputs": dict(self.inputs),
        }


@dataclass(frozen=True)
class PlanDraft:
    logical_project: str
    tasks: tuple[TaskDefinition, ...] = ()


def _text(value: str, field: str, maximum: int) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise PlanViewError(f"{field}: нужен непустой текст (до {maximum} символов, без нулевых символов).")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise PlanViewError(f"{field}: недопустимый текст Unicode.") from error


def _entries(values: tuple[str, ...], field: str, *, required: bool = False) -> None:
    if not isinstance(values, tuple) or len(values) > MAX_ENTRIES or (required and not values):
        raise PlanViewError(f"{field}: {'от 1 до' if required else 'не более'} {MAX_ENTRIES} записей.")
    for value in values:
        _text(value, field, 512)


def _identifier(value: str, field: str) -> None:
    if not is_task_id(value):
        raise PlanViewError(f"{field}: 1–64 символа A–Z, a–z, 0–9, точка, дефис или подчёркивание; начало — буква или цифра.")


def _validate_inputs(inputs: tuple[tuple[str, str | None], ...]) -> None:
    if not isinstance(inputs, tuple) or len(inputs) > MAX_ENTRIES:
        raise PlanViewError(f"Входные данные: не более {MAX_ENTRIES} записей.")
    keys = set()
    for entry in inputs:
        if not isinstance(entry, tuple) or len(entry) != 2:
            raise PlanViewError("Входные данные: нужна пара ключа и версии.")
        key, value = entry
        _identifier(key, "Ключ входных данных")
        if key in keys:
            raise PlanViewError("Входные данные: повторяющиеся ключи.")
        keys.add(key)
        if value is not None:
            _text(value, "Версия входных данных", 128)


def validate_definition(task: TaskDefinition) -> None:
    _identifier(task.id, "ID задачи")
    _identifier(task.role, "Роль")
    _text(task.goal, "Цель", 512)
    _entries(task.criteria, "Критерии", required=True)
    _entries(task.scope, "Область задачи")
    _entries(task.constraints, "Ограничения")
    if (not isinstance(task.depends_on, tuple) or len(task.depends_on) > MAX_ENTRIES
            or not all(is_task_id(key) for key in task.depends_on)
            or len(set(task.depends_on)) != len(task.depends_on)):
        raise PlanViewError("Зависимости: недопустимые или повторяющиеся ID либо слишком много записей.")
    _validate_inputs(task.inputs)


def declare_ci_requirements(task: TaskDefinition, repository: str, branch: str,
                            check_ids: tuple[str, ...]) -> TaskDefinition:
    """Only add a declared CI policy to an editable definition, without evidence."""
    validate_definition(task)
    if any(key.startswith("ci_") for key, _ in task.inputs) or len(task.inputs) + 3 > MAX_ENTRIES:
        raise PlanViewError("Уже есть входы CI или недостаточно места для трёх новых входов; прежние ключи не заменяются.")
    _text(repository, "Репозиторий CI", 128)
    _text(branch, "Ветка CI", 128)
    try:
        validate_repository(repository)
    except GitHubError as error:
        raise PlanViewError("Репозиторий CI: нужен точный OWNER/REPO.") from error
    if not is_literal_branch_ref(branch):
        raise PlanViewError("Ветка CI: нужно точное имя ветки без сокращений и пробелов.")
    try:
        policy = ci_policy_digest(check_ids)
    except ValueError as error:
        raise PlanViewError("Нужны 1–64 разных точных ID проверок до 128 печатных символов; "
                            "пустые строки и внешние пробелы недопустимы.") from error
    amended = replace(task, inputs=task.inputs + (
        ("ci_repository", repository), ("ci_branch", branch), ("ci_policy", policy),
    ))
    validate_definition(amended)
    return amended


def configure_manual_review_options(task: TaskDefinition, repair_limit: int | None, all_criteria: bool) -> TaskDefinition:
    """Edit only declared options for a new definition, not an existing result or history."""
    validate_definition(task)
    if repair_limit is not None and (type(repair_limit) is not int or not 0 <= repair_limit <= 8):
        raise PlanViewError("Лимит ручных исправлений: не задан или целое число от 0 до 8.")
    if type(all_criteria) is not bool:
        raise PlanViewError("Выберите режим ручного ревью критериев.")
    inputs = dict(task.inputs)
    if all_criteria and not supports_criteria_review(inputs.get("quality_mode")):
        raise PlanViewError("Обязательные отметки всех критериев требуют режима многофайловой проверки Python.")
    for key, value in ((MANUAL_REPAIR_LIMIT, None if repair_limit is None else str(repair_limit)),
                       (MANUAL_CRITERIA_REVIEW, "all" if all_criteria else None)):
        if value is None:
            inputs.pop(key, None)
        else:
            inputs[key] = value
    amended = replace(task, inputs=tuple(inputs.items()))
    validate_definition(amended)
    return amended


_GRAPH_ERRORS = {
    "Invalid v1 plan schema.": "План не соответствует схеме v1.",
    "Plan contains duplicate task IDs.": "В плане повторяются идентификаторы задач.",
    "Plan contains a missing dependency.": "В плане указана отсутствующая зависимость.",
    "Plan contains a dependency cycle.": "В плане есть цикл зависимостей. Измените связи между задачами.",
}


def serialize_plan(draft: PlanDraft) -> bytes:
    _identifier(draft.logical_project, "ID плана")
    if not isinstance(draft.tasks, tuple) or not 1 <= len(draft.tasks) <= MAX_TASKS:
        raise PlanViewError(f"Добавьте от 1 до {MAX_TASKS} задач.")
    for task in draft.tasks:
        try:
            validate_definition(task)
        except PlanViewError as error:
            raise PlanViewError(f"Задача {task.id}: {error}") from error
    document = {"schema_version": 1, "project": draft.logical_project,
                "tasks": [task.document() for task in draft.tasks]}
    data = (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(data) > MAX_BYTES:
        raise PlanViewError("План превышает 256 КиБ в UTF-8. Сократите текст или число задач.")
    try:
        inspect_plan(decode_snapshot(data))
    except (PlanError, ValueError) as error:
        raise PlanViewError(_GRAPH_ERRORS.get(str(error), "Не удалось подтвердить план v1.")) from error
    return data


def copy_plan(project: Project, source: PlanObservation) -> PlanDraft:
    # Read the complete exact source, not the UI's intentionally limited summary.
    data = read_observed_plan(project, source)
    try:
        document = decode_snapshot(data)
        inspect_plan(document)
    except (PlanError, ValueError) as error:
        raise PlanViewError("Исходный снимок плана не подтверждён.") from error
    tasks = []
    for row in document["tasks"]:
        task = TaskDefinition(row["id"], row["goal"], row["role"], tuple(row["criteria"]),
                              tuple(row["scope"]), tuple(row["constraints"]), tuple(row["depends_on"]),
                              tuple(row["inputs"].items()))
        validate_definition(task)
        tasks.append(task)
    # No assignments, results, review, or evidence metadata enter this draft.
    return PlanDraft(document["project"], tuple(tasks))
