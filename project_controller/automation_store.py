"""Explicit private draft copies, with the existing atomic publication boundary."""

import hashlib
from concurrent.futures import CancelledError
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event
from typing import Literal

from .automation_draft import (
    MAX_DRAFT_BYTES,
    AutomationDraft,
    AutomationError,
    decode_bytes,
    decode_document,
    decode_draft,
    draft_document,
    encode_document,
)
from .lesson_git_scope import confirm_state_ancestry
from .lessons import _private_access, _read_private
from .project_plan_save import publish_plan_bytes
from .project_plan_view import (
    FileStamp,
    confirm_bound_file,
    read_bound_file,
    require_project_available,
)
from .task_plan import is_input_revision, is_task_id
from .workspace_store import DirectoryBinding, Project, bind_local_directory

_KIND = "automation_private_draft_v1"


@dataclass(frozen=True)
class DraftObservation:
    project: Project
    workspace: DirectoryBinding
    relative_name: str
    digest: str
    stamp: FileStamp
    draft: AutomationDraft
    pin_status: Literal["observed_only", "matched_expected"]


@dataclass(frozen=True)
class ImportedDraftObservation:
    project: Project
    workspace: DirectoryBinding
    path: str
    digest: str
    stamp: FileStamp
    draft: AutomationDraft
    pin_status: Literal["observed_only"] = "observed_only"


DraftSource = DraftObservation | ImportedDraftObservation


def _cancelled(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise CancelledError


def _binding(project: Project) -> dict[str, str]:
    return {"id": project.id, "path": project.path, "device": project.device, "inode": project.inode}


def _nonoverlapping(project: Project, state: DirectoryBinding) -> None:
    a, b = Path(project.path), Path(state.path)
    if a.is_relative_to(b) or b.is_relative_to(a) or (project.device, project.inode) == (state.device, state.inode):
        raise AutomationError("The private draft directory must be separate from the selected project.")


class AutomationStore:
    """Use an explicitly selected existing private directory, not the repository.

    No scan, migration or database modification. File names include the exact
    registered project ID. The physical project and workspace bindings are in
    the envelope, so a relocated file is not reopened as a current draft.
    """

    def __init__(self, project: Project, workspace: Path, allowed_paths: tuple[str, ...]):
        self.project = project
        self.workspace = bind_local_directory(str(workspace))
        self.allowed_paths = allowed_paths
        self._confirm()

    def _confirm(self) -> None:
        _nonoverlapping(self.project, self.workspace)
        require_project_available(self.project)
        with _private_access(self.workspace):
            confirm_state_ancestry(self.workspace)
        require_project_available(self.project)

    def _filename(self, name: str) -> str:
        if not is_task_id(name) or not is_task_id(self.project.id):
            raise AutomationError("Invalid draft name or selected project.")
        # ASCII identifiers with a fixed suffix; case aliases share one filename.
        return f"automation-draft-v1-{self.project.id.lower()}-{name.lower()}.json"

    def _path(self, name: str) -> str:
        return str(Path(self.workspace.path) / self._filename(name))

    def _document(self, draft: AutomationDraft) -> bytes:
        inner = draft_document(draft, selected_project=self.project.id, allowed_paths=self.allowed_paths)
        return encode_document(
            {
                "kind": _KIND,
                "schema_version": 1,
                "project": _binding(self.project),
                "workspace": asdict(self.workspace),
                "draft": inner,
            }
        )

    def _decode(self, data: bytes, name: str) -> AutomationDraft:
        document = decode_bytes(data)
        if (
            type(document) is not dict
            or set(document) != {"kind", "schema_version", "project", "workspace", "draft"}
            or document["kind"] != _KIND
            or type(document["schema_version"]) is not int
            or document["schema_version"] != 1
            or document["project"] != _binding(self.project)
            or document["workspace"] != asdict(self.workspace)
        ):
            raise AutomationError("Private draft format or physical bindings are unconfirmed.")
        draft = decode_document(document["draft"], selected_project=self.project.id, allowed_paths=self.allowed_paths)
        if draft.name != name:
            raise AutomationError("The observed draft is not the selected name.")
        return draft

    def load(self, name: str, *, expected_sha256: str | None = None) -> DraftObservation:
        """A first read without independent expected bytes is observed_only."""
        self._confirm()
        file = self._filename(name)
        if expected_sha256 is not None and not is_input_revision(expected_sha256):
            raise AutomationError("An exact independent SHA-256 pin is required.")
        observed = _read_private(self.workspace, file, MAX_DRAFT_BYTES)
        if expected_sha256 is not None and observed.digest != expected_sha256:
            raise AutomationError("The private draft no longer matches the expected bytes.")
        draft = self._decode(observed.data, name)
        confirm_bound_file(self.workspace, self._path(name), observed.stamp)
        self._confirm()
        return DraftObservation(
            self.project,
            self.workspace,
            file,
            observed.digest,
            observed.stamp,
            draft,
            "observed_only" if expected_sha256 is None else "matched_expected",
        )

    def reopen(self, source: DraftObservation) -> DraftObservation:
        """Reconfirm the exact previously observed identity and bytes, not a self-pin."""
        if (
            type(source) is not DraftObservation
            or source.project != self.project
            or source.workspace != self.workspace
            or source.relative_name != self._filename(source.draft.name)
        ):
            raise AutomationError("The preceding draft belongs to another selected project or private store.")
        observed = self.load(source.draft.name, expected_sha256=source.digest)
        if observed.stamp != source.stamp or observed.draft != source.draft:
            raise AutomationError("The preceding draft was replaced or changed.")
        return observed

    def import_file(self, path: str) -> ImportedDraftObservation:
        """Read only the explicitly selected bound project description, not its materials."""
        self._confirm()
        observed = read_bound_file(self.project, path, MAX_DRAFT_BYTES)
        draft = decode_draft(observed.data, selected_project=self.project.id, allowed_paths=self.allowed_paths)
        confirm_bound_file(self.project, path, observed.stamp)
        self._confirm()
        return ImportedDraftObservation(self.project, self.workspace, path, observed.digest, observed.stamp, draft)

    def reopen_source(self, source: DraftSource) -> DraftSource:
        if type(source) is DraftObservation:
            return self.reopen(source)
        if (type(source) is not ImportedDraftObservation or source.project != self.project
                or source.workspace != self.workspace):
            raise AutomationError("The preceding draft belongs to another selected project or private store.")
        observed = self.import_file(source.path)
        if observed != source:
            raise AutomationError("The imported draft was replaced or changed.")
        return observed

    def save(
        self, draft: AutomationDraft, *, source: DraftSource | None = None, cancel: Event | None = None
    ) -> DraftObservation:
        """Save one new, private copy; never change a plan or existing draft."""
        _cancelled(cancel)
        self._confirm()
        data = self._document(draft)
        digest = hashlib.sha256(data).hexdigest()
        path = self._path(draft.name)

        def current() -> None:
            _cancelled(cancel)
            self._confirm()
            if source is not None:
                self.reopen_source(source)

        # The existing consuming no-replace helper verifies staged bytes,
        # checks the exact new inode on reopen, and preserves uncertain output.
        # Once the atomic move is attempted, finish observation rather than
        # treating a late cancellation as if the file had not been created.
        return publish_plan_bytes(
            self.workspace,
            path,
            data,
            current=current,
            before_publish=current,
            reopen=lambda: self.load(draft.name, expected_sha256=digest),
            max_bytes=MAX_DRAFT_BYTES,
            consume=True,
        )
