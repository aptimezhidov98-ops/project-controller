"""A separate, bounded definitions-only automation draft, not task_plan v1."""

import json
from dataclasses import asdict, dataclass
from typing import Any

from .json_input import decode_local_json
from .operation_description import (
    _MAX_DECLARED_SCOPE,
    Description,
    ExpectedArtifact,
    GitComparison,
    MaterialRef,
    OperationDraft,
    OperationError,
    _scope,
    describe_operation,
    operation_contract,
    validate_declarations,
)
from .plan_authoring import TaskDefinition
from .task_plan import MAX_BYTES, MAX_DEPTH, MAX_ENTRIES, dependency_order, is_task_id

KIND = "automation_draft_v1"
MAX_NODES = 32
MAX_REPEAT = 8
MAX_DRAFT_BYTES = MAX_BYTES


class AutomationError(ValueError):
    """The selected draft or dependency declaration is unconfirmed."""


@dataclass(frozen=True)
class DeclaredCondition:
    name: str
    value: bool | None  # Declared scenario value only; no expression or evaluation.


@dataclass(frozen=True)
class AutomationNode:
    operation: OperationDraft
    condition: DeclaredCondition | None = None
    repeats: int = 1
    interval_seconds: int | None = None  # A displayed declaration, never scheduled.


@dataclass(frozen=True)
class AutomationDraft:
    project_id: str
    name: str
    scope: tuple[str, ...]
    nodes: tuple[AutomationNode, ...]


@dataclass(frozen=True)
class CheckedNode:
    node: AutomationNode
    description: Description | None  # Unsupported operation version; no interpretation.
    expected_inputs: tuple[str, ...] = ()  # Expected predecessor outputs, never observed bytes.


@dataclass(frozen=True)
class CheckedDraft:
    draft: AutomationDraft
    order: tuple[CheckedNode, ...]


def _check_node(node: AutomationNode, project: str, scope: tuple[str, ...]) -> Description | None:
    if (
        type(node) is not AutomationNode
        or type(node.repeats) is not int
        or not 1 <= node.repeats <= MAX_REPEAT
        or (
            node.interval_seconds is not None
            and (type(node.interval_seconds) is not int or not 1 <= node.interval_seconds <= 2**63 - 1)
        )
    ):
        raise AutomationError("Invalid finite repeat or declared interval.")
    condition = node.condition
    if condition is not None and (
        type(condition) is not DeclaredCondition
        or not is_task_id(condition.name)
        or (condition.value is not None and type(condition.value) is not bool)
    ):
        raise AutomationError("Invalid declared condition; expressions are not supported.")
    operation = node.operation
    if type(operation) is not OperationDraft:
        raise AutomationError("A versioned operation declaration is required.")
    try:
        operation_contract(operation.operation, operation.version)
    except OperationError:
        # Retain this opaque-but-bounded envelope so only this chain is
        # blocked. Never try an older operation version or infer a handler.
        validate_declarations(operation, selected_project=project, allowed_paths=scope)
        return None
    return describe_operation(operation, selected_project=project, allowed_paths=scope)


def _check_material_version(material: MaterialRef, known: dict[str, tuple[str, str, str | None, int | None]]) -> None:
    key = material.path.casefold()
    saved = known.get(key)
    if saved is not None:
        path, kind, digest, size = saved
        if (
            path != material.path
            or kind != material.format
            or (digest is not None and material.sha256 is not None and digest != material.sha256)
            or (size is not None and material.size_bytes is not None and size != material.size_bytes)
        ):
            raise AutomationError("Conflicting declared versions or aliases for one material.")
    else:
        digest, size = None, None
    # Merge known values solely to detect contradictions; never fill an input
    # that another node declared unknown, or promote it to an observation.
    known[key] = (
        material.path,
        material.format,
        digest if digest is not None else material.sha256,
        size if size is not None else material.size_bytes,
    )


def _check_file_prefixes(labels: set[str]) -> None:
    # Labels designate files, not directories. Compare case-folded whole path
    # components, without resolving paths or prohibiting common directories.
    for label in labels:
        parts = label.split("/")
        if any("/".join(parts[:index]) in labels for index in range(1, len(parts))):
            raise AutomationError("Declared file labels cannot be ancestor and descendant of each other.")


