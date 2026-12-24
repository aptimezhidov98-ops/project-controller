"""Read-only comparison of two explicitly selected local plan snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .project_plan_view import (
    PlanObservation,
    PlanViewError,
    load_plan,
    read_observed_plan,
)
from .task_plan import PlanRow, decode_snapshot, inspect_plan
from .workspace_store import Project

_STAGES = {
    "blocked": "ожидание",
    "ready": "готовность заявлена",
    "assigned": "назначено",
    "produced": "результат заявлен",
    "reviewed": "проверено",
    "accepted": "приёмка заявлена",
    "changes_requested": "запрошены изменения",
}
_DECISIONS = {"reviewed": "проверено", "accepted": "принято", "changes_requested": "запрошены изменения"}
_RESULT_STATUS = {"none": "нет записи результата", "stale": "устарел", "unverified": "не подтверждён",
                  "applicable": "применим по плану"}
_ISSUES = {"unknown_input": "Неизвестны входные данные",
           "dependency_unaccepted": "Ожидает принятия зависимостей по плану",
           "stale_result": "Результат устарел относительно плана",
           "review_mismatch": "Ревью не совпадает с заявленным результатом"}
_DECLARED_FIELDS = (("goal", "цель"), ("criteria", "критерии"), ("role", "роль"),
                    ("inputs", "входные данные"), ("depends_on", "зависимости"),
                    ("scope", "область"), ("constraints", "ограничения"))
_BINDINGS = (("artifact_sha256", "Артефакт SHA-256"), ("tree", "Дерево"),
             ("input_revision", "Ревизия входа записи"), ("assignment_id", "Назначение записи"),
             ("definition_revision", "Ревизия определения записи"))
_NOTICE = ("Хронология и происхождение снимков не установлены, даже если их ID проекта совпадает. "
           "Приёмка в плане заявлена, но это не независимая проверка. "
           "Свежесть подтверждений и разрешение на исполнение не оценены.")


@dataclass(frozen=True)
class PlanComparison:
    current: PlanObservation
    other: PlanObservation
    text: str
    acceptance: Literal["not_evaluated"] = "not_evaluated"
    authorization: Literal["not_evaluated"] = "not_evaluated"


@dataclass(frozen=True)
class _TaskState:
    row: PlanRow
    assignment: str | None
    result: dict[str, str] | None
    review: dict[str, str] | None
    declared: dict[str, object]


def _states(data: bytes, observation: PlanObservation) -> dict[str, _TaskState]:
    plan = decode_snapshot(data)
    report = inspect_plan(plan)
    if plan["project"] != observation.logical_project:
        raise PlanViewError("Заявленный ID плана изменился.")
    tasks = {task["id"]: task for task in plan["tasks"]}
    # Revision calculation may be unavailable even when declared fields differ.
    # Retain their structure only for local equality checks, not for rendering.
    return {row["id"]: _TaskState(row, tasks[row["id"]].get("assignment_id"),
                                  tasks[row["id"]].get("result"), tasks[row["id"]].get("review"),
                                  {field: tasks[row["id"]][field] for field, _ in _DECLARED_FIELDS})
            for row in report["tasks"]}


def _value(value: str | None) -> str:
    return value if value is not None else "не указано"


def _transition(before: str | None, after: str | None) -> str:
    return _value(before) if before == after else f"{_value(before)} → {_value(after)}"


def _claim_lines(label: str, before: dict[str, str] | None, after: dict[str, str] | None,
                 *, review: bool = False) -> list[str]:
    old, new = before or {}, after or {}
    changed = before != after
    lines = [f"{label}: " + ("запись изменена" if changed else "без изменений")]
    if review:
        lines.append("  Заявленное решение: " + _transition(_DECISIONS.get(old.get("decision", "")),
                                                              _DECISIONS.get(new.get("decision", ""))))
    if not changed:
        if before is not None:
            lines.append(f"  Артефакт SHA-256: {before['artifact_sha256']}")
        return lines
    if before is None or after is None:
        lines.append("  Запись: " + _transition("есть" if before is not None else "нет",
                                                "есть" if after is not None else "нет"))
    for field, title in _BINDINGS:
        if old.get(field) != new.get(field):
            lines.append(f"  {title}: {_transition(old.get(field), new.get(field))}")
    # Differences in author, reviewer or reference are still observed, but their values
    # are not printed or followed. Do not equate equal artifact hashes with equal records.
    if any(old.get(key) != new.get(key) for key in ("author", "reviewer", "reference")):
        lines.append("  Изменены и другие реквизиты записи (без показа имён и ссылки).")
    return lines


def _issue_text(row: PlanRow) -> str:
    labels = []
    for issue in row["issues"]:
        label = _ISSUES.get(issue["code"], "Состояние не подтверждено")
        dependency = issue.get("dependency")
        if dependency is not None:
            label += f": {dependency}"
        labels.append(label)
    return "; ".join(dict.fromkeys(labels)) or "нет замечаний по плану"


def _revision_line(label: str, before: str | None, after: str | None) -> str:
    if before is None and after is None:
        return f"{label}: не установлена в обоих снимках"
    if before is None or after is None:
        return f"{label}: не установлена в одном снимке\n  {_transition(before, after)}"
    if before == after:
        return f"{label}: без изменений"
    return f"{label}: изменена\n  {_transition(before, after)}"


def _declared_lines(before: _TaskState, after: _TaskState) -> list[str]:
    changed = [label for field, label in _DECLARED_FIELDS if before.declared[field] != after.declared[field]]
    inputs = "изменены" if before.declared["inputs"] != after.declared["inputs"] else "записи совпадают"
    return ["Заявленные входные данные: " + inputs,
            "Изменённые поля определения: " + (", ".join(changed) or "нет")]


def _shared_lines(before: _TaskState, after: _TaskState) -> list[str]:
    old, new = before.row, after.row
    lines = [*_declared_lines(before, after),
             _revision_line("Ревизия входа", old["input_revision"], new["input_revision"]),
             "Назначение: " + _transition(before.assignment, after.assignment),
             _revision_line("Ревизия определения", old["definition_revision"], new["definition_revision"])]
    lines.extend(_claim_lines("Результат", before.result, after.result))
    lines.extend(_claim_lines("Ревью", before.review, after.review, review=True))
    lines.extend((
        "Стадия по плану: " + _transition(_STAGES[old["stage"]], _STAGES[new["stage"]]),
        "Применимость результата по плану: " +
        _transition(_RESULT_STATUS[old["result_status"]], _RESULT_STATUS[new["result_status"]]),
        "Замечания плана: " + _transition(_issue_text(old), _issue_text(new)),
    ))
    return lines


def _task_lines(task_id: str, before: _TaskState | None, after: _TaskState | None) -> list[str]:
    title = f"Задача {task_id}"
    if before is None or after is None:
        side = after if after is not None else before
        # The union of validated task IDs always supplies one side.
        assert side is not None
        label = "только в текущем" if after is not None else "только в выбранном для сравнения"
        result, review = side.result or {}, side.review or {}
        return [f"{title} · {label}", f"Ревизия входа: {_value(side.row['input_revision'])}",
                f"Назначение: {_value(side.assignment)}", f"Артефакт SHA-256: {_value(result.get('artifact_sha256'))}",
                f"Заявленное решение ревью: {_value(_DECISIONS.get(review.get('decision', '')))}",
                f"Стадия по плану: {_STAGES[side.row['stage']]}",
                f"Применимость результата по плану: {_RESULT_STATUS[side.row['result_status']]}",
                f"Замечания плана: {_issue_text(side.row)}"]
    if before == after:
        if after.row["input_revision"] is None or after.row["definition_revision"] is None:
            return [f"{title} · заявленные поля совпадают", *_shared_lines(before, after)]
        return [f"{title} · указанные поля не изменились", f"Стадия по плану: {_STAGES[after.row['stage']]}",
                f"Применимость результата по плану: {_RESULT_STATUS[after.row['result_status']]}",
                f"Замечания плана: {_issue_text(after.row)}"]
    return [title, *_shared_lines(before, after)]


def compare_saved_plans(project: Project, current: PlanObservation, other_path: str) -> PlanComparison:
    """Compare declared snapshot fields, without evaluating evidence or opening references."""
    current_data = read_observed_plan(project, current)
    other = load_plan(project, other_path)
    if other.logical_project != current.logical_project:
        raise PlanViewError("Выбранные планы заявляют разные ID проекта.")
    if other.relative_path == current.relative_path or (other.stamp.device, other.stamp.inode) == (
            current.stamp.device, current.stamp.inode):
        raise PlanViewError("Выберите отдельный сохранённый план для сравнения.")
    other_data = read_observed_plan(project, other)
    before, after = _states(other_data, other), _states(current_data, current)
    header = ("Сравнение сохранённых планов\n"
              f"Текущий выбранный: {current.relative_path!r}\nSHA-256: {current.digest}\n"
              f"Выбранный для сравнения: {other.relative_path!r}\nSHA-256: {other.digest}\n"
              "Направление сравнения: выбранный для сравнения → текущий.\n"
              "Отпечатки наблюдены локально; изменения после чтения не отслеживаются.\n" + _NOTICE)
    groups = ["\n".join(_task_lines(key, before.get(key), after.get(key))) for key in sorted(before.keys() | after.keys())]
    text = header + "\n\n" + ("\n\n".join(groups) or "В обоих снимках нет задач.")
    # Both files must still match their observed bytes and physical identities
    # after the bounded comparison. This is a snapshot, not continuous monitoring.
    read_observed_plan(project, current)
    read_observed_plan(project, other)
    return PlanComparison(current, other, text)
