"""Versioned operation descriptions for drafts; no adapter, execution or file access.

The three concrete contracts are deliberately closed. Describing an existing
operation does not bind its current inputs, prove a filesystem scope or grant
permission. The existing plan/check readers remain the source of those facts.
"""

import hashlib
from dataclasses import dataclass, field
from typing import Literal

from .diff_coverage import _MAX_REPORT_BYTES as _CODE_REPORT_BYTES
from .git_blob_batch import exact_oid
from .json_input import decode_local_json
from .local_file import is_windows_reserved
from .plan_authoring import TaskDefinition, validate_definition
from .source_paths import permitted_manifest_path
from .task_plan import MAX_BYTES, MAX_DEPTH, MAX_ENTRIES, is_input_revision, is_task_id

Format = Literal["application/json", "text/plain", "image/png"]
Rights = Literal["not_applicable", "unknown", "declared_allowed"]
Implementation = Literal["local_implementation_present", "renderer_not_connected", "not_implemented"]
# Bounds on descriptive examples, not modifications to existing operation limits.
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_DRAFT_TEXT_INPUT_BYTES = 64 * 1024
_DRAFT_DOCUMENT_BYTES = 256 * 1024
_MAX_DECLARED_SCOPE = 2 * MAX_ENTRIES


class OperationError(ValueError):
    """The versioned description does not match the selected declared scope."""


@dataclass(frozen=True)
class InputSlot:
    role: str
    format: Format
    minimum: int
    maximum: int
    max_bytes: int
    rights_required: bool = False


@dataclass(frozen=True)
class OperationContract:
    name: str
    version: int
    inputs: tuple[InputSlot, ...]
    output_format: Format
    output_max_bytes: int
    implementation: Implementation
    requires_git: bool
    planned_effect: Literal["read_local_inputs", "write_declared_local_artifact"]
    cancellation: Literal["local_interrupt_supported", "unknown"]
    repeat_rule: Literal["recheck_exact_inputs", "reconcile_before_repeat"]
    # No automatic execution or transmission by the descriptive layer.
    automatic_retry: Literal[False] = False
    data_transfer: Literal["none"] = "none"
    platform: Literal["not_observed"] = "not_observed"


_CONTRACTS = (
    OperationContract("code_check", 1, (
        InputSlot("reviewed_plan", "application/json", 1, 1, MAX_BYTES),
        InputSlot("quality_manifest", "application/json", 1, 1, MAX_BYTES),
    ), "application/json", _CODE_REPORT_BYTES, "local_implementation_present", True,
        "read_local_inputs", "local_interrupt_supported", "recheck_exact_inputs"),
    OperationContract("render_png", 1, (
        InputSlot("scene", "application/json", 1, 1, _DRAFT_DOCUMENT_BYTES, True),
        InputSlot("asset", "image/png", 0, 4, MAX_OUTPUT_BYTES, True),
    ), "image/png", MAX_OUTPUT_BYTES, "renderer_not_connected", False,
        "write_declared_local_artifact", "unknown", "reconcile_before_repeat"),
    OperationContract("local_text_report", 1, (
        InputSlot("material", "text/plain", 2, 8, _DRAFT_TEXT_INPUT_BYTES),
    ), "text/plain", _DRAFT_DOCUMENT_BYTES, "not_implemented", False,
        "write_declared_local_artifact", "unknown", "reconcile_before_repeat"),
)


def operation_contract(name: str, version: int) -> OperationContract:
    """Resolve only the fixed descriptive contracts, not executable handlers."""
    if type(name) is str and type(version) is int:
        for contract in _CONTRACTS:
            if (name, version) == (contract.name, contract.version):
                return contract
    raise OperationError("Unsupported operation or description version.")


@dataclass(frozen=True)
class GitComparison:
    project_id: str
    base_commit: str
    base_tree: str
    result_commit: str
    result_tree: str


@dataclass(frozen=True)
class MaterialRef:
    project_id: str
    role: str
    path: str
    format: Format
    sha256: str | None
    size_bytes: int | None
    rights: Rights = "not_applicable"


@dataclass(frozen=True)
class ExpectedArtifact:
    project_id: str
    path: str
    format: Format
    max_bytes: int


@dataclass(frozen=True)
class OperationDraft:
    project_id: str
    task: TaskDefinition
    operation: str
    version: int
    materials: tuple[MaterialRef, ...]
    output: ExpectedArtifact
    git: GitComparison | None = None
    # Declared resource constraints, not measured durations or enforced runtime limits.
    deadline_seconds: int | None = None
    memory_limit_bytes: int | None = None


@dataclass(frozen=True)
class Description:
    draft: OperationDraft
    contract: OperationContract
    blockers: tuple[str, ...]
    status: Literal["description_only"] = field(default="description_only", init=False)
    actual_availability: Literal["not_observed"] = field(default="not_observed", init=False)
    authorization: Literal["not_evaluated"] = field(default="not_evaluated", init=False)
    execution_enabled: Literal[False] = field(default=False, init=False)
    allows_paid_execution: Literal[False] = field(default=False, init=False)
    price_estimate: None = field(default=None, init=False)
    actual_output: None = field(default=None, init=False)