def _check_commit_trees(git: GitComparison | None, known: dict[str, str]) -> None:
    if git is None:
        return
    for commit, tree in (
        (git.base_commit, git.base_tree),
        (git.result_commit, git.result_tree),
    ):
        if known.setdefault(commit, tree) != tree:
            raise AutomationError("A declared commit cannot have conflicting trees in the same project.")


def _outputs(
    nodes: dict[str, AutomationNode],
) -> dict[str, tuple[str, ExpectedArtifact]]:
    outputs: dict[str, tuple[str, ExpectedArtifact]] = {}
    known: dict[str, tuple[str, str, str | None, int | None]] = {}
    trees: dict[str, str] = {}
    for key, node in nodes.items():
        operation = node.operation
        path = operation.output.path
        if path.casefold() in outputs:
            raise AutomationError("Two nodes declare the same output.")
        outputs[path.casefold()] = (key, operation.output)
        _check_commit_trees(operation.git, trees)
        for material in operation.materials:
            _check_material_version(material, known)
    _check_file_prefixes(outputs.keys() | known.keys())
    return outputs


def _expected_inputs(
    node: AutomationNode, ancestors: set[str], outputs: dict[str, tuple[str, ExpectedArtifact]]
) -> tuple[str, ...]:
    expected = []
    for material in node.operation.materials:
        producer = outputs.get(material.path.casefold())
        if producer is None:
            continue
        owner, output = producer
        if owner not in ancestors or output.path != material.path:
            raise AutomationError("A material overlaps an unrelated or differently named expected output.")
        if output.format != material.format or (
            material.size_bytes is not None and material.size_bytes > output.max_bytes
        ):
            raise AutomationError("A declared material contradicts its predecessor's expected artifact limits.")
        expected.append(material.path)
    return tuple(expected)


def _checked_order(
    nodes: dict[str, AutomationNode], descriptions: dict[str, Description | None]
) -> tuple[CheckedNode, ...]:
    order = dependency_order({key: node.operation.task.document() for key, node in nodes.items()})
    outputs = _outputs(nodes)
    ancestors: dict[str, set[str]] = {}
    checked = []
    for key in order:
        node = nodes[key]
        parents = node.operation.task.depends_on
        previous = set(parents)
        for parent in parents:
            previous.update(ancestors[parent])
        ancestors[key] = previous
        checked.append(CheckedNode(node, descriptions[key], _expected_inputs(node, previous, outputs)))
    return tuple(checked)


def validate_draft(draft: AutomationDraft, *, selected_project: str, allowed_paths: tuple[str, ...]) -> CheckedDraft:
    """Check only declarations, not actual readiness or filesystem authority."""
    if (
        type(draft) is not AutomationDraft
        or not is_task_id(selected_project)
        or draft.project_id != selected_project
        or not is_task_id(draft.name)
        or type(draft.nodes) is not tuple
        or not 1 <= len(draft.nodes) <= MAX_NODES
    ):
        raise AutomationError("Invalid or foreign automation draft.")
    try:
        if not _scope(draft.scope, maximum=_MAX_DECLARED_SCOPE) <= _scope(allowed_paths, maximum=_MAX_DECLARED_SCOPE):
            raise AutomationError("Draft scope exceeds the independently selected labels.")
        nodes, descriptions = {}, {}
        for node in draft.nodes:
            description = _check_node(node, selected_project, draft.scope)
            key = node.operation.task.id
            if key in nodes:
                raise AutomationError("Duplicate task assignment in the draft.")
            nodes[key], descriptions[key] = node, description
        return CheckedDraft(draft, _checked_order(nodes, descriptions))
    except AutomationError:
        raise
    except ValueError as error:
        raise AutomationError(str(error)) from error


def _fields(value: object, keys: set[str]) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise AutomationError("Unsupported automation draft fields.")
    return value


def _items(value: object, maximum: int) -> list:
    if type(value) is not list or len(value) > maximum:
        raise AutomationError("Invalid or unbounded automation draft list.")
    return value


def _task(value: object) -> TaskDefinition:
    row = _fields(value, {"id", "goal", "role", "criteria", "scope", "constraints", "depends_on", "inputs"})
    raw_inputs = row["inputs"]
    if type(raw_inputs) is not dict or len(raw_inputs) > MAX_ENTRIES:
        raise AutomationError("Invalid task input versions.")
    return TaskDefinition(
        row["id"],
        row["goal"],
        row["role"],
        tuple(_items(row["criteria"], MAX_ENTRIES)),
        tuple(_items(row["scope"], MAX_ENTRIES)),
        tuple(_items(row["constraints"], MAX_ENTRIES)),
        tuple(_items(row["depends_on"], MAX_ENTRIES)),
        tuple(raw_inputs.items()),
    )


