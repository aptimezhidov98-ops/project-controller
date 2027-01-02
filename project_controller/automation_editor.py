"""One fixed preview handler for a private visual draft editor and the local CLI."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import Event
from typing import Literal

from .automation_draft import AutomationDraft, AutomationError, validate_draft
from .automation_simulation import SimulationReport, simulate_draft
from .automation_store import AutomationStore, DraftSource, ImportedDraftObservation
from .workspace_store import Project, WorkspaceStore


@dataclass(frozen=True)
class VisualNode:
    task_id: str
    level: int
    slot: int
    depends_on: tuple[str, ...]


@dataclass(frozen=True)
class EditorPreview:
    project_id: str
    name: str
    source_kind: Literal["private_draft", "imported_description"]
    source_pin_status: Literal["observed_only", "matched_expected"]
    source_sha256: str
    report: SimulationReport
    nodes: tuple[VisualNode, ...]


def _visual_nodes(draft: AutomationDraft, report: SimulationReport) -> tuple[VisualNode, ...]:
    # The simulation's already validated order is authoritative for layout.
    by_id = {node.operation.task.id: node.operation.task for node in draft.nodes}
    levels: dict[str, int] = {}
    slots: dict[int, int] = {}
    nodes: list[VisualNode] = []
    for row in report.rows:
        parents = by_id[row.task_id].depends_on
        level = max((levels[parent] + 1 for parent in parents), default=0)
        slot = slots.get(level, 0)
        nodes.append(VisualNode(row.task_id, level, slot, parents))
        levels[row.task_id] = level
        slots[level] = slot + 1
    return tuple(nodes)


@dataclass(frozen=True)
class EditorDraft:
    """Immutable adopted definition; scope and source do not follow later edits."""

    store: AutomationStore
    source: DraftSource
    draft: AutomationDraft

    @classmethod
    def open(
        cls,
        project: Project,
        workspace: Path,
        allowed_paths: tuple[str, ...],
        name: str,
        *,
        expected_sha256: str | None = None,
    ) -> EditorDraft:
        store = AutomationStore(project, workspace, allowed_paths)
        source = store.load(name, expected_sha256=expected_sha256)
        return cls(store, source, source.draft)

    @classmethod
    def import_file(cls, project: Project, workspace: Path, allowed_paths: tuple[str, ...], path: str) -> EditorDraft:
        store = AutomationStore(project, workspace, allowed_paths)
        source = store.import_file(path)
        return cls(store, source, source.draft)

    def edit_dependencies(self, task_id: str, parents: tuple[str, ...]) -> EditorDraft:
        if not any(node.operation.task.id == task_id for node in self.draft.nodes):
            raise AutomationError("Selected task is not in this draft.")
        nodes = tuple(
            replace(node, operation=replace(node.operation, task=replace(node.operation.task, depends_on=parents)))
            if node.operation.task.id == task_id
            else node
            for node in self.draft.nodes
        )
        amended = replace(self.draft, nodes=nodes)
        validate_draft(amended, selected_project=self.store.project.id, allowed_paths=self.store.allowed_paths)
        return replace(self, draft=amended)

    def preview(self, cancel: Event | None = None) -> EditorPreview:
        if cancel is not None and cancel.is_set():
            report = SimulationReport("cancelled")
        else:
            self.store.reopen_source(self.source)
            report = simulate_draft(
                self.draft,
                selected_project=self.store.project.id,
                allowed_paths=self.store.allowed_paths,
                cancel=cancel,
            )
            if report.status != "cancelled":
                self.store.reopen_source(self.source)
            if cancel is not None and cancel.is_set():
                report = SimulationReport("cancelled")
        return EditorPreview(
            self.store.project.id,
            self.draft.name,
            "imported_description" if isinstance(self.source, ImportedDraftObservation) else "private_draft",
            self.source.pin_status,
            self.source.digest,
            report,
            _visual_nodes(self.draft, report),
        )

    def save_as(self, name: str, *, cancel: Event | None = None) -> EditorDraft:
        if type(name) is not str or name.casefold() == self.source.draft.name.casefold():
            raise AutomationError("Choose a new draft name; the source is preserved.")
        amended = replace(self.draft, name=name)
        saved = self.store.save(amended, source=self.source, cancel=cancel)
        return replace(self, source=saved, draft=saved.draft)


def automation_preview_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="project-controller automation-preview",
        allow_abbrev=False,
        description="Local draft declaration preview only; no actions or admission.",
    )
    parser.add_argument("--workspace", required=True, help="Existing private workspace directory")
    parser.add_argument("--project-id", required=True, help="Exact registered project ID")
    parser.add_argument("--draft", required=True, help="Existing private draft name")
    parser.add_argument("--allow-path", action="append", required=True, help="Independently selected allowed label")
    parser.add_argument("--sha256", help="Optional independently known private draft digest")
    args = parser.parse_args(argv)
    try:
        workspace = WorkspaceStore(Path(args.workspace), create=False)
        project = workspace.get_project(args.project_id)
        draft = EditorDraft.open(
            project, workspace.directory, tuple(args.allow_path), args.draft, expected_sha256=args.sha256
        )
        preview = draft.preview()
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError):
        print(
            "project-controller: Draft preview not confirmed; check project, scope, source or local workspace.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(asdict(preview), ensure_ascii=True))
    return 0
