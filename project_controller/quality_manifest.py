"""Decode pinned legacy single-file and explicitly selected change-set manifests."""

from dataclasses import dataclass
from typing import TypedDict, TypeGuard

from .git_change_inventory import exact_oid
from .json_input import decode_local_json
from .local_file import EvidenceReader, read_local_bytes
from .quality_report import is_source_label
from .source_paths import permitted_source_path
from .task_plan import MAX_BYTES, MAX_DEPTH, MAX_TASKS, is_task_id

CHANGE_SET_MODE = "python_regular_change_set_v1"
COMPILED_CHANGE_SET_MODE = "python_regular_compiled_change_set_v1"
MAX_SET_FILES = 8


def is_change_set_mode(value: object) -> bool:
    """Recognize task profiles; both use the same regular v2 manifest transport."""
    return value in (CHANGE_SET_MODE, COMPILED_CHANGE_SET_MODE)


class CheckFiles(TypedDict):
    label: str
    policy: str
    original: str
    candidate: str


_CHECK_FIELDS = {"label", "policy", "original", "candidate"}


def read_quality_manifest(path: str, expected: str, project: str, *,
                          reader: EvidenceReader | None = None) -> dict[str, CheckFiles | None]:
    """Read the exact reviewed manifest shared by local quality checks."""
    raw = (reader or read_local_bytes)(path, MAX_BYTES, expected_sha256=expected)
    return decode_quality_manifest(raw, project)


def decode_quality_manifest(raw: bytes, project: str) -> dict[str, CheckFiles | None]:
    """Validate a previously bounded and pinned observation without re-reading it."""
    document = decode_local_json(raw, max_depth=MAX_DEPTH)
    if (not isinstance(document, dict) or set(document) != {"schema_version", "project", "tasks"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or document["project"] != project or not isinstance(document["tasks"], dict)):
        raise ValueError("Invalid quality manifest.")
    tasks = document["tasks"]
    if len(tasks) > MAX_TASKS:
        raise ValueError("Quality manifest exceeds task limit.")
    for key, check in tasks.items():
        if not is_task_id(key) or not _valid_entry(check):
            raise ValueError("Invalid quality manifest entry.")
    return tasks


def _valid_entry(value: object) -> TypeGuard[CheckFiles | None]:
    if value is None:
        return True
    return (isinstance(value, dict) and set(value) == _CHECK_FIELDS
            and all(isinstance(item, str) and 0 < len(item) <= 1024
                    and item.strip() and item.isprintable() for item in value.values()))


def requires_quality(task: dict) -> bool:
    """Even a partial declared requirement needs independent evidence."""
    return bool({"quality_policy", "quality_original", "quality_mode", "quality_base_commit"} & task["inputs"].keys())


@dataclass(frozen=True)
class ChangeSetFiles:
    policy: str
    result_commit: str | None
    selected_files: tuple[str, ...]


CheckEntry = CheckFiles | ChangeSetFiles | None


def valid_labels(value: object, *, minimum: int) -> bool:
    return (isinstance(value, list) and minimum <= len(value) <= MAX_SET_FILES
            and all(isinstance(item, str) and is_source_label(item) and permitted_source_path(item) for item in value)
            and len({item.casefold() for item in value}) == len(value))


def _change_entry(value: object) -> CheckEntry:
    if _valid_entry(value):
        return value
    if (not isinstance(value, dict) or set(value) != {"kind", "policy", "result_commit", "selected_files"}
            or value["kind"] != CHANGE_SET_MODE or not isinstance(value["policy"], str)
            or not 0 < len(value["policy"]) <= 1024 or not value["policy"].strip() or not value["policy"].isprintable()
            or (value["result_commit"] is not None and not exact_oid(value["result_commit"]))
            or not valid_labels(value["selected_files"], minimum=0)):
        raise ValueError("Invalid change-set manifest entry.")
    return ChangeSetFiles(value["policy"], value["result_commit"], tuple(sorted(value["selected_files"])))


def read_change_manifest(path: str, expected: str, project: str, *,
                         reader: EvidenceReader | None = None) -> dict[str, CheckEntry]:
    raw = (reader or read_local_bytes)(path, MAX_BYTES, expected_sha256=expected)
    return decode_change_manifest(raw, project)


def decode_change_manifest(raw: bytes, project: str) -> dict[str, CheckEntry]:
    """Validate a previously bounded v2 manifest before publication or use."""
    document = decode_local_json(raw, max_depth=MAX_DEPTH)
    if (not isinstance(document, dict) or set(document) != {"schema_version", "project", "tasks"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 2
            or document["project"] != project or not isinstance(document["tasks"], dict)
            or len(document["tasks"]) > MAX_TASKS or not all(is_task_id(key) for key in document["tasks"])):
        raise ValueError("Invalid v2 quality manifest.")
    return {key: _change_entry(value) for key, value in document["tasks"].items()}
