"""Explicitly fill one unknown base from a freshly verified accepted predecessor."""

import hashlib
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from .admission import read_reviewed_checks
from .manual_draft import compact_json
from .project_plan_save import (
    PlanCopyPaths,
    PublicationUnconfirmed,
    bind_plan_copy,
    publish_plan_bytes,
)
from .project_plan_view import (
    EvidenceStamps,
    PlanObservation,
    PlanViewError,
    ProjectEvidenceReader,
    base_binding_target,
    load_plan,
    project_root_access,
    read_observed_plan,
    require_project_available,
    selected_project_path,
)
from .project_review_view import ReviewBundle
from .task_plan import MAX_BYTES, decode_snapshot, inspect_plan, is_input_revision


@dataclass(frozen=True)
class BaseBindingPreview:
    bundle: ReviewBundle
    task_id: str
    predecessor: str
    paths: PlanCopyPaths
    commit: str
    tree: str
    artifact: str
    revision: str
    data: bytes
    stamps: EvidenceStamps
    confirmation: str


def _prospective(document: dict, rows: dict[str, dict], task_id: str, affected: set[str],
                 commit: str) -> tuple[bytes, str]:
    updated = deepcopy(document)
    selected = next(task for task in updated["tasks"] if task["id"] == task_id)
    selected["inputs"]["quality_base_commit"] = commit
    fresh = {row["id"]: row for row in inspect_plan(updated)["tasks"]}
    revision = fresh[task_id]["input_revision"]
    if (fresh[task_id]["stage"] != "ready" or not is_input_revision(revision)
            or any(fresh[key] != rows[key] for key in rows.keys() - affected)
            or any(fresh[key]["stage"] != "blocked" for key in affected - {task_id})):
        raise PlanViewError("Новая входная ревизия плана не подтверждена.")
    data = (compact_json(updated) + "\n").encode("ascii")
    if len(data) > MAX_BYTES:
        raise PlanViewError("Новая копия превышает допустимый размер.")
    assert isinstance(revision, str)
    return data, revision


def _observe(bundle: ReviewBundle, task_id: str, output: str, reader: ProjectEvidenceReader, *,
             absent: bool) -> BaseBindingPreview:
    project = bundle.project
    relative = selected_project_path(project, output)
    with project_root_access(project):
        document = decode_snapshot(read_observed_plan(project, bundle.plan))
        plan = inspect_plan(document)
        tasks = {task["id"]: task for task in document["tasks"]}
        rows = {row["id"]: row for row in plan["tasks"]}
        target = base_binding_target(task_id, tasks, rows)
        if target is None:
            raise PlanViewError("Нужна неназначенная задача с неизвестной базой и одним принятым предшественником.")
        predecessor, affected = target
        paths = bind_plan_copy(str(Path(project.path) / bundle.plan.relative_path),
                               str(Path(project.path) / relative), absent=absent)
        checks = read_reviewed_checks(document, plan, bundle.manifest, bundle.manifest_pin, bundle.ci,
                                      change_repository=project.path, reader=reader,
                                      root_check=partial(require_project_available, project))
        if checks.acceptance_candidate(predecessor).status != "already_accepted":
            raise PlanViewError("Приёмка предшественника не подтверждена текущими доказательствами.")
        observed = checks.member(predecessor, prework=False).observation
        if observed is None or observed.identity is None:
            raise PlanViewError("Точный коммит принятого результата не подтверждён.")
        identity = observed.identity
        data, revision = _prospective(document, rows, task_id, affected, identity.result)
        reader.confirm()
        read_observed_plan(project, bundle.plan)
        require_project_available(paths.directory)
    require_project_available(project)
    # Match the explicitly selected destination and prospective bytes, not
    # an independent pin or an authorization to run the task.
    confirmation = hashlib.sha256(compact_json([project.id, bundle.plan_pin, task_id, paths.source, paths.output,
                                                hashlib.sha256(data).hexdigest()]).encode("ascii")).hexdigest()
    return BaseBindingPreview(bundle, task_id, predecessor, paths, identity.result, identity.tree,
                              identity.digest, revision, data, reader.snapshot(), confirmation)


def preview_selected_base_binding(bundle: ReviewBundle, task_id: str, output: str) -> BaseBindingPreview:
    """Observe the accepted result, never use HEAD or test the future task's policy."""
    return _observe(bundle, task_id, output, ProjectEvidenceReader(bundle.project), absent=True)


def confirm_selected_base_binding(preview: BaseBindingPreview) -> ReviewBundle:
    """Re-observe and publish exactly one new sibling, then reopen its physical snapshot."""
    bundle, task_id, output = preview.bundle, preview.task_id, preview.paths.output
    def reader() -> ProjectEvidenceReader:
        return ProjectEvidenceReader(bundle.project, expected=preview.stamps)

    pending = _observe(bundle, task_id, output, reader(), absent=True)
    if pending != preview:
        raise PlanViewError("Предпросмотр базы изменился. Подготовьте его заново.")

    def current(observed: ProjectEvidenceReader | None = None) -> None:
        if _observe(bundle, task_id, output, observed or reader(), absent=False) != preview:
            raise PlanViewError("Доказательства базы изменились.")

    def reopen() -> PlanObservation:
        evidence = reader()
        current(evidence)
        opened = load_plan(bundle.project, output)
        evidence.confirm()
        read_observed_plan(bundle.project, bundle.plan)
        require_project_available(pending.paths.directory)
        return opened

    with project_root_access(bundle.project):
        opened = publish_plan_bytes(pending.paths.directory, output, pending.data, current=current, reopen=reopen)
        try:
            read_observed_plan(bundle.project, opened)
            return ReviewBundle(bundle.project, opened, opened.digest, bundle.manifest, bundle.manifest_pin,
                                bundle.ci, plan_pin_origin="locally_generated")
        except (OSError, ValueError) as error:
            raise PublicationUnconfirmed("Новая копия могла быть создана, но не подтверждена.") from error


def base_binding_preview_text(preview: BaseBindingPreview) -> str:
    return "\n".join((
        "Предпросмотр закрепления базы · задача " + preview.task_id,
        "Принятый предшественник: " + preview.predecessor,
        "Коммит принятого результата: " + preview.commit,
        "Дерево результата: " + preview.tree,
        "SHA-256 агрегата: " + preview.artifact,
        "Новая ревизия входа по плану: " + preview.revision,
        "Новое имя: " + Path(preview.paths.output).name,
        "Будет заполнено только поле quality_base_commit. Приёмка, назначения и прочие записи сохраняются.",
        "Готовность новой задачи не подтверждалась; проверьте наличие её записи в комплекте качества. "
        "Закрепление базы не разрешает исполнение. Файл ещё не записан.",
    ))
