"""Read-only, project-scoped plan observations and one bounded static rule."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from .admission import relevant_tasks, requires_quality
from .ci_admission import requires_ci
from .handoff import looks_sensitive
from .local_file import (
    LocalFileError,
    is_windows_reserved,
    read_local_bytes,
    validate_local_path,
)
from .manual_draft import DRAFT_MAX_BYTES, ManualDraftPayload, prepare_manual_draft
from .quality import (
    MAX_POLICY_BYTES,
    MAX_SOURCE_BYTES,
    QualityError,
    QualityReport,
    evaluate_quality_file,
    is_source_label,
)
from .quality_manifest import is_change_set_mode, valid_labels
from .repair_state import repair_attempt_candidate, repair_source_candidate
from .source_paths import permitted_manifest_path
from .task_plan import (
    MAX_BYTES,
    PlanError,
    coordination_advice,
    decode_snapshot,
    inspect_plan,
    is_input_revision,
)
from .windows_probe_pin import lock_directory_path, lock_executable_path
from .workspace_store import DirectoryRef, Project, WorkspaceError, WorkspaceStore


class PlanViewError(WorkspaceError):
    """The observation was not confirmed. No authority or fallback path."""


@dataclass(frozen=True)
class FileStamp:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int


@dataclass(frozen=True)
class BoundPlanBytes:
    data: bytes
    stamp: FileStamp

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


@dataclass(frozen=True)
class TaskObservation:
    id: str
    goal: str
    dependencies: tuple[str, ...]
    criteria: tuple[str, ...]
    scope: tuple[str, ...]
    constraints: tuple[str, ...]
    action: str
    reason: str
    explanation: str
    input_revision: str | None
    policy_pin: str | None
    original_pin: str | None
    claimed_artifact: str | None
    change_set: bool = False
    receipt_assignment: str | None = None
    assignment_candidate: bool = False
    review_candidate: bool = False
    repair_candidate: bool = False
    repair_assignment: str | None = None
    base_binding_candidate: bool = False
    ci_required: bool = False

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(label for label in self.scope if is_source_label(label)))

    @property
    def unavailable(self) -> str | None:
        if not self.input_revision:
            return "RECHECK: ревизия входа задачи не установлена."
        if not self.labels:
            return "RECHECK: в области задачи нет поддерживаемого конкретного файла Python."
        if self.change_set:
            return "Многофайловое изменение проверяется в разделе «Проверка и приёмка»."
        if not self.policy_pin or not self.original_pin:
            return "RECHECK: план не закрепляет SHA-256 политики и исходного файла."
        return None


@dataclass(frozen=True)
class PlanObservation:
    project_id: str
    root: str
    device: str
    inode: str
    relative_path: str
    logical_project: str
    digest: str
    stamp: FileStamp
    observed_at: str
    tasks: tuple[TaskObservation, ...]


@dataclass(frozen=True)
class DraftObservation:
    project_id: str
    plan_digest: str
    task_id: str
    input_revision: str | None
    reason: str
    explanation: str
    text: str | None
    authorization: Literal["not_evaluated"] = "not_evaluated"


@dataclass(frozen=True)
class QualityObservation:
    project_id: str
    plan_digest: str
    task_id: str
    label: str
    policy_path: str
    original_path: str
    candidate_path: str
    report: QualityReport
    prior_result_matches: bool | None
    observed_at: str
    explanation: str


_REASONS = {
    "stale_result": "Результат устарел относительно плана.",
    "unknown_input": "Неизвестны входные данные задачи.",
    "review_mismatch": "Заявленное ревью не совпадает с результатом.",
    "dispatch_unconfirmed": "Назначение записано, отправка не подтверждена.",
    "result_unverified": "Применимость результата не подтверждена.",
    "acceptance_unconfirmed": "Приёмка результата не подтверждена.",
    "changes_requested": "В плане запрошены изменения.",
    "plan_state_unverified": "Состояние задачи не подтверждено.",
}
_PARSE_REASONS = {
    "Invalid v1 plan schema.": "Файл не соответствует схеме плана v1.",
    "Plan contains duplicate task IDs.": "В плане повторяются идентификаторы задач.",
    "Plan contains a missing dependency.": "В плане указана отсутствующая зависимость.",
    "Plan contains a dependency cycle.": "В плане есть цикл зависимостей.",
    "Plan JSON nesting exceeds the limit.": "Вложенность плана превышает допустимую.",
}
_READ_REASONS = {
    "unsafe_path": "Недопустимый путь выбранного файла.",
    "not_regular": "Выбранный файл недоступен или заменён.",
    "oversize_before_read": "Выбранный файл превышает ограничение размера.",
    "overflow": "Файл превышает ограничение размера или изменился при чтении.",
    "changed": "Выбранный файл изменился при чтении.",
    "digest_mismatch": "Выбранный файл не совпадает с ожидаемыми байтами.",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def selected_project_path(project: DirectoryRef, value: str) -> Path:
    try:
        if type(value) is not str or len(value) > 4096 or "\x00" in value or len(value.encode("utf-8")) > 4096:
            raise ValueError
        validate_local_path(value)
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError
        relative = path.relative_to(Path(project.path))
        if not relative.parts:
            raise ValueError
        for part in relative.parts:
            if "\\" in part or (os.name == "nt" and (
                    ":" in part or part.endswith((".", " ")) or is_windows_reserved(part))):
                raise ValueError
        return relative
    except (ValueError, OSError) as error:
        raise PlanViewError("Выберите отдельный локальный файл внутри зарегистрированной папки проекта.") from error


def require_project_available(project: DirectoryRef) -> None:
    if not WorkspaceStore.project_available(project):
        raise PlanViewError("Папка проекта недоступна или её идентификатор изменился.")


def _same_project(project: Project, observation: PlanObservation) -> None:
    if (project.id, project.path, project.device, project.inode) != (
            observation.project_id, observation.root, observation.device, observation.inode):
        raise PlanViewError("Снимок относится к другому проекту или папке.")


@contextmanager
def _posix_directory(project: DirectoryRef, parts: tuple[str, ...]) -> Iterator[int]:
    # Resolve components through already opened descriptors, never through an
    # untrusted intermediate symlink or a renamed textual path.
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise PlanViewError("Безопасный доступ к каталогу на этой платформе недоступен.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = Path(project.path)
    with ExitStack() as stack:
        fd = os.open(root.anchor, flags)
        stack.callback(os.close, fd)
        for part in root.parts[1:]:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        info = os.fstat(fd)
        if (str(info.st_dev), str(info.st_ino)) != (project.device, project.inode):
            raise PlanViewError("Папка проекта заменена.")
        for part in parts:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
            if str(os.fstat(fd).st_dev) != project.device:
                raise PlanViewError("Переход на другую файловую систему внутри проекта не разрешён.")
        yield fd


@contextmanager
def _posix_leaf(project: DirectoryRef, relative: Path) -> Iterator[tuple[str, int | None]]:
    with _posix_directory(project, relative.parts[:-1]) as fd:
        yield relative.name, fd


@contextmanager
def project_root_access(project: DirectoryRef) -> Iterator[int | None]:
    """Hold the registered root for an explicit new file operation only."""
    require_project_available(project)
    if os.name == "nt":
        with lock_directory_path(Path(project.path)):
            require_project_available(project)
            yield None
    else:
        with _posix_directory(project, ()) as fd:
            require_project_available(project)
            yield fd


@contextmanager
def _windows_leaf(project: DirectoryRef, relative: Path) -> Iterator[tuple[str, int | None]]:
    path = Path(project.path) / relative
    # The existing Windows path lock is a read-only handle pin, not execution.
    # It denies ordinary rename/delete of ancestors and write/delete of the leaf.
    with lock_executable_path(path):
        require_project_available(project)
        yield str(path), None


def _stamp(info: os.stat_result, project: DirectoryRef) -> FileStamp:
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or str(info.st_dev) != project.device):
        raise PlanViewError("Нужен обычный файл проекта без ссылок или перенаправлений.")
    return FileStamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _stat_leaf(name: str, parent: int | None, project: DirectoryRef) -> FileStamp:
    info = os.lstat(name) if parent is None else os.lstat(name, dir_fd=parent)
    return _stamp(info, project)


@contextmanager
def _access(project: DirectoryRef, relative: Path) -> Iterator[tuple[str, int | None, FileStamp]]:
    try:
        require_project_available(project)
        with (_windows_leaf(project, relative) if os.name == "nt" else _posix_leaf(project, relative)) as (name, fd):
            stamp = _stat_leaf(name, fd, project)
            yield name, fd, stamp
            if _stat_leaf(name, fd, project) != stamp:
                raise PlanViewError("Выбранный файл изменился при проверке.")
        require_project_available(project)
    except PlanViewError:
        raise
    except LocalFileError as error:
        raise PlanViewError(_READ_REASONS[error.reason]) from error
    except (OSError, ValueError, NotImplementedError) as error:
        raise PlanViewError("Выбранный файл недоступен или путь содержит перенаправление.") from error


def _confirm(project: DirectoryRef, relative: Path, expected: FileStamp) -> None:
    with _access(project, relative) as (_, _, observed):
        if observed != expected:
            raise PlanViewError("Выбранный файл изменился при проверке.")


def _read(project: DirectoryRef, relative: Path, limit: int) -> BoundPlanBytes:
    with _access(project, relative) as (name, parent, stamp):
        # A selected path may already have moved since its descriptor was pinned.
        _confirm(project, relative, stamp)
        data = read_local_bytes(name, limit, dir_fd=parent, expected_identity=(stamp.device, stamp.inode))
    # Reopen the current path: a POSIX directory descriptor may have been moved
    # while we read the originally authorized file.
    _confirm(project, relative, stamp)
    return BoundPlanBytes(data, stamp)


def read_bound_file(directory: DirectoryRef, path: str, limit: int) -> BoundPlanBytes:
    """Read one bounded, stamp-verified file through the observed directory."""
    return _read(directory, selected_project_path(directory, path), limit)


def confirm_bound_file(directory: DirectoryRef, path: str, stamp: FileStamp) -> None:
    """Confirm a previously observed regular project's file identity."""
    _confirm(directory, selected_project_path(directory, path), stamp)


