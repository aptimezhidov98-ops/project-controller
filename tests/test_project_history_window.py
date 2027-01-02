"""Exercise actual history window callbacks with synthetic state and no display."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_project_history as history_fixture
import test_project_workspace as workspace_fixture
from test_automation_editor_window import DeferredWorker
from test_project_workspace import TextWidget, TreeWidget, Variable


class ProjectHistoryWindowTests(unittest.TestCase):
    def setUp(self):
        from project_controller.project_history_window import ProjectHistoryWindow

        self.fixture = history_fixture.ProjectHistoryTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.worker = DeferredWorker()
        self.current = True
        self.changed, self.closed = Mock(), Mock()
        self.tk = SimpleNamespace(
            StringVar=lambda value="", **_: Variable(value),
            Toplevel=Mock(side_effect=lambda *a, **k: Mock()),
            Text=Mock(side_effect=lambda *a, **k: TextWidget()),
            Canvas=Mock(side_effect=lambda *a, **k: Mock()),
        )
        self.ttk = SimpleNamespace(
            **{name: Mock(side_effect=lambda *a, **k: Mock()) for name in ("Frame", "Label", "Button", "Scrollbar")}
        )
        self.ttk.Treeview = Mock(side_effect=lambda *a, **k: TreeWidget())
        self.window = ProjectHistoryWindow(
            self.tk,
            self.ttk,
            Mock(),
            self.fixture.project,
            self.fixture.store,
            start=self.worker.start,
            current=lambda: self.current,
            changed=self.changed,
            closed=self.closed,
            selected_plan=lambda: self.fixture.plan,
            limit=2,
        )

    def test_paged_saved_records_and_explicit_pinned_plan_details(self):
        with patch(
            "project_controller.project_history.read_observed_plan", side_effect=AssertionError("unselected plan")
        ):
            self.worker.finish()
        self.assertEqual(self.window.saved_tree.ids, [str(self.fixture.three.seq), str(self.fixture.two.seq)])
        self.assertEqual(self.window.plan_tree.ids, [])
        self.window.saved_tree.selection_set(str(self.fixture.three.seq))
        self.window.select_saved()
        self.assertIn("third", self.window.details.content)
        self.assertIn(self.fixture.three.saved_at, self.window.details.content)
        self.window.show_older()
        self.worker.finish()
        self.assertEqual(self.window.saved_tree.ids, [str(self.fixture.one.seq)])
        self.window.show_newest()
        self.worker.finish()
        with patch("project_controller.project_history._now", return_value="2027-01-02T06:00:00+00:00"):
            self.window.include_plan()
            self.worker.finish()
            expected = self.fixture.report(plan=self.fixture.plan, limit=2)
        self.assertEqual(self.window.result, expected)
        self.assertEqual(self.window.plan_tree.ids, ["A", "B"])
        self.window.plan_tree.selection_set("A")
        self.window.select_plan()
        self.assertIn("accepted", self.window.details.content)
        self.assertIn("не наблюдал", self.window.details.content.lower())
        self.assertIn("неизвестна", self.window.details.content.lower())
        self.assertIn(expected.plan.observed_at, self.window.plan_status.get())

    def test_stale_plan_partial_keeps_saved_and_registry_failure_not_empty_success(self):
        self.worker.finish()
        self.window.include_plan()
        self.worker.finish()
        self.assertEqual(self.window.plan_tree.ids, ["A", "B"])
        self.fixture.plan_path.write_bytes(b"corrupt")
        self.window.show_newest()
        self.worker.finish()
        self.assertEqual(self.window.result.status, "partial")
        self.assertEqual(len(self.window.saved_tree.ids), 2)
        self.assertEqual(self.window.plan_tree.ids, [])
        self.fixture.store.path.write_bytes(b"corrupt")
        self.window.show_newest()
        self.worker.finish()
        self.assertIsNone(self.window.result)
        self.assertEqual(self.window.saved_tree.ids, [])
        self.assertIn("не подтвержден", self.window.status.get().lower())

    def test_late_cancel_and_project_switch_do_not_deliver_old_data(self):
        self.worker.finish()
        self.window.show_older()
        work, finish, _fail = self.worker.pending
        value = work()
        self.window.cancel()
        self.worker.pending = None
        finish(value)
        self.assertIsNone(self.window.result)
        self.assertEqual(self.window.saved_tree.ids, [])
        self.window.show_newest()
        self.worker.finish()
        self.assertEqual(len(self.window.saved_tree.ids), 2)
        self.window.show_older()
        work, finish, _fail = self.worker.pending
        late = work()
        self.current = False
        self.window.invalidate()
        prior = self.window.saved_tree.insert.call_count
        finish(late)
        self.assertEqual(self.window.saved_tree.insert.call_count, prior)
        self.closed.assert_called_once()
        self.window.window.destroy.assert_called_once()


class ProjectHistoryWorkspaceLaunchTests(unittest.TestCase):
    def test_launch_from_selected_project_even_missing_root_and_invalidate_on_switch(self):
        fixture = workspace_fixture.WorkspaceViewTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.add(fixture.first)
        view = fixture.view
        fixture.first.rename(fixture.root / "moved")
        view._load_project(view.project)
        fixture.drain()
        self.assertFalse(view.available)
        with patch("project_controller.project_workspace.ProjectHistoryWindow") as window:
            command = next(
                call.kwargs["command"]
                for call in fixture.widgets.Button.call_args_list
                if call.kwargs.get("text") == "История проекта"
            )
            command()
            self.assertEqual(window.call_args.args[3], view.project)
            self.assertIs(window.call_args.args[4], view.store)
            self.assertTrue(window.call_args.kwargs["current"]())
            fixture.add(fixture.second)
            window.return_value.invalidate.assert_called_once()
            self.assertFalse(window.call_args.kwargs["current"]())
