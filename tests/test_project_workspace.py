"""Drive real controller callbacks with a temporary store and no graphical display."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from workspace_sqlite_fixture import fixture_connection, require_explicit_sqlite_close

from project_controller.project_workspace import ProjectWorkspace
from project_controller.workspace_store import WorkspaceError, WorkspaceStore


class Variable:
    def __init__(self, value=""):
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


class TextWidget(Mock):
    def _get_child_mock(self, **kwargs):
        return Mock(**kwargs)

    def __init__(self):
        super().__init__()
        self.content = ""
        self.get.side_effect = lambda *args: self.content
        self.delete.side_effect = self._delete
        self.insert.side_effect = self._insert

    def _delete(self, *args):
        self.content = ""

    def _insert(self, _index, value, *args):
        self.content += value


class TreeWidget(Mock):
    def _get_child_mock(self, **kwargs):
        return Mock(**kwargs)

    def __init__(self):
        super().__init__()
        self.ids = []
        self.selected = ()
        self.get_children.side_effect = lambda: tuple(self.ids)
        self.insert.side_effect = self._insert
        self.delete.side_effect = self._delete
        self.selection.side_effect = lambda: self.selected
        self.selection_set.side_effect = self._select
        self.selection_remove.side_effect = lambda *args: self._select(())

    def _insert(self, *args, iid, **kwargs):
        self.ids.append(iid)

    def _delete(self, *args):
        self.ids = [i for i in self.ids if i not in args]

    def _select(self, value):
        self.selected = (value,) if isinstance(value, str) else tuple(value)


class WorkspaceViewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        require_explicit_sqlite_close(self)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.first = self.root / "Проект A"
        self.second = self.root / "Проект B"
        self.first.mkdir()
        self.second.mkdir()
        self.store = WorkspaceStore(self.data)
        self.folder = Mock(return_value="")
        self.decide = Mock(return_value=None)
        self.callbacks = []
        self.view, self.widgets, self.window = self.build()
        self.drain()

    def build(self):
        window = Mock()
        parent = Mock()
        parent.after.side_effect = lambda _, callback: self.callbacks.append(callback)
        tk = SimpleNamespace(StringVar=Variable,
                             Text=Mock(side_effect=lambda *a, **k: TextWidget()))
        widgets = SimpleNamespace(**{name: Mock(side_effect=lambda *a, **k: Mock()) for name in
                                     ("Frame", "Label", "Button", "Scrollbar", "Style")})
        widgets.Treeview = Mock(side_effect=lambda *a, **k: TreeWidget())
        thread = patch("project_controller.project_workspace.Thread", side_effect=lambda *, target, daemon:
                       SimpleNamespace(start=target))
        thread.start()
        self.addCleanup(thread.stop)
        view = ProjectWorkspace(tk, widgets, parent, window,
                                store_factory=lambda: WorkspaceStore(self.data),
                                choose_folder=self.folder, decide=self.decide)
        return view, widgets, window

    def drain(self):
        for _ in range(50):
            if not self.callbacks:
                return
            self.callbacks.pop(0)()
        self.fail("worker did not finish")

    def add(self, path):
        self.folder.return_value = str(path)
        self.view.add_folder()
        self.drain()

    def prepare(self, text="Поручение\n' ; SELECT * FROM messages;"):
        self.add(self.first)
        self.view.new_conversation()
        self.view.composer.content = text
        return text

    def test_folder_picker_cancel_explicit_save_and_restart_history(self):
        self.view.add_folder()
        self.drain()
        self.assertIsNone(self.view.project)
        self.assertEqual(self.store.projects().items, ())
        body = self.prepare()
        project = self.view.project
        self.assertEqual(self.store.conversations(project.id).items, ())
        buttons = {call.kwargs["text"]: call.kwargs.get("command") for call in self.widgets.Button.call_args_list}
        buttons["Сохранить поручение"]()
        self.drain()
        conv = self.store.conversations(project.id).items[0]
        self.assertEqual(self.store.messages(project.id, conv.id).items[0].body, body)
        self.assertEqual(self.view.composer.content, "")
        self.assertIn(body, self.view.history.content)
        self.assertIn("Сохранено локально", self.view.status.get())
        self.assertNotIn("Учебный помощник", self.view.history.content)
        buttons["Копировать поручение"]()
        self.window.clipboard_append.assert_called_once_with(body)
        self.add(self.second)
        self.view.new_conversation()
        self.view.composer.content = "Other"
        self.view.save()
        self.drain()
        self.assertNotEqual(self.view.project.id, project.id)
        restarted, _, _ = self.build()
        self.drain()
        restarted.project_tree.selection_set(project.id)
        restarted.project_selected()
        self.drain()
        restarted.conversation_tree.selection_set(conv.id)
        restarted.conversation_selected()
        self.drain()
        self.assertIn(body, restarted.history.content)
        self.assertNotIn("Other", restarted.history.content)

    def test_switch_guard_cancel_discard_or_save(self):
        self.prepare("Текст не потерять")
        self.decide.return_value = None
        self.add(self.second)
        self.assertEqual(self.view.composer.content, "Текст не потерять")
        self.assertEqual(self.view.project.path, str(self.first))
        self.decide.return_value = True
        self.add(self.second)
        self.assertEqual(self.view.project.path, str(self.second))
        first = next(p for p in self.store.projects().items if p.path == str(self.first))
        old = self.store.conversations(first.id).items[0]
        self.assertEqual(self.store.messages(first.id, old.id).items[0].body, "Текст не потерять")
        self.view.new_conversation()
        self.view.composer.content = "discard"
        self.decide.return_value = False
        self.add(self.first)
        self.assertEqual(self.view.project.id, first.id)
        self.assertEqual(self.view.composer.content, "")

    def test_close_guard_preserves_unsaved_text_until_decision_or_confirmed_save(self):
        self.prepare("waiting")
        close = Mock()
        self.decide.return_value = None
        self.assertFalse(self.view.request_close(close))
        close.assert_not_called()
        self.assertEqual(self.view.composer.content, "waiting")
        self.decide.return_value = True
        self.assertFalse(self.view.request_close(close))
        close.assert_not_called()
        self.drain()
        close.assert_called_once()
        project = self.view.project
        convo = self.store.conversations(project.id).items[0]
        self.assertEqual(self.store.messages(project.id, convo.id).items[0].body, "waiting")

    def test_busy_or_lost_reply_keeps_exact_id_and_text_until_retry(self):
        body = self.prepare("retry exactly")
        with fixture_connection(self.store.path) as lock:
            lock.execute("BEGIN IMMEDIATE")
            self.view.save()
            self.drain()
            lock.rollback()
        self.assertEqual(self.view.composer.content, body)
        self.assertNotIn("Сохранено локально", self.view.status.get())
        intent = self.view.pending
        self.assertIsNotNone(intent)
        store = self.view.store
        original = store.save_draft

        def lost(*args, **kwargs):
            original(*args, **kwargs)
            raise WorkspaceError("Результат сохранения не подтверждён.")

        with patch.object(store, "save_draft", side_effect=lost):
            self.view.save()
            self.drain()
        self.assertEqual(self.view.pending, intent)
        self.assertEqual(self.view.composer.content, body)
        self.view.save()
        self.drain()
        self.assertIsNone(self.view.pending)
        project = self.view.project
        cid = self.store.conversations(project.id).items[0].id
        messages = self.store.messages(project.id, cid).items
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].id, intent.message_id)

    def test_existing_conversation_switch_restores_selection_on_cancel(self):
        self.prepare("one")
        self.view.save()
        self.drain()
        first = self.view.conversation_id
        self.view.new_conversation()
        self.view.composer.content = "two"
        self.view.save()
        self.drain()
        second = self.view.conversation_id
        self.assertNotEqual(first, second)
        self.view.composer.content = "unsaved"
        self.decide.return_value = None
        self.view.conversation_tree.selection_set(first)
        self.view.conversation_selected()
        self.drain()
        self.assertEqual(self.view.conversation_id, second)
        self.assertEqual(self.view.conversation_tree.selection(), (second,))
        self.assertEqual(self.view.composer.content, "unsaved")
        self.decide.return_value = False
        self.view.conversation_tree.selection_set(first)
        self.view.conversation_selected()
        self.drain()
        self.assertEqual(self.view.conversation_id, first)
        self.assertIn("one", self.view.history.content)
        self.assertNotIn("two", self.view.history.content)
        self.assertEqual(self.view.composer.content, "")

    def test_save_is_not_published_before_worker_and_close_is_blocked_while_busy(self):
        self.prepare("pending")
        self.view.save()
        close = Mock()
        self.assertFalse(self.view.request_close(close))
        close.assert_not_called()
        self.assertEqual(self.view.composer.content, "pending")
        self.assertNotIn("Сохранено локально", self.view.status.get())
        self.drain()
        self.assertEqual(self.view.composer.content, "")
        self.assertIn("Сохранено локально", self.view.status.get())

    def test_project_actions_do_not_launch_processes_or_network(self):
        with (patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
              patch("socket.create_connection", side_effect=AssertionError("unexpected network")),
              patch("pathlib.Path.iterdir", side_effect=AssertionError("unexpected source scan"))):
            self.prepare("write text only")
            self.view.save()
            self.drain()
        self.assertIn("write text only", self.view.history.content)

    def test_corrupted_saved_body_never_reaches_tk_or_drops_editor_text(self):
        self.prepare("saved history")
        self.view.save()
        self.drain()
        project = self.view.project
        cid = self.view.conversation_id
        message = self.store.messages(project.id, cid).items[0]
        with fixture_connection(self.store.path) as db:
            db.execute("UPDATE messages SET body=? WHERE id=?", (sqlite3.Binary(b"valid length blob"), message.id))
        original = self.store.path.read_bytes()
        self.view.composer.content = "keep unsaved draft"
        self.view.latest_messages()
        self.drain()
        self.assertEqual(self.view.composer.content, "keep unsaved draft")
        self.assertIn("saved history", self.view.history.content)
        self.assertNotIn("valid length blob", self.view.history.content)
        self.assertNotIn("Сохранено локально", self.view.status.get())
        self.assertEqual(self.store.path.read_bytes(), original)

    def test_blank_or_oversized_input_does_not_create_empty_conversation(self):
        self.prepare(" ")
        self.view.save()
        self.drain()
        self.assertIsNone(self.view.pending)
        self.view.composer.content = "я" * 8193
        self.view.save()
        self.drain()
        self.assertIsNone(self.view.pending)
        self.assertEqual(self.store.conversations(self.view.project.id).items, ())