def read_bound_plan(directory: DirectoryRef, path: str) -> BoundPlanBytes:
    return read_bound_file(directory, path, MAX_BYTES)


EvidenceStamps = tuple[tuple[Path, FileStamp], ...]


class ProjectEvidenceReader:
    """One bounded observation of pinned files inside a registered directory."""

    def __init__(self, project: Project, *, expected: EvidenceStamps | None = None):
        self.project = project
        self._expected = dict(expected) if expected is not None else None
        self._stamps: dict[Path, FileStamp] = {}

    def snapshot(self) -> EvidenceStamps:
        return tuple(sorted(self._stamps.items(), key=lambda item: item[0].as_posix()))

    def __call__(self, path: str, limit: int, *, expected_sha256: str | None = None) -> bytes:
        relative = selected_project_path(self.project, path)
        if not permitted_manifest_path(relative.as_posix()) or not is_input_revision(expected_sha256):
            raise PlanViewError("Нужен безопасный файл проекта с независимо ожидаемым SHA-256.")
        try:
            observed = _read(self.project, relative, limit)
        except PlanViewError as error:
            if isinstance(error.__cause__, LocalFileError):
                raise error.__cause__ from None
            raise
        if observed.digest != expected_sha256:
            raise LocalFileError("digest_mismatch")
        if self._expected is not None and self._expected.get(relative) != observed.stamp:
            raise PlanViewError("Файл подтверждений заменён после предварительного просмотра.")
        if self._stamps.setdefault(relative, observed.stamp) != observed.stamp:
            raise PlanViewError("Комплект изменился во время проверки.")
        return observed.data

    def confirm(self) -> None:
        """Discard the whole observation if a file read successfully has since changed."""
        if self._expected is not None and self._stamps != self._expected:
            raise PlanViewError("Набор прочитанных подтверждений изменился после предварительного просмотра.")
        for relative, stamp in self._stamps.items():
            _confirm(self.project, relative, stamp)
        require_project_available(self.project)


