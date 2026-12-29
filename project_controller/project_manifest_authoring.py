"""Author a selected local v2 quality manifest, never independent evidence."""

import hashlib
import json
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path

from .change_set_result import ChangeSetRequest, prepare_change_set
from .git_change_inventory import LocalGit, exact_oid
from .handoff import looks_sensitive
from .import_rule import OriginalIssue
from .project_plan_save import publish_plan_bytes, require_new_plan_path
from .project_plan_view import (
    BoundPlanBytes,
    EvidenceStamps,
    PlanObservation,
    PlanViewError,
    ProjectEvidenceReader,
    project_root_access,
    read_bound_plan,
    read_observed_plan,
    require_project_available,
    selected_project_path,
)
from .python_compilation import current_compiler_target
from .quality_manifest import (
    CHANGE_SET_MODE,
    ChangeSetFiles,
    CheckEntry,
    decode_change_manifest,
    read_change_manifest,
    requires_quality,
    valid_labels,
)
from .source_paths import permitted_manifest_path
from .task_plan import MAX_BYTES, decode_snapshot, inspect_plan
from .workspace_presentation import (
    compiler_requirement_lines,
    original_applicability_lines,
)
from .workspace_store import Project


@dataclass(frozen=True)
class ManifestSource:
    path: str
    pin: str


@dataclass(frozen=True)
class ManifestSelection:
    project: Project
    plan: PlanObservation
    task_id: str
    policy: str
    result_commit: str | None
    selected_files: tuple[str, ...]
    output: str
    source: ManifestSource | None = None


@dataclass(frozen=True)
class ManifestPreview:
    selection: ManifestSelection
    data: bytes
    base_commit: str
    base_tree: str
    result_tree: str | None
    policy_pin: str
    unselected: tuple[str, ...]
    missing_tasks: tuple[str, ...]
    retained_tasks: tuple[str, ...]
    omitted_tasks: tuple[str, ...]
    replaces_task: bool
    stamps: EvidenceStamps
    original_issues: tuple[OriginalIssue, ...] = ()
    quality_python: str | None = None
    compiler_python: str | None = None

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def _source_entries(selection: ManifestSelection, output: Path, reader: ProjectEvidenceReader,
                    project_id: str) -> dict[str, CheckEntry] | None:
    source = selection.source
    if source is None:
        return None
    relative = selected_project_path(selection.project, source.path)
    if relative.as_posix().casefold() == output.as_posix().casefold():
        raise PlanViewError("Исходный комплект нельзя выбрать как новый файл.")
    return read_change_manifest(source.path, source.pin, project_id, reader=reader)


