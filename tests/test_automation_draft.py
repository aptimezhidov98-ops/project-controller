"""Bounded visual drafts and simulation are descriptions, not execution evidence."""

import builtins
import json
import socket
import subprocess
import unittest
from dataclasses import replace
from threading import Event
from unittest.mock import patch

from examples import describe_operations as sample
from project_controller.automation_draft import (
    MAX_DRAFT_BYTES,
    MAX_NODES,
    MAX_REPEAT,
    AutomationDraft,
    AutomationError,
    AutomationNode,
    DeclaredCondition,
    decode_draft,
    encode_draft,
    validate_draft,
)
from project_controller.automation_simulation import simulate_draft


def fixture(*, all_code=False, project="synthetic-example", name="draft"):
    code, render, report = sample.examples()

    def node(operation, name, parents=()):
        task = replace(operation.task, id=name, depends_on=parents)
        output = replace(operation.output, path=f"output/{name}.json" if operation is code else f"output/{name}.result")
        return AutomationNode(replace(operation, task=task, output=output))

    a = node(code, "A")
    b = node(code if all_code else render, "B", ("A",))
    c = node(code if all_code else report, "C", ("B",))
    d = node(code, "D")
    nodes = (a, b, c, d)
    scope = tuple(dict.fromkeys(path for item in nodes for path in sample.scope_for(item.operation)))
    if project != code.project_id:
        nodes = tuple(
            replace(
                n,
                operation=replace(
                    n.operation,
                    project_id=project,
                    materials=tuple(replace(m, project_id=project) for m in n.operation.materials),
                    output=replace(n.operation.output, project_id=project),
                    git=replace(n.operation.git, project_id=project) if n.operation.git else None,
                ),
            )
            for n in nodes
        )
    return AutomationDraft(project, name, scope, nodes)