def _decode(data: bytes):
    try:
        plan = decode_snapshot(data)
        return plan, inspect_plan(plan)
    except PlanError as error:
        raise PlanViewError(_PARSE_REASONS.get(str(error), "План v1 не подтверждён.")) from error
    except ValueError as error:
        raise PlanViewError("JSON выбранного плана некорректен или содержит повторяющиеся поля.") from error


def _explanation(row, task, action: str, reason: str) -> str:
    if action == "prepare":
        text = "По плану можно подготовить; проверки и запуск не разрешены."
        if task["depends_on"]:
            text += " Приёмка зависимостей заявлена в плане, независимо не проверена."
        return text
    if action == "wait":
        dependencies = [issue["dependency"] for issue in row["issues"] if "dependency" in issue]
        return "Ожидает принятия: " + ", ".join(dependencies) + "."
    if action == "none":
        return "В плане указана приёмка; независимо не проверено."
    return "RECHECK: " + _REASONS.get(reason, "Состояние задачи не подтверждено.")


def _visible(value: str) -> str:
    # JSON escape sequences may encode lone surrogates which Tcl cannot render.
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise PlanViewError("План содержит недопустимый текст Unicode.") from error
    if "\x00" in value:
        raise PlanViewError("План содержит недопустимый нулевой символ.")
    return value


