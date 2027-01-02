"""Exercise actual window callbacks and drawing commands without a display server."""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_project_workspace as workspace_fixture
from test_automation_draft import fixture
from test_project_workspace import TextWidget, TreeWidget, Variable

from project_controller.automation_draft import DeclaredCondition, encode_draft
from project_controller.automation_store import AutomationStore
from project_controller.workspace_store import WorkspaceError, WorkspaceStore


class DeferredWorker:
    def __init__(self):
        self.pending = None

    def start(self, work, complete, *, failure):
        assert self.pending is None
        self.pending = work, complete, failure

    def finish(self):
        work, complete, failure = self.pending
        self.pending = None
        try:
            value = work()
        except WorkspaceError as error:
            failure(str(error))
        else:
            complete(value)


class AutomationWindowTests(unittest.TestCase):
    def setUp(self):
        from project_controller.automation_editor_window import AutomationEditorWindow

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        root = self.directory / "project"
        root.mkdir()
        self.workspace = WorkspaceStore(self.directory / "data")
        self.project = self.workspace.add_project(str(root))
        self.draft = fixture(project=self.project.id)
        self.saved = AutomationStore(self.project, self.workspace.directory, self.draft.scope).save(self.draft)
        self.tk = SimpleNamespace(
            StringVar=lambda value="", **_: Variable(value),
            Toplevel=Mock(side_effect=lambda *a, **k: Mock()),
            Canvas=Mock(side_effect=lambda *a, **k: Mock()),
            Text=Mock(side_effect=lambda *a, **k: TextWidget()),
        )
        self.ttk = SimpleNamespace(
            **{
                name: Mock(side_effect=lambda *a, **k: Mock())
                for name in ("Frame", "Label", "Entry", "Button", "Scrollbar")
            }
        )
        self.ttk.Treeview = Mock(side_effect=lambda *a, **k: TreeWidget())
        self.worker = DeferredWorker()
        self.current = True
        self.closed = Mock()
        self.changed = Mock()
        self.window = AutomationEditorWindow(
            self.tk,
            self.ttk,
            Mock(),
            self.project,
            self.workspace.directory,
            start=self.worker.start,
            current=lambda: self.current,
            changed=self.changed,
            closed=self.closed,
            discard=lambda: True,
        )
        self.window.scope.content = "\n".join(self.draft.scope)
        self.window.open_name.set(self.draft.name)

    def load(self):
        self.window.open_private()
        self.worker.finish()

    def test_import_with_independent_labels_and_show_conditional_details(self):
        draft = fixture(project=self.project.id, all_code=True, name="imported")
        b = replace(draft.nodes[1], condition=DeclaredCondition("flag", False), repeats=3, interval_seconds=60)
        draft = replace(draft, nodes=(draft.nodes[0], b, *draft.nodes[2:]))
        path = Path(self.project.path) / "description.json"
        data = encode_draft(draft, selected_project=self.project.id, allowed_paths=draft.scope)
        path.write_bytes(data)
        self.window.choose_import = lambda: str(path)
        self.window.scope.content = draft.scope[0]
        self.window.import_file()
        self.worker.finish()
        self.assertIsNone(self.window.editor)
        self.window.scope.content = "\n".join(draft.scope)
        self.window.import_file()
        self.worker.finish()
        self.assertEqual(self.window.preview_result.source_kind, "imported_description")
        self.assertEqual(self.window.preview_result.report.rows[1].state, "skipped_condition")
        self.window.tree.selection_set("B")
        self.window.select_node()
        self.assertIn("flag: ложь", self.window.details.content)
        self.assertIn("Повторы: 3; интервал: 60", self.window.details.content)
        self.window.new_name.set("copy-imported")
        self.window.save_copy()
        self.worker.finish()
        self.assertEqual(self.window.editor.draft.name, "copy-imported")
        self.assertEqual(path.read_bytes(), data)

    def test_nodes_arrows_keyboard_edit_and_invalid_model_is_retained(self):
        self.load()
        self.assertEqual(self.window.tree.ids, ["A", "B", "C", "D"])
        self.assertEqual(self.window.canvas.create_line.call_count, 2)
        self.assertEqual(self.window.canvas.create_rectangle.call_count, 4)
        self.window.tree.selection_set("B")
        self.window.select_node()
        self.assertIn("рендер", self.window.details.content.lower())
        self.assertIn("неизвест", self.window.details.content.lower())
        self.assertIn("не наблюдал", self.window.details.content.lower())
        before = self.window.editor
        self.window.parents.set("missing")
        callback = next(
            call.args[1] for call in self.window.parent_entry.bind.call_args_list if call.args[0] == "<Return>"
        )
        self.assertEqual(callback(None), "break")
        self.assertIs(self.window.editor, before)
        self.assertIn("не принят", self.window.status.get().lower())
        self.window.tree.selection_set("D")
        self.window.select_node()
        self.window.parents.set("C")
        self.assertEqual(callback(None), "break")
        self.worker.finish()
        self.assertEqual(self.window.editor.draft.nodes[-1].operation.task.depends_on, ("C",))
        self.assertEqual(self.window.preview_result.report.rows[-1].state, "blocked")
        self.assertIn("C", self.window.parents.get())

    def test_stop_restart_and_late_result_on_project_switch(self):
        self.load()
        original = self.window.preview_result
        self.window.run_preview()
        self.window.cancel()
        self.worker.finish()
        self.assertIsNone(self.window.preview_result)
        self.assertEqual(self.window.tree.ids, [])
        self.window.run_preview()
        self.worker.finish()
        self.assertEqual(self.window.preview_result, original)
        self.window.run_preview()
        # A previous worker completed but the owner switched before delivery.
        work, finish, _fail = self.worker.pending
        value = work()
        self.current = False
        self.window.invalidate()
        count = self.window.canvas.create_rectangle.call_count
        finish(value)
        self.assertEqual(self.window.canvas.create_rectangle.call_count, count)
        self.closed.assert_called_once()
        self.window.window.destroy.assert_called_once()

    def test_cancel_after_preview_computed_does_not_adopt_late_report(self):
        self.load()
        self.window.run_preview()
        work, finish, _fail = self.worker.pending
        value = work()
        self.window.cancel()
        self.worker.pending = None
        finish(value)
        self.assertIsNone(self.window.preview_result)
        self.assertEqual(self.window.tree.ids, [])
        self.window.run_preview()
        self.worker.finish()
        self.assertIsNotNone(self.window.preview_result)

    def test_stale_source_preview_clears_previous_result(self):
        self.load()
        (self.workspace.directory / self.saved.relative_name).write_bytes(b"corrupt")
        self.window.run_preview()
        self.worker.finish()
        self.assertIsNone(self.window.preview_result)
        self.assertEqual(self.window.tree.ids, [])
        self.assertIn("не удалось", self.window.status.get().lower())

    def test_keyboard_can_leave_text_fields_and_focus_selected_task(self):
        widget = self.window.scope
        next_widget, previous_widget = Mock(), Mock()
        widget.tk_focusNext.return_value = next_widget
        widget.tk_focusPrev.return_value = previous_widget
        forward = next(call.args[1] for call in widget.bind.call_args_list if call.args[0] == "<Tab>")
        backward = next(call.args[1] for call in widget.bind.call_args_list if call.args[0] == "<Shift-Tab>")
        self.assertEqual(forward(SimpleNamespace(widget=widget)), "break")
        self.assertEqual(backward(SimpleNamespace(widget=widget)), "break")
        next_widget.focus_set.assert_called_once()
        previous_widget.focus_set.assert_called_once()
        self.load()
        self.window.tree.focus.assert_called_with("A")

    def test_late_cancel_after_confirmed_save_keeps_confirmed_copy(self):
        self.load()
        self.window.new_name.set("copy")
        self.window.save_copy()
        work, finish, _fail = self.worker.pending
        value = work()
        self.window.cancel()
        self.worker.pending = None
        finish(value)
        self.assertEqual(self.window.editor.draft.name, "copy")
        self.assertIn("сохранена", self.window.status.get().lower())
        self.assertEqual(
            AutomationStore(self.project, self.workspace.directory, self.draft.scope).load("copy").draft,
            self.window.editor.draft,
        )

    def test_save_uses_new_name_and_preserves_old_copy_on_conflict(self):
        self.load()
        original = (self.workspace.directory / self.saved.relative_name).read_bytes()
        self.window.new_name.set("copy")
        self.window.save_copy()
        self.worker.finish()
        self.assertEqual(self.window.editor.draft.name, "copy")
        self.assertIsNone(self.window.preview_result)
        self.window.new_name.set(self.draft.name)
        self.window.save_copy()
        self.worker.finish()
        self.assertEqual(self.window.editor.draft.name, "copy")
        self.assertEqual((self.workspace.directory / self.saved.relative_name).read_bytes(), original)
        self.assertIn("не удалось", self.window.status.get().lower())


class AutomationWorkspaceLaunchTests(unittest.TestCase):
    """Use the existing headless workspace fixture to exercise the launch callback."""

    def test_launch_reuses_selected_registered_project_and_invalidates_on_switch(self):
        fixture_view = workspace_fixture.WorkspaceViewTests()
        self.addCleanup(fixture_view.doCleanups)
        fixture_view.setUp()
        fixture_view.add(fixture_view.first)
        view = fixture_view.view
        with patch("project_controller.project_workspace.AutomationEditorWindow") as editor:
            command = next(
                call.kwargs["command"]
                for call in fixture_view.widgets.Button.call_args_list
                if call.kwargs.get("text") == "Визуальная схема (черновик)"
            )
            command()
            self.assertEqual(editor.call_args.args[3], view.project)
            self.assertEqual(editor.call_args.args[4], fixture_view.store.directory)
            self.assertTrue(editor.call_args.kwargs["current"]())
            fixture_view.add(fixture_view.second)
            editor.return_value.invalidate.assert_called_once()
            self.assertFalse(editor.call_args.kwargs["current"]())
