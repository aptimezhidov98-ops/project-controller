"""Three synthetic operation descriptions, without reading files or running tools."""

import hashlib
import json
import sys
from dataclasses import asdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from project_controller.operation_description import (  # noqa: E402
    ExpectedArtifact,
    GitComparison,
    MaterialRef,
    OperationDraft,
    describe_operation,
    operation_contract,
)
from project_controller.plan_authoring import TaskDefinition  # noqa: E402

_PROJECT = "synthetic-example"
REPORT_INPUTS = ("Период: январь\n".encode("utf-8"), b"Orders: 12\n")


def code_inputs(task: TaskDefinition) -> tuple[bytes, bytes]:
    # The existing v1 plan and manifest shapes, not a verified reviewed result.
    return (json.dumps({"schema_version": 1, "project": _PROJECT, "tasks": [task.document()]}).encode("utf-8"),
            json.dumps({"schema_version": 1, "project": _PROJECT, "tasks": {task.id: None}}).encode("utf-8"))


def examples() -> tuple[OperationDraft, OperationDraft, OperationDraft]:
    # These are explicit synthetic pins, not evidence that a repository exists.
    git = GitComparison(_PROJECT, "a" * 40, "b" * 40, "c" * 40, "d" * 40)
    task = TaskDefinition("A", "Check the pinned Git change", "reviewer",
                          ("Report the scoped findings; manual acceptance remains required",), ("pkg/core.py",),
                          inputs=(("review_base_commit", git.base_commit), ("review_result_commit", git.result_commit)))
    plan, manifest = code_inputs(task)
    code = OperationDraft(_PROJECT, task, "code_check", 1, (
        MaterialRef(_PROJECT, "reviewed_plan", "plan.json", "application/json", hashlib.sha256(plan).hexdigest(), len(plan)),
        MaterialRef(_PROJECT, "quality_manifest", "quality.json", "application/json", hashlib.sha256(manifest).hexdigest(), len(manifest)),
    ), ExpectedArtifact(_PROJECT, "observations/check.json", "application/json", operation_contract("code_check", 1).output_max_bytes),
                          git, deadline_seconds=60)
    render = OperationDraft(_PROJECT, TaskDefinition("B", "Hypothetical still image", "renderer",
                            ("PNG format and scene composition require actual inspection",), ("output/scene.png",)),
                            "render_png", 1, (
        MaterialRef(_PROJECT, "scene", "materials/scene.json", "application/json", None, None, "unknown"),
        MaterialRef(_PROJECT, "asset", "materials/texture.png", "image/png", None, None, "unknown"),
    ), ExpectedArtifact(_PROJECT, "output/scene.png", "image/png", 1 << 20), deadline_seconds=120)
    report_materials = tuple(MaterialRef(_PROJECT, "material", f"materials/notes-{i}.txt", "text/plain",
                                         hashlib.sha256(data).hexdigest(), len(data)) for i, data in enumerate(REPORT_INPUTS))
    report = OperationDraft(_PROJECT, TaskDefinition("C", "Summarize two text inputs", "analyst",
                            ("Retain the reported counts and cite the source materials",), ("output/summary.txt",),
                            depends_on=("A",)), "local_text_report", 1, report_materials,
                            ExpectedArtifact(_PROJECT, "output/summary.txt", "text/plain", 16 * 1024))
    return code, render, report


def scope_for(draft: OperationDraft) -> tuple[str, ...]:
    # The entire synthetic fixture is declared in scope for the illustration.
    # A real caller must supply its independently selected scope, not derive
    # permissions from the description itself.
    return tuple(dict.fromkeys((*draft.task.scope, *(item.path for item in draft.materials), draft.output.path)))


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit("Synthetic descriptions take no arguments.")
    print(json.dumps([asdict(describe_operation(draft, selected_project=_PROJECT, allowed_paths=scope_for(draft)))
                      for draft in examples()], ensure_ascii=False, indent=2))