def _portable_label(value: object) -> bool:
    # Reuse the repository's relative-label screening, keeping the draft
    # portable. This does not resolve a path or establish physical identity.
    return (isinstance(value, str) and permitted_manifest_path(value)
            and all(not is_windows_reserved(part) and not part.endswith((".", " "))
                    and not any(char in part for char in '<>"|?*') for part in value.split("/")))


def _scope(values: tuple[str, ...], *, maximum: int) -> set[str]:
    if (type(values) is not tuple or not 1 <= len(values) <= maximum
            or not all(_portable_label(value) for value in values)
            or len({value.casefold() for value in values}) != len(values)):
        raise OperationError("Invalid, duplicate or unbounded declared file labels.")
    return set(values)


def _bounded_int(value: object, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _validate_task(draft: OperationDraft, allowed: set[str]) -> None:
    if type(draft.task) is not TaskDefinition:
        raise OperationError("A supported task definition is required.")
    try:
        validate_definition(draft.task)
    except ValueError as error:
        raise OperationError("Invalid task definition.") from error
    if not _scope(draft.task.scope, maximum=MAX_ENTRIES) <= allowed or draft.task.id in draft.task.depends_on:
        raise OperationError("Task scope or dependency declaration is invalid.")
    for value in (draft.deadline_seconds, draft.memory_limit_bytes):
        if value is not None and not _bounded_int(value, 1, 2**63 - 1):
            raise OperationError("Invalid declared resource constraint.")


def _check_git_identity(git: GitComparison, project: str) -> None:
    if (type(git) is not GitComparison or git.project_id != project
            or not all(exact_oid(value) for value in (git.base_commit, git.base_tree, git.result_commit, git.result_tree))):
        raise OperationError("Code check requires exact commit and tree pins in the selected project.")
    if git.base_commit == git.result_commit and git.base_tree != git.result_tree:
        raise OperationError("One commit cannot declare two different trees.")


def _check_declared_git(draft: OperationDraft) -> None:
    git = draft.git
    inputs = dict(draft.task.inputs)
    code_pins = {"review_base_commit", "quality_base_commit", "review_result_commit"}
    # These are known non-code operation names in the current draft envelope.
    # An unrecognized version does not turn Git metadata into media evidence.
    if draft.operation in ("render_png", "local_text_report") and (git is not None or code_pins & inputs.keys()):
        raise OperationError("Non-code operation cannot use a Git comparison or code-review pins.")
    if git is None:
        return
    _check_git_identity(git, draft.project_id)
    for key, expected in (("review_base_commit", git.base_commit), ("quality_base_commit", git.base_commit),
                          ("review_result_commit", git.result_commit)):
        if inputs.get(key) is not None and inputs[key] != expected:
            raise OperationError("Declared Git comparison contradicts the task's input pins.")


_FORMATS = ("application/json", "text/plain", "image/png")


def _validate_output_selection(output: ExpectedArtifact, project: str, allowed: set[str]) -> None:
    if (type(output) is not ExpectedArtifact or output.project_id != project or not _portable_label(output.path)
            or output.path not in allowed or output.format not in _FORMATS
            or not _bounded_int(output.max_bytes, 1, MAX_OUTPUT_BYTES)):
        raise OperationError("Invalid or out-of-scope expected artifact.")


def _validate_material_selection(material: MaterialRef, project: str, allowed: set[str]) -> None:
    if (type(material) is not MaterialRef or not is_task_id(material.role)
            or material.project_id != project or not _portable_label(material.path) or material.path not in allowed
            or material.format not in _FORMATS
            or (material.sha256 is not None and not is_input_revision(material.sha256))
            or (material.size_bytes is not None and not _bounded_int(material.size_bytes, 0, MAX_OUTPUT_BYTES))
            or material.rights not in ("not_applicable", "unknown", "declared_allowed")):
        raise OperationError("Invalid, oversized or out-of-scope declared material.")


def validate_declarations(draft: OperationDraft, *, selected_project: str, allowed_paths: tuple[str, ...]) -> None:
    """Validate the common descriptive envelope, without interpreting an unknown operation.

    This is needed to retain a blocked, unsupported operation in a private
    visual draft. It is not a description of a supported implementation.
    """
    if (type(draft) is not OperationDraft or not is_task_id(selected_project)
            or not is_task_id(draft.project_id) or draft.project_id != selected_project
            or not is_task_id(draft.operation) or not _bounded_int(draft.version, 1, 2**31 - 1)):
        raise OperationError("Operation belongs to a different or unsupported project or envelope.")
    allowed = _scope(allowed_paths, maximum=_MAX_DECLARED_SCOPE)
    _validate_task(draft, allowed)
    _validate_output_selection(draft.output, draft.project_id, allowed)
    _check_declared_git(draft)
    if type(draft.materials) is not tuple or len(draft.materials) > 8:
        raise OperationError("Invalid input collection.")
    labels = {draft.output.path.casefold()}
    for material in draft.materials:
        _validate_material_selection(material, draft.project_id, allowed)
        label = material.path.casefold()
        if label in labels:
            raise OperationError("Duplicate material or output labels.")
        labels.add(label)


def _material_blockers(material: MaterialRef, slot: InputSlot) -> set[str]:
    if (material.format != slot.format
            or (material.size_bytes is not None and material.size_bytes > slot.max_bytes)):
        raise OperationError("Invalid material type or size for the fixed operation slot.")
    blockers = set()
    if material.sha256 is None or material.size_bytes is None:
        blockers.add("input_version_unknown")
    if slot.rights_required and material.rights != "declared_allowed":
        blockers.add("material_rights_unconfirmed")
    return blockers


def _materials(draft: OperationDraft, contract: OperationContract) -> set[str]:
    slots = {slot.role: slot for slot in contract.inputs}
    counts = dict.fromkeys(slots, 0)
    blockers = set()
    for material in draft.materials:
        slot = slots.get(material.role)
        if slot is None:
            raise OperationError("Unsupported material input role.")
        blockers.update(_material_blockers(material, slot))
        counts[slot.role] += 1
    if any(not slot.minimum <= counts[slot.role] <= slot.maximum for slot in contract.inputs):
        raise OperationError("Material count does not meet the versioned operation contract.")
    return blockers


def describe_operation(draft: OperationDraft, *, selected_project: str, allowed_paths: tuple[str, ...]) -> Description:
    """Validate declaration shape and compare labels with caller's selected scope.

    This is not a trusted project/path observation, readiness decision or
    authorization. No current input or provider is accessed; the graph's
    dependencies will be evaluated separately by the existing graph ordering.
    """
    validate_declarations(draft, selected_project=selected_project, allowed_paths=allowed_paths)
    contract = operation_contract(draft.operation, draft.version)
    if draft.output.format != contract.output_format or draft.output.max_bytes > contract.output_max_bytes:
        raise OperationError("Invalid artifact type or limit for the fixed operation.")
    if contract.requires_git != (draft.git is not None):
        raise OperationError("Operation requires a matching declared Git comparison mode.")
    blockers = _materials(draft, contract)
    # The existing plan inspector keeps any unknown task input unresolved,
    # not just Git-specific keys. Retain the same evidence gap in all modes.
    if any(version is None for _, version in draft.task.inputs):
        blockers.add("task_input_version_unknown")
    if contract.implementation != "local_implementation_present":
        blockers.add(contract.implementation)
    return Description(draft, contract, tuple(sorted(blockers)))


@dataclass(frozen=True)
class ByteObservation:
    project_id: str
    path: str
    expected_format: Format
    observed_format: Format | None
    size_bytes: int
    sha256: str
    pin_status: Literal["matched", "mismatch", "not_fully_pinned"]
    format_status: Literal["syntax_matches", "syntax_mismatch", "not_checked"]
    # Bytes are provided by the caller, not by a verified local-file reader.
    origin: Literal["caller_supplied_bytes"] = field(default="caller_supplied_bytes", init=False)
    acceptance: Literal["not_evaluated"] = field(default="not_evaluated", init=False)


def _format_observation(kind: Format, data: bytes) -> tuple[Format | None, Literal["syntax_matches", "syntax_mismatch", "not_checked"]]:
    if kind == "image/png":
        # A header or extension is not proof of an actual render or valid PNG.
        return None, "not_checked"
    try:
        if kind == "application/json":
            decode_local_json(data, max_depth=MAX_DEPTH)
        elif "\x00" in data.decode("utf-8"):
            return None, "syntax_mismatch"
    except (ValueError, UnicodeError):
        return None, "syntax_mismatch"
    return kind, "syntax_matches"


def _pin_status(sha256: str | None, size: int | None, actual_sha: str,
                actual_size: int) -> Literal["matched", "mismatch", "not_fully_pinned"]:
    if ((sha256 is not None and sha256 != actual_sha) or (size is not None and size != actual_size)):
        return "mismatch"
    return "matched" if sha256 is not None and size is not None else "not_fully_pinned"


def observe_supplied_bytes(draft: OperationDraft, *, selected_project: str, allowed_paths: tuple[str, ...],
                           path: str, data: bytes) -> ByteObservation:
    """Describe bounded supplied bytes; do not read a file or attest its origin."""
    description = describe_operation(draft, selected_project=selected_project, allowed_paths=allowed_paths)
    if type(path) is not str:
        raise OperationError("A declared file label is required.")
    material = next((item for item in draft.materials if item.path == path), None)
    if material is None and path != draft.output.path:
        raise OperationError("The supplied bytes do not refer to a declared label.")
    if material is None:
        expected, limit, digest, size = draft.output.format, draft.output.max_bytes, None, None
    else:
        slot = next(item for item in description.contract.inputs if item.role == material.role)
        expected, limit, digest, size = material.format, slot.max_bytes, material.sha256, material.size_bytes
    if type(data) is not bytes or len(data) > limit:
        raise OperationError("Supplied bytes exceed the declared observation limit.")
    actual = hashlib.sha256(data).hexdigest()
    kind, status = _format_observation(expected, data)
    return ByteObservation(selected_project, path, expected, kind, len(data), actual,
                           _pin_status(digest, size, actual, len(data)), status)
