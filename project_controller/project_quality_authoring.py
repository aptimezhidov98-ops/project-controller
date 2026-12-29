"""Observe an explicit policy and propose three declared task inputs, never proof."""

from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from .git_change_inventory import LocalGit, git_blob_digest
from .handoff import looks_sensitive
from .import_rule import OriginalIssue, Rule, original_applicability_issues
from .plan_authoring import TaskDefinition, validate_definition
from .project_plan_view import (
    EvidenceStamps,
    PlanViewError,
    confirm_bound_file,
    project_root_access,
    read_bound_file,
    require_project_available,
    selected_project_path,
)
from .quality import MAX_POLICY_BYTES, MAX_SOURCE_BYTES, decode_quality_rule
from .quality_manifest import CHANGE_SET_MODE, requires_quality, valid_labels
from .source_paths import permitted_manifest_path
from .task_plan import MAX_ENTRIES
from .workspace_presentation import original_applicability_lines
from .workspace_store import Project


@dataclass(frozen=True)
class QualityAuthoringPreview:
    project: Project
    task: TaskDefinition
    policy: str
    policy_sha: str
    rule: Rule
    commit: str | None
    tree: str | None
    stamps: EvidenceStamps
    original_issues: tuple[OriginalIssue, ...] | None = None


def validate_quality_authoring_target(task: TaskDefinition) -> None:
    """Reject structural conflicts before choosing or reading a policy."""
    validate_definition(task)
    if (requires_quality(task.document()) or len(task.inputs) + 3 > MAX_ENTRIES
            or looks_sensitive(task.id) or not valid_labels(list(task.scope), minimum=2)
            or len(task.depends_on) > 1 or task.id in task.depends_on):
        raise PlanViewError("Нужны 2–8 конкретных Python-файлов, не более одного предшественника "
                            "и свободные поля требований качества; прежние ключи не заменяются.")


def _head_scope(repository: LocalGit, labels: tuple[str, ...], rule: Rule
                ) -> tuple[str, str, tuple[OriginalIssue, ...]]:
    commit = repository.head_commit()
    tree = repository.tree(commit)
    oids = tuple(repository.regular_blob_at(tree, label) for label in labels)
    blobs = repository.blobs(oids, MAX_SOURCE_BYTES)
    issues: list[OriginalIssue] = []
    for label, oid in zip(labels, oids):
        data = blobs.get(oid)
        if data is None or git_blob_digest(data).hex() != oid:
            raise PlanViewError("Файл области не подтверждён в точном базовом коммите.")
        issues.extend(original_applicability_issues(rule, data, label))
    return commit, tree, tuple(sorted(issues, key=lambda item: (item["file"], item["code"])))


def preview_quality_authoring(project: Project, task: TaskDefinition, policy: str) -> QualityAuthoringPreview:
    validate_quality_authoring_target(task)
    relative = selected_project_path(project, policy)
    if relative.suffix.lower() != ".json" or not permitted_manifest_path(relative.as_posix()):
        raise PlanViewError("Выберите безопасный JSON политики внутри папки проекта.")
    root = Path(project.path)
    commit = tree = None
    original_issues: tuple[OriginalIssue, ...] | None = None
    with project_root_access(project):
        observed = read_bound_file(project, policy, MAX_POLICY_BYTES)
        rule = decode_quality_rule(observed.data)
        if looks_sensitive(rule.id) or looks_sensitive(rule.module):
            raise PlanViewError("Имя правила или модуля не поддерживается.")
        stamps = {relative: observed.stamp}
        for label in task.scope:
            path = root / label
            stamps[Path(label)] = read_bound_file(project, str(path), MAX_SOURCE_BYTES).stamp
        repository = None
        if not task.depends_on:
            repository = LocalGit(project.path, root_check=partial(require_project_available, project))
            commit, tree, original_issues = _head_scope(repository, task.scope, rule)
        for path, stamp in stamps.items():
            confirm_bound_file(project, str(root / path), stamp)
        if repository is not None and repository.head_commit() != commit:
            raise PlanViewError("Текущий точный коммит изменился во время наблюдения.")
    require_project_available(project)
    return QualityAuthoringPreview(project, task, str(root / relative), observed.digest, rule, commit, tree,
                                   tuple(sorted(stamps.items(), key=lambda item: item[0].as_posix())), original_issues)


def apply_quality_authoring(preview: QualityAuthoringPreview) -> TaskDefinition:
    """Re-observe the exact selection before returning an amended definition."""
    if preview_quality_authoring(preview.project, preview.task, preview.policy) != preview:
        raise PlanViewError("Политика, область или базовый коммит изменились. Подготовьте настройку заново.")
    amended = replace(preview.task, inputs=preview.task.inputs + (
        ("quality_mode", CHANGE_SET_MODE), ("quality_policy", preview.policy_sha), ("quality_base_commit", preview.commit),
    ))
    validate_definition(amended)
    return amended


def quality_authoring_text(preview: QualityAuthoringPreview) -> str:
    base = ("База пока неизвестна: null. После приёмки прямого предшественника закрепите её в рабочем пространстве."
            if preview.commit is None else f"Текущий точный коммит: {preview.commit}\nДерево: {preview.tree}"
            "\nНезакоммиченные изменения не входят в эту базу.")
    return "\n".join((
        "Политика: " + selected_project_path(preview.project, preview.policy).as_posix(),
        "Правило: " + preview.rule.id + " · python_forbidden_import",
        "Запрещённый модуль: " + preview.rule.module,
        "Наблюдаемый SHA-256 (не независимый пин): " + preview.policy_sha,
        base,
        *original_applicability_lines(preview.original_issues),
        "Будут добавлены только три заявленных входа. Применение не сохраняет файл, "
        "не создаёт комплект подтверждений и не подтверждает качество. При изменении полей подготовьте заново.",
    ))