class AutomationDraftTests(unittest.TestCase):
    def simulate(self, draft, **kwargs):
        return simulate_draft(draft, selected_project=draft.project_id, allowed_paths=draft.scope, **kwargs)

    def validate(self, draft, **kwargs):
        return validate_draft(
            draft,
            selected_project=kwargs.get("project", draft.project_id),
            allowed_paths=kwargs.get("scope", draft.scope),
        )

    def replace_node(self, draft, index, **changes):
        nodes = list(draft.nodes)
        nodes[index] = replace(nodes[index], **changes)
        return replace(draft, nodes=tuple(nodes))

    def test_chain_missing_tool_and_independent_node(self):
        draft = fixture()
        with (
            patch.object(builtins, "open", side_effect=AssertionError("file")),
            patch.object(subprocess, "Popen", side_effect=AssertionError("execution")),
            patch.object(socket, "socket", side_effect=AssertionError("network")),
        ):
            report = self.simulate(draft)
        self.assertEqual([row.task_id for row in report.rows], ["A", "B", "C", "D"])
        self.assertEqual(
            [row.state for row in report.rows], ["hypothetical_only", "blocked", "blocked", "hypothetical_only"]
        )
        self.assertIn("renderer_not_connected", report.rows[1].blockers)
        self.assertEqual(report.rows[2].blocked_by, ("B",))
        self.assertEqual([(s.task_id, s.repeat) for s in report.steps], [("A", 1), ("D", 1)])
        self.assertFalse(report.execution_enabled)
        self.assertEqual(report.authorization, "not_evaluated")
        self.assertTrue(all(row.actual_inputs == "not_observed" and row.actual_output is None for row in report.rows))

    def test_hypothetical_order_and_finite_repeat_no_clock(self):
        draft = fixture(all_code=True)
        draft = self.replace_node(draft, 0, repeats=MAX_REPEAT, interval_seconds=60)
        report = self.simulate(draft)
        self.assertEqual([row.state for row in report.rows], ["hypothetical_only"] * 4)
        self.assertEqual(
            [(s.task_id, s.repeat) for s in report.steps],
            [("A", i + 1) for i in range(MAX_REPEAT)] + [("B", 1), ("C", 1), ("D", 1)],
        )
        self.assertEqual(report.rows[0].interval_seconds, 60)
        for count in (0, MAX_REPEAT + 1, True, None):
            with self.subTest(count=count), self.assertRaises(AutomationError):
                self.validate(self.replace_node(draft, 0, repeats=count))
        with self.assertRaises(AutomationError):
            self.validate(self.replace_node(draft, 0, interval_seconds=0))

    def test_condition_unknown_false_and_true_leave_independent_node(self):
        draft = fixture(all_code=True)
        for value, expected in ((None, "blocked"), (False, "skipped_condition"), (True, "hypothetical_only")):
            with self.subTest(value=value):
                altered = self.replace_node(draft, 1, condition=DeclaredCondition("flag", value))
                result = self.simulate(altered)
                self.assertEqual(result.rows[1].state, expected)
                self.assertEqual(result.rows[2].state, "hypothetical_only" if value else "blocked")
                self.assertEqual(result.rows[-1].state, "hypothetical_only")
        with self.assertRaises(AutomationError):
            self.validate(
                self.replace_node(draft, 0, condition=DeclaredCondition("evaluate arbitrary expression", True))
            )

    def test_unknown_operation_version_only_blocks_dependent_chain(self):
        draft = fixture(all_code=True)
        b = draft.nodes[1].operation
        altered = self.replace_node(draft, 1, operation=replace(b, version=2))
        result = self.simulate(altered)
        self.assertIn("unsupported_operation_version", result.rows[1].blockers)
        self.assertEqual(result.rows[2].blocked_by, ("B",))
        self.assertEqual(result.rows[3].state, "hypothetical_only")
        # Unknown operation metadata cannot weaken the generic project/scope checks.
        out = replace(b.output, path="../outside.json")
        with self.assertRaises(AutomationError):
            self.validate(self.replace_node(draft, 1, operation=replace(b, version=2, output=out)))
        with self.assertRaises(AutomationError):
            self.validate(self.replace_node(draft, 1, operation=replace(b, version=True)))

    def test_unsupported_envelope_cannot_smuggle_known_noncode_git_or_contradictory_pins(self):
        draft = fixture()
        renderer = draft.nodes[1].operation
        pair = draft.nodes[0].operation.git
        for altered in (
            replace(renderer, version=2, git=pair),
            replace(renderer, version=2, task=replace(renderer.task, inputs=(("review_base_commit", "a" * 40),))),
        ):
            with self.assertRaises(AutomationError):
                self.validate(self.replace_node(draft, 1, operation=altered))
        code = draft.nodes[0].operation
        contradictory = replace(code, version=2, task=replace(code.task, inputs=(("review_base_commit", "f" * 40),)))
        with self.assertRaises(AutomationError):
            self.validate(self.replace_node(draft, 0, operation=contradictory))
        unknown = self.replace_node(draft, 0, operation=replace(code, operation="unknown_tool"))
        self.assertIn("unsupported_operation_version", self.simulate(unknown).rows[0].blockers)
        self.assertEqual(self.simulate(unknown).rows[-1].state, "hypothetical_only")

    def test_exact_maximum_graph_repeat_and_byte_limits(self):
        draft = fixture(all_code=True)
        template = draft.nodes[0].operation
        nodes = []
        for number in range(MAX_NODES + 1):
            key = f"N{number:02d}"
            nodes.append(
                AutomationNode(
                    replace(
                        template,
                        task=replace(template.task, id=key),
                        output=replace(template.output, path=f"output/{key}.json"),
                    ),
                    repeats=MAX_REPEAT,
                )
            )
        scope = tuple(dict.fromkeys(path for node in nodes for path in sample.scope_for(node.operation)))
        exact = replace(draft, scope=scope, nodes=tuple(nodes[:MAX_NODES]))
        result = self.simulate(exact)
        self.assertEqual((len(result.rows), len(result.steps)), (MAX_NODES, MAX_NODES * MAX_REPEAT))
        with self.assertRaises(AutomationError):
            self.validate(replace(exact, nodes=tuple(nodes)))
        with self.assertRaises(AutomationError):
            decode_draft(b" " * (MAX_DRAFT_BYTES + 1), selected_project=draft.project_id, allowed_paths=draft.scope)

    def test_graph_scope_version_and_writer_conflicts(self):
        draft = fixture(all_code=True)
        a, b = draft.nodes[0].operation, draft.nodes[1].operation
        for altered in (
            self.replace_node(draft, 0, operation=replace(a, task=replace(a.task, depends_on=("C",)))),
            self.replace_node(draft, 0, operation=replace(a, task=replace(a.task, depends_on=("missing",)))),
            self.replace_node(draft, 1, operation=replace(b, task=replace(b.task, id="A"))),
            self.replace_node(draft, 1, operation=replace(b, output=replace(b.output, path=a.output.path))),
            self.replace_node(
                draft, 1, operation=replace(b, materials=(replace(b.materials[0], sha256="f" * 64), b.materials[1]))
            ),
            self.replace_node(draft, 1, operation=replace(b, project_id="different-project")),
        ):
            with self.subTest(altered=altered), self.assertRaises(AutomationError):
                self.validate(altered)
        with self.assertRaises(AutomationError):
            self.validate(draft, project="different-project")
        with self.assertRaises(AutomationError):
            self.validate(draft, scope=(draft.scope[0],))

    def test_graph_requires_one_declared_tree_per_commit_across_roles(self):
        draft = fixture(all_code=True)
        d = draft.nodes[3].operation
        # All original declarations agree. Different commits may share a tree.
        self.assertEqual(len(self.simulate(draft).steps), 4)
        shared_tree = replace(d, git=replace(d.git, result_tree=d.git.base_tree))
        both = replace(
            draft,
            nodes=tuple(replace(node, operation=replace(node.operation, git=shared_tree.git)) for node in draft.nodes),
        )
        self.assertEqual(len(self.simulate(both).steps), 4)
        # Cross-role reuse of one commit/tree also agrees.
        later = replace(
            d.git,
            base_commit=d.git.result_commit,
            base_tree=d.git.result_tree,
            result_commit="f" * 40,
            result_tree=d.git.result_tree,
        )
        task = replace(
            d.task,
            inputs=(
                ("review_base_commit", later.base_commit),
                ("review_result_commit", later.result_commit),
            ),
        )
        self.assertEqual(
            len(self.simulate(self.replace_node(draft, 3, operation=replace(d, git=later, task=task))).steps),
            4,
        )
        for conflict in (
            replace(d, git=replace(d.git, base_tree="e" * 40)),
            replace(d, git=replace(d.git, result_tree="e" * 40)),
            replace(d, git=replace(later, base_tree="e" * 40), task=task),
            replace(d, version=2, git=replace(d.git, base_tree="e" * 40)),
        ):
            with (
                self.subTest(conflict=conflict),
                self.assertRaisesRegex(AutomationError, "commit.*tree"),
            ):
                self.validate(self.replace_node(draft, 3, operation=conflict))

    def test_graph_rejects_file_prefix_conflicts_without_rejecting_shared_directories(
        self,
    ):
        draft = fixture(all_code=True)
        a, b = draft.nodes[0].operation, draft.nodes[1].operation
        # Existing outputs share their parent directory and inputs are reused.
        self.assertEqual(len(self.simulate(draft).steps), 4)

        def changed(first, second):
            nodes = (
                replace(draft.nodes[0], operation=first),
                replace(draft.nodes[1], operation=second),
                *draft.nodes[2:],
            )
            scope = tuple(dict.fromkeys(path for node in nodes for path in sample.scope_for(node.operation)))
            return replace(draft, nodes=nodes, scope=scope)

        for path, child in (
            ("output/shared", "output/shared/result.json"),
            ("Output/Shared", "output/shared/result.json"),
        ):
            first = replace(a, output=replace(a.output, path=path))
            second = replace(b, output=replace(b.output, path=child))
            for left, right in (
                (first, second),
                (
                    replace(
                        first,
                        output=a.output,
                        materials=(replace(a.materials[0], path=path), a.materials[1]),
                    ),
                    second,
                ),
                (
                    first,
                    replace(
                        second,
                        output=b.output,
                        materials=(replace(b.materials[0], path=child), b.materials[1]),
                    ),
                ),
                (
                    replace(
                        first,
                        output=a.output,
                        materials=(replace(a.materials[0], path=path), a.materials[1]),
                    ),
                    replace(
                        second,
                        output=b.output,
                        materials=(replace(b.materials[0], path=child), b.materials[1]),
                    ),
                ),
            ):
                with (
                    self.subTest(path=path, left=left, right=right),
                    self.assertRaisesRegex(AutomationError, "ancestor|prefix"),
                ):
                    self.validate(changed(left, right))
        # A partial string match is not a directory/leaf conflict.
        separate = changed(
            replace(a, output=replace(a.output, path="output/shared")),
            replace(b, output=replace(b.output, path="output/shared-else/result.json")),
        )
        self.assertEqual(len(self.simulate(separate).steps), 4)

    def test_expected_artifact_does_not_satisfy_material_input(self):
        draft = fixture(all_code=True)
        a, b = draft.nodes[0].operation, draft.nodes[1].operation
        b = replace(b, materials=(replace(b.materials[0], path=a.output.path), b.materials[1]))
        chain = self.replace_node(draft, 1, operation=b)
        self.assertIn("expected_output_not_observed", self.simulate(chain).rows[1].blockers)
        self.assertEqual(self.simulate(chain).rows[0].state, "hypothetical_only")
        unrelated = self.replace_node(draft, 1, operation=replace(b, task=replace(b.task, depends_on=())))
        with self.assertRaises(AutomationError):
            self.validate(unrelated)

    def test_expected_artifact_incompatible_format_and_size_rejected(self):
        draft = fixture(all_code=True)
        a, b = draft.nodes[0].operation, draft.nodes[1].operation
        # Both descriptors are individually valid; only their link is incompatible.
        output = replace(a.output, max_bytes=1)
        producer = self.replace_node(draft, 0, operation=replace(a, output=output))
        consumer = replace(b, materials=(replace(b.materials[0], path=output.path), b.materials[1]))
        with self.assertRaises(AutomationError):
            self.validate(self.replace_node(producer, 1, operation=consumer))
        media = fixture()
        renderer, report = media.nodes[1].operation, media.nodes[2].operation
        consumer = replace(
            report, materials=(replace(report.materials[0], path=renderer.output.path), report.materials[1])
        )
        with self.assertRaises(AutomationError):
            self.validate(self.replace_node(media, 2, operation=consumer))

    def test_input_unknown_remains_a_local_blocker_and_does_not_affect_independent_task(self):
        draft = fixture(all_code=True)
        b = draft.nodes[1].operation
        missing = replace(
            b,
            materials=(replace(b.materials[0], sha256=None), b.materials[1]),
            task=replace(b.task, inputs=b.task.inputs + (("unknown_version", None),)),
        )
        report = self.simulate(self.replace_node(draft, 1, operation=missing))
        self.assertIn("input_version_unknown", report.rows[1].blockers)
        self.assertIn("task_input_version_unknown", report.rows[1].blockers)
        self.assertEqual(report.rows[2].blocked_by, ("B",))
        self.assertEqual(report.rows[3].state, "hypothetical_only")

    def test_reopen_preserves_the_original_declared_input_order(self):
        draft = fixture(all_code=True)
        a = draft.nodes[0].operation
        altered = self.replace_node(
            draft,
            0,
            operation=replace(
                a, task=replace(a.task, inputs=(("z_version", "v1"), ("a_version", "v2"), *a.task.inputs))
            ),
        )
        self.assertEqual(
            decode_draft(
                encode_draft(altered, selected_project=altered.project_id, allowed_paths=altered.scope),
                selected_project=altered.project_id,
                allowed_paths=altered.scope,
            ),
            altered,
        )

    def test_cancellation_has_no_partial_steps_and_restarts_same_draft(self):
        draft = fixture(all_code=True)
        cancelled = Event()
        cancelled.set()
        report = self.simulate(draft, cancel=cancelled)
        self.assertEqual((report.status, report.rows, report.steps), ("cancelled", (), ()))
        self.assertEqual(self.simulate(draft), self.simulate(draft, cancel=Event()))

        class StopDuringPreview(Event):
            checks = 0

            def is_set(self):
                self.checks += 1
                return self.checks >= 5

        mid = self.simulate(draft, cancel=StopDuringPreview())
        self.assertEqual((mid.status, mid.rows, mid.steps), ("cancelled", (), ()))

    def test_versioned_roundtrip_and_strict_extra_fields_no_fake_results(self):
        draft = fixture()
        data = encode_draft(draft, selected_project=draft.project_id, allowed_paths=draft.scope)
        decoded = decode_draft(data, selected_project=draft.project_id, allowed_paths=draft.scope)
        self.assertEqual(decoded, draft)
        document = json.loads(data)
        for altered in (
            {**document, "schema_version": 2},
            {**document, "schema_version": True},
            {**document, "result": {"accepted": True}},
            {**document, "project_id": "other"},
        ):
            with self.assertRaises(AutomationError):
                decode_draft(json.dumps(altered).encode(), selected_project=draft.project_id, allowed_paths=draft.scope)
        with self.assertRaises(AutomationError):
            decode_draft(
                b'{"kind":"automation_draft_v1","kind":"automation_draft_v1"}',
                selected_project=draft.project_id,
                allowed_paths=draft.scope,
            )
        with self.assertRaises(AutomationError):
            decode_draft(data[: len(data) // 2], selected_project=draft.project_id, allowed_paths=draft.scope)
        forged = json.loads(data)
        forged["nodes"][0]["operation"]["task"]["assignment_id"] = "fake"
        with self.assertRaises(AutomationError):
            decode_draft(json.dumps(forged).encode(), selected_project=draft.project_id, allowed_paths=draft.scope)
