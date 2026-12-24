"""Single-invocation file stamps for explicit plan snapshot transitions."""

from dataclasses import dataclass
from pathlib import Path

from .local_file import validate_local_path
from .project_plan_view import (
    FileStamp,
    read_bound_file,
    require_project_available,
    selected_project_path,
)
from .source_paths import permitted_manifest_path
from .task_plan import is_input_revision
from .workspace_store import DirectoryBinding, Project, bind_local_directory


def absolute_local_path(path: str) -> Path:
    validate_local_path(path)
    local = Path(path)
    if ".." in local.parts or (local.drive and not local.is_absolute()):
        raise ValueError("Invalid selected local path.")
    return local.absolute()


@dataclass(frozen=True)
class PinnedFile:
    directory: DirectoryBinding
    path: str
    limit: int
    pin: str
    stamp: FileStamp


class PinnedEvidenceReader:
    """Bounded read-only observations, used only for explicitly pinned evidence."""

    def __init__(self, project: Project | None = None) -> None:
        self.project = project
        self.files: dict[str, PinnedFile] = {}

    def __call__(self, path: str, limit: int, *, expected_sha256: str | None = None) -> bytes:
        if self.project is not None:
            relative = selected_project_path(self.project, path)
            if not permitted_manifest_path(relative.as_posix()):
                raise ValueError("Unconfirmed evidence path.")
        absolute = absolute_local_path(path)
        if expected_sha256 is None or not is_input_revision(expected_sha256) or not permitted_manifest_path(absolute.name):
            raise ValueError("Unconfirmed evidence path or pin.")
        directory = bind_local_directory(str(absolute.parent))
        observed = read_bound_file(self.project or directory, str(absolute), limit)
        if self.project is not None:
            require_project_available(directory)
        pin = PinnedFile(directory, str(absolute), limit, expected_sha256, observed.stamp)
        if observed.digest != expected_sha256 or self.files.setdefault(pin.path, pin) != pin:
            raise ValueError("Pinned evidence changed.")
        return observed.data

    def snapshot(self) -> tuple[PinnedFile, ...]:
        return tuple(self.files[key] for key in sorted(self.files))

    def confirm(self) -> None:
        for record in self.snapshot():
            if self.project is not None:
                require_project_available(record.directory)
            current = read_bound_file(self.project or record.directory, record.path, record.limit)
            if self.project is not None:
                require_project_available(record.directory)
            if current.stamp != record.stamp or current.digest != record.pin:
                raise ValueError("Pinned evidence changed.")