def base_binding_target(task_id: str, tasks: dict[str, dict], rows: dict[str, dict]) -> tuple[str, set[str]] | None:
    """Structural candidate only, from one inspected plan; acceptance still needs evidence."""
    task = tasks.get(task_id)
    if task is None or looks_sensitive(task_id):
        return None
    inputs, dependencies = task["inputs"], task["depends_on"]
    if (len(dependencies) != 1 or not is_change_set_mode(inputs.get("quality_mode"))
            or "quality_base_commit" not in inputs or inputs["quality_base_commit"] is not None
            or "quality_original" in inputs or not is_input_revision(inputs.get("quality_policy"))
            or any(value is None for key, value in inputs.items() if key != "quality_base_commit")
            or not valid_labels(task["scope"], minimum=2)):
        return None
    predecessor = dependencies[0]
    if (looks_sensitive(predecessor) or rows[predecessor]["stage"] != "accepted"
            or not is_change_set_mode(tasks[predecessor]["inputs"].get("quality_mode"))):
        return None
    affected = {key for key in tasks if task_id in relevant_tasks(key, tasks)}
    if any({"assignment_id", "result", "review"} & tasks[key].keys() for key in affected):
        return None
    return predecessor, affected


def _project_tasks(plan, report) -> tuple[TaskObservation, ...]:
    tasks = {item["id"]: item for item in plan["tasks"]}
    rows = {row["id"]: row for row in report["tasks"]}
    observations = []
    for row in report["tasks"]:
        task = tasks[row["id"]]
        advice = coordination_advice(row)
        policy = task["inputs"].get("quality_policy")
        original = task["inputs"].get("quality_original")
        observations.append(TaskObservation(
            row["id"], _visible(task["goal"]), tuple(task["depends_on"]), tuple(map(_visible, task["criteria"])),
            tuple(map(_visible, task["scope"])), tuple(map(_visible, task["constraints"])), advice["action"], advice["reason"], _explanation(row, task, advice["action"], advice["reason"]),
            row["input_revision"], policy if is_input_revision(policy) else None,
            original if is_input_revision(original) else None, task.get("result", {}).get("artifact_sha256"),
            is_change_set_mode(task["inputs"].get("quality_mode")),
            task.get("assignment_id") if row["stage"] == "assigned" and row["result_status"] == "none"
            and "result" not in task and "review" not in task
            and is_change_set_mode(task["inputs"].get("quality_mode")) else None,
            row["stage"] == "ready" and not {"assignment_id", "result", "review"} & task.keys()
            and is_change_set_mode(task["inputs"].get("quality_mode")),
            row["stage"] == "produced" and row["result_status"] == "applicable" and "review" not in task
            and is_change_set_mode(task["inputs"].get("quality_mode")),
            repair_source_candidate(task, row),
            task["assignment_id"] if repair_attempt_candidate(plan["project"], task, row) else None,
            base_binding_target(row["id"], tasks, rows) is not None,
            requires_ci(task),
        ))
    return tuple(observations)