def _manifest_data(document: dict, selection: ManifestSelection, request: ChangeSetRequest,
                   previous: dict[str, CheckEntry] | None
                   ) -> tuple[bytes, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    required = {task["id"]: requires_quality(task) for task in document["tasks"]}
    tasks: dict[str, object]
    if previous is None:
        tasks = {key: None for key, needed in required.items() if not needed}
    else:
        if previous.keys() - required.keys():
            raise PlanViewError("В исходном комплекте есть неизвестные задачи.")
        tasks = {key: {"kind": CHANGE_SET_MODE, **asdict(entry)} if isinstance(entry, ChangeSetFiles) else entry
                 for key, entry in previous.items()}
    retained = tuple(sorted(previous.keys() - {request.task})) if previous is not None else ()
    tasks[request.task] = {
        "kind": CHANGE_SET_MODE, "policy": selection.policy, "result_commit": selection.result_commit,
        "selected_files": sorted(selection.selected_files),
    }
    omitted = tuple(sorted(required.keys() - tasks.keys()))
    missing = tuple(key for key in omitted if required[key])
    raw = (json.dumps({"schema_version": 2, "project": document["project"], "tasks": tasks},
                      ensure_ascii=True, indent=2, sort_keys=True) + "\n").encode("ascii")
    if len(raw) > MAX_BYTES:
        raise PlanViewError("Комплект превышает допустимый размер.")
    decode_change_manifest(raw, document["project"])
    return raw, missing, retained, omitted


def _observe(selection: ManifestSelection, *, expected: EvidenceStamps | None = None) -> ManifestPreview:
    project, plan = selection.project, selection.plan
    output = selected_project_path(project, selection.output)
    if (not permitted_manifest_path(output.as_posix()) or len(output.parts) != 1
            or output.suffix.lower() != ".json"):
        raise PlanViewError("Выберите безопасное новое имя JSON непосредственно в папке проекта.")
    if (selection.result_commit is not None and not exact_oid(selection.result_commit)
            or not valid_labels(list(selection.selected_files), minimum=0)):
        raise PlanViewError("Нужен полный идентификатор коммита и выбранные файлы задачи.")
    reader = ProjectEvidenceReader(project, expected=expected)
    with project_root_access(project):
        document = decode_snapshot(read_observed_plan(project, plan))
        report = inspect_plan(document)
        if document["project"] != plan.logical_project:
            raise PlanViewError("Заявленный ID плана изменился.")
        task = next((item for item in document["tasks"] if item["id"] == selection.task_id), None)
        row = next((item for item in report["tasks"] if item["id"] == selection.task_id), None)
        if task is None or row is None:
            raise PlanViewError("Задача отсутствует в наблюдаемом плане.")
        files = ChangeSetFiles(selection.policy, selection.result_commit, selection.selected_files)
        request = ChangeSetRequest.from_task(task, row, files)
        previous = _source_entries(selection, output, reader, document["project"])
        data, missing, retained, omitted = _manifest_data(document, selection, request, previous)
        repository = LocalGit(project.path, root_check=partial(require_project_available, project))
        # Verify the pinned base and policy using the existing pre-work contract.
        # This does not inspect a result for violations or declare a review.
        prepared = prepare_change_set(task, row, files, repository, reader=reader)
        result_tree = repository.tree(selection.result_commit) if selection.result_commit is not None else None
        reader.confirm()
        read_observed_plan(project, plan)
    require_project_available(project)
    return ManifestPreview(selection, data, request.base, prepared.rule["base_tree"], result_tree, request.policy_sha,
                           tuple(sorted(set(request.scope) - set(files.selected_files))), missing,
                           retained, omitted, previous is not None and request.task in previous, reader.snapshot(),
                           prepared.original_issues, request.quality_python,
                           current_compiler_target() if request.quality_python is not None else None)


def prepare_manifest_selection(selection: ManifestSelection) -> ManifestPreview:
    """Preview only; validate existing v2 decoder, pinned policy and local commit identity."""
    require_new_plan_path(selection.project, selection.output)
    return _observe(selection)


def save_manifest_selection(preview: ManifestPreview) -> BoundPlanBytes:
    """Re-observe before publishing a new file without clobbering an existing one."""
    selection = preview.selection

    def current() -> None:
        if _observe(selection, expected=preview.stamps) != preview:
            raise PlanViewError("Выбранные данные изменились. Подготовьте комплект заново.")

    def reopen() -> BoundPlanBytes:
        current()
        return read_bound_plan(selection.project, selection.output)

    return publish_plan_bytes(selection.project, selection.output, preview.data, current=current, reopen=reopen)


def _ids(keys: tuple[str, ...]) -> str:
    return ", ".join(key if not looks_sensitive(key) else "скрытый ID" for key in keys) or "нет"


def manifest_preview_text(preview: ManifestPreview) -> str:
    selection = preview.selection
    source = selection.source
    provenance = ("С нуля, без переноса записей." if source is None else
                  "Исходный комплект: " + selected_project_path(selection.project, source.path).as_posix()
                  + "\nОжидаемый SHA-256 исходного комплекта: " + source.pin)
    return "\n".join((
        "Предварительный комплект качества · задача " + selection.task_id,
        "Исходный коммит: " + preview.base_commit,
        "Коммит результата: " + (selection.result_commit or "не выбран"),
        "Политика SHA-256 по плану: " + preview.policy_pin,
        "Выбраны для будущей проверки: " + (", ".join(selection.selected_files) or "нет"),
        "Остаётся непроверенным (не выбран): " + (", ".join(preview.unselected) or "нет"),
        provenance,
        "Перенесены без проверки: " + _ids(preview.retained_tasks),
        ("Будет заменена запись задачи: " if preview.replaces_task else "Будет добавлена запись задачи: ") + selection.task_id,
        "Отсутствуют записи: " + _ids(preview.omitted_tasks),
        "Другие обязательные задачи без записей: " + _ids(preview.missing_tasks),
        "Новое имя: " + Path(selection.output).name,
        "Наблюдаемый SHA-256 создаваемых байтов (не независимый пин): " + preview.digest,
        *original_applicability_lines(preview.original_issues),
        *(compiler_requirement_lines(preview.quality_python, preview.compiler_python) if preview.quality_python is not None else ()),
        "Качество, ревью, CI и допуск не оценены. Комплект не подключается автоматически.",
    ))