def _operation(value: object) -> OperationDraft:
    row = _fields(
        value,
        {
            "project_id",
            "task",
            "operation",
            "version",
            "materials",
            "output",
            "git",
            "deadline_seconds",
            "memory_limit_bytes",
        },
    )
    materials = tuple(
        MaterialRef(**_fields(item, {"project_id", "role", "path", "format", "sha256", "size_bytes", "rights"}))
        for item in _items(row["materials"], 8)
    )
    output = ExpectedArtifact(**_fields(row["output"], {"project_id", "path", "format", "max_bytes"}))
    git = (
        GitComparison(**_fields(row["git"], {"project_id", "base_commit", "base_tree", "result_commit", "result_tree"}))
        if row["git"] is not None
        else None
    )
    return OperationDraft(
        row["project_id"],
        _task(row["task"]),
        row["operation"],
        row["version"],
        materials,
        output,
        git,
        row["deadline_seconds"],
        row["memory_limit_bytes"],
    )


def _node(value: object) -> AutomationNode:
    row = _fields(value, {"operation", "condition", "repeats", "interval_seconds"})
    condition = (
        DeclaredCondition(**_fields(row["condition"], {"name", "value"})) if row["condition"] is not None else None
    )
    return AutomationNode(_operation(row["operation"]), condition, row["repeats"], row["interval_seconds"])


def decode_document(document: object, *, selected_project: str, allowed_paths: tuple[str, ...]) -> AutomationDraft:
    """Decode the known envelope after a bounded JSON read; no execution fields."""
    row = _fields(document, {"kind", "schema_version", "project_id", "name", "scope", "nodes"})
    if row["kind"] != KIND or type(row["schema_version"]) is not int or row["schema_version"] != 1:
        raise AutomationError("Unsupported automation draft format version.")
    draft = AutomationDraft(
        row["project_id"],
        row["name"],
        tuple(_items(row["scope"], _MAX_DECLARED_SCOPE)),
        tuple(_node(item) for item in _items(row["nodes"], MAX_NODES)),
    )
    validate_draft(draft, selected_project=selected_project, allowed_paths=allowed_paths)
    return draft


def draft_document(
    draft: AutomationDraft, *, selected_project: str, allowed_paths: tuple[str, ...]
) -> dict[str, object]:
    validate_draft(draft, selected_project=selected_project, allowed_paths=allowed_paths)
    nodes = []
    for node in draft.nodes:
        data = asdict(node)
        # Reuse the established definitions-only task field encoding.
        data["operation"]["task"] = node.operation.task.document()
        nodes.append(data)
    return {
        "kind": KIND,
        "schema_version": 1,
        "project_id": draft.project_id,
        "name": draft.name,
        "scope": list(draft.scope),
        "nodes": nodes,
    }


def encode_document(document: object) -> bytes:
    # Preserve the definitions' input order. Exact saved bytes are pinned;
    # reordering JSON on disk is not an implicit equivalent pinned snapshot.
    try:
        data = (json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    except (ValueError, TypeError) as error:
        raise AutomationError("Invalid automation draft encoding.") from error
    if len(data) > MAX_DRAFT_BYTES:
        raise AutomationError("Automation draft exceeds its byte limit.")
    return data


def decode_bytes(data: bytes) -> Any:
    if type(data) is not bytes or not 1 <= len(data) <= MAX_DRAFT_BYTES:
        raise AutomationError("Invalid automation draft byte size.")
    try:
        return decode_local_json(data, max_depth=MAX_DEPTH)
    except ValueError as error:
        raise AutomationError("Invalid automation draft JSON.") from error


def encode_draft(draft: AutomationDraft, *, selected_project: str, allowed_paths: tuple[str, ...]) -> bytes:
    return encode_document(draft_document(draft, selected_project=selected_project, allowed_paths=allowed_paths))


def decode_draft(data: bytes, *, selected_project: str, allowed_paths: tuple[str, ...]) -> AutomationDraft:
    return decode_document(decode_bytes(data), selected_project=selected_project, allowed_paths=allowed_paths)