def load_plan(project: Project, path: str) -> PlanObservation:
    relative = selected_project_path(project, path)
    observed = _read(project, relative, MAX_BYTES)
    plan, report = _decode(observed.data)
    tasks = _project_tasks(plan, report)
    _confirm(project, relative, observed.stamp)
    return PlanObservation(project.id, project.path, project.device, project.inode, relative.as_posix(),
                           plan["project"], observed.digest, observed.stamp, _now(), tasks)


def refresh_plan(project: Project, observation: PlanObservation) -> PlanObservation:
    _same_project(project, observation)
    return load_plan(project, str(Path(project.path) / observation.relative_path))


def _pinned_plan(project: Project, observation: PlanObservation) -> bytes:
    relative = selected_project_path(project, str(Path(project.path) / observation.relative_path))
    observed = _read(project, relative, MAX_BYTES)
    if observed.stamp != observation.stamp or observed.digest != observation.digest:
        raise PlanViewError("План изменился. Обновите снимок перед проверкой.")
    return observed.data


def read_observed_plan(project: Project, observation: PlanObservation) -> bytes:
    """Read the exact explicitly observed plan; do not follow its references."""
    _same_project(project, observation)
    return _pinned_plan(project, observation)


_DRAFT_NOTICE = "Только черновик для ручной проверки, разрешение на исполнение не оценено."
_DRAFT_REASONS = {
    "task_not_found": "Выбранная задача отсутствует в снимке.",
    "input_revision_mismatch": "Ревизия выбранной задачи не совпадает с наблюдаемой.",
    "unsafe_copy_content": "В тексте задачи есть непечатаемые символы или перенос внутри записи.",
    "draft_too_large": "Черновик превышает ограничение 8192 байт.",
    "accepted_in_plan": "Приёмка задачи уже заявлена в плане, независимо не проверена.",
    "dependency_unaccepted": "Ожидает принятия зависимостей.",
}


def _draft_unavailable(reason: str, row: dict | None) -> str:
    text = _DRAFT_REASONS.get(reason, _REASONS.get(reason, "Состояние задачи не подтверждено."))
    pending = [issue["dependency"] for issue in row["issues"] if issue["code"] == "dependency_unaccepted"] if row else []
    if pending:
        text += " Не приняты по плану: " + ", ".join(pending) + "."
    return text


def _declared_requirements(tasks: dict, selected: str) -> tuple[str, ...]:
    if selected not in tasks:
        return ()
    requirements = []
    for key in sorted(relevant_tasks(selected, tasks)):
        if requires_quality(tasks[key]):
            mode = "quality_policy / quality_base_commit" if is_change_set_mode(tasks[key]["inputs"].get("quality_mode")) else "quality_policy / quality_original"
            requirements.append(f"{key}: обязательная проверка качества ({mode})")
        if requires_ci(tasks[key]):
            requirements.append(f"{key}: обязательная проверка CI (ci_repository / ci_branch / ci_policy)")
    return tuple(requirements)


def _draft_text(payload: ManualDraftPayload, dependencies: list[str]) -> str:
    sections = [
        "Черновик для ручной проверки\n" + _DRAFT_NOTICE,
        f"Заявленный ID плана: {payload['project']}\nЗадача: {payload['id']}\nРоль: {payload['role']}\nЦель: {payload['goal']}",
        "Критерии:\n" + "\n".join("• " + value for value in payload["criteria"]),
        "Область задачи:\n" + ("\n".join(payload["scope"]) or "Не указана"),
        "Ограничения:\n" + ("\n".join(payload["constraints"]) or "Не указаны"),
        "Зависимости: " + (", ".join(dependencies) or "нет"),
    ]
    if dependencies:
        sections[-1] += "\nПриёмка зависимостей заявлена в плане, независимо не проверена."
    return "\n\n".join(sections)


def prepare_observed_draft(project: Project, observation: PlanObservation, task_id: str) -> DraftObservation:
    """Re-read the exact observed plan for manual review only, not strict admission."""
    document, inspected = _decode(read_observed_plan(project, observation))
    observed = next((item for item in observation.tasks if item.id == task_id), None)
    revision = observed.input_revision if observed is not None else None
    result = prepare_manual_draft(document, inspected, task_id, revision)
    tasks = {item["id"]: item for item in document["tasks"]}
    row = next((item for item in inspected["tasks"] if item["id"] == task_id), None)
    requirements = _declared_requirements(tasks, task_id)
    reason, payload = result["reason"], result["draft"]
    text = None
    if requirements:
        explanation = ("Обычная подготовка недоступна: обязательное подтверждение не оценивалось. "
                       "Результат одного локального правила его не заменяет.\n" + "\n".join(requirements))
        if payload is None:
            explanation += "\n" + _draft_unavailable(reason, row)
        reason = "declared_requirements"
    elif payload is None:
        explanation = _draft_unavailable(reason, row)
    else:
        text = _draft_text(payload, tasks[task_id]["depends_on"])
        explanation = "Черновик подготовлен по наблюдаемому плану."
        if len(text.encode("utf-8")) > DRAFT_MAX_BYTES:
            text, reason = None, "draft_too_large"
            explanation = _draft_unavailable(reason, row)
    relative = selected_project_path(project, str(Path(project.path) / observation.relative_path))
    _confirm(project, relative, observation.stamp)
    return DraftObservation(project.id, observation.digest, task_id, revision, reason,
                            explanation + "\n" + _DRAFT_NOTICE, text)


def _selected_task(observation: PlanObservation, task_id: str, label: str) -> TaskObservation:
    selected = next((task for task in observation.tasks if task.id == task_id), None)
    if selected is None or label not in selected.labels:
        raise PlanViewError("RECHECK: файл не является поддерживаемой областью выбранной задачи.")
    if selected.unavailable is not None:
        raise PlanViewError(selected.unavailable)
    return selected


def _quality_explanation(report: QualityReport, matches: bool | None) -> str:
    text = {
        "rejected": "STOP: выбранное правило нарушено на этих байтах.",
        "clear": "Выбранное правило на этих байтах нарушений не выявило.",
        "unverified": "RECHECK: статическая проверка выбранного правила неполна.",
    }[report["verdict"]]
    if matches is False:
        text += " Предыдущий результат из плана не проверяется: его SHA-256 отличается."
    elif matches is True:
        text += " SHA-256 совпадает с указанным результатом; независимое ревью не подтверждено."
    return text + " Другие файлы и задачи не проверены. Приёмка не оценивалась."


def check_task(project: Project, observation: PlanObservation, *, task_id: str, label: str,
               policy_path: str, original_path: str, candidate_path: str) -> QualityObservation:
    _same_project(project, observation)
    task = _selected_task(observation, task_id, label)
    policy_rel, original_rel, candidate_rel = (
        selected_project_path(project, path) for path in (policy_path, original_path, candidate_path)
    )
    if candidate_rel.as_posix() != label:
        raise PlanViewError("RECHECK: проверяемый файл должен точно совпадать с областью задачи.")
    plan, _ = _decode(_pinned_plan(project, observation))
    policy = _read(project, policy_rel, MAX_POLICY_BYTES)
    if policy.digest != task.policy_pin:
        raise PlanViewError("RECHECK: политика не совпадает с SHA-256 из плана.")
    original = _read(project, original_rel, MAX_SOURCE_BYTES)
    if original.digest != task.original_pin:
        raise PlanViewError("RECHECK: исходный файл не совпадает с SHA-256 из плана.")
    candidate = _read(project, candidate_rel, MAX_SOURCE_BYTES)
    if task.input_revision is None:
        raise PlanViewError("RECHECK: ревизия входа задачи не установлена.")
    try:
        report = evaluate_quality_file(plan, task_id=task_id, input_revision=task.input_revision, label=label,
                                       policy=policy.data, original=original.data, candidate=candidate.data)
    except (QualityError, ValueError) as error:
        raise PlanViewError("RECHECK: выбранное правило или закреплённые входы не подтверждены.") from error
    for relative, observed in ((policy_rel, policy), (original_rel, original), (candidate_rel, candidate)):
        _confirm(project, relative, observed.stamp)
    _pinned_plan(project, observation)
    matches = None if task.claimed_artifact is None else report["candidate_sha256"] == task.claimed_artifact
    return QualityObservation(project.id, observation.digest, task_id, label, policy_rel.as_posix(),
                              original_rel.as_posix(), candidate_rel.as_posix(), report, matches, _now(),
                              _quality_explanation(report, matches))
