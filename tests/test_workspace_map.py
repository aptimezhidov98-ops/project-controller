"""Exercise the existing chat widget callbacks and real local map workers."""

import shutil
import subprocess
import time
import unittest
from concurrent.futures import CancelledError
from dataclasses import replace
from threading import Event
from unittest.mock import Mock, patch

import test_project_workspace as workspace

from project_controller import dependency_map, dependency_snapshot, workspace_map
from project_controller.dependency_metadata import PROFILES
from project_controller.dependency_run import AnalysisPolicy

_GIT = shutil.which("git")


@unittest.skipUnless(_GIT, "Git is required for the local map UI")
class WorkspaceMapTests(unittest.TestCase):
    def setUp(self):
        self.ui = workspace.WorkspaceViewTests()
        self.ui.setUp()
        self.addCleanup(self.ui.doCleanups)
        self.view = self.ui.view
        self.addCleanup(self.stop_worker)
        self.root = self.ui.first
        self.repo(self.root)
        self.ui.add(self.root)
        self.view.open_section("chat")
        self.view.new_conversation()
        self.ui.drain()

    def git(self, root, *args):
        return subprocess.check_output((_GIT, "-C", str(root), *args), timeout=15).decode().strip()

    def repo(self, root):
        self.git(root, "init", "-q")
        self.git(root, "config", "user.name", "Map fixture")
        self.git(root, "config", "user.email", "fixture@example.test")
        self.git(root, "config", "core.autocrlf", "false")
        self.put(root, "pkg/core.py", "def calculate():\n    return 1\n")
        self.put(root, "pkg/use.py", "from pkg.core import calculate\ndef wrapper():\n    return calculate()\n")
        self.put(root, "tests/test_use.py", "from pkg.use import wrapper\ndef test_wrapper():\n    assert wrapper() == 1\n")
        return self.commit(root)

    def put(self, root, path, text):
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def commit(self, root):
        self.git(root, "add", "-A")
        self.git(root, "commit", "--no-gpg-sign", "-qm", "fixture")
        return self.git(root, "rev-parse", "HEAD")

    def button(self, text):
        calls = [call for call in self.ui.widgets.Button.call_args_list if call.kwargs.get("text") == text]
        self.assertEqual(len(calls), 1, f"Missing or duplicate chat map control: {text}")
        return calls[0].kwargs["command"]

    def drain_worker(self):
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if self.ui.callbacks:
                self.ui.callbacks.pop(0)()
            if not self.view.map_panel.active and not self.ui.callbacks:
                return
            time.sleep(.005)
        self.fail("map worker did not terminate")

    def stop_worker(self):
        panel = getattr(self.view, "map_panel", None)
        if panel is not None and panel.job is not None:
            panel.job.cancel.set()
            panel.job.thread.join(timeout=40)
            if panel.job.thread.is_alive():
                self.fail("map worker remained alive after cancellation")

    def gated_scan(self, release=None):
        """Use actual persisted first checkpoint, then hold until the UI sends Event."""
        original = workspace_map.managed_map
        reached = Event()
        def gate(*args, **kwargs):
            for update in original(*args, **kwargs):
                yield update
                if (update.stage == "analysis" and update.checkpoint is not None
                        and not update.checkpoint.complete and not reached.is_set()):
                    reached.set()
                    if not kwargs["cancel"].wait(timeout=30):
                        raise AssertionError("UI never sent cooperative cancellation")
                    if release is not None and not release.wait(timeout=30):
                        raise AssertionError("test never released the stopped worker")
        return reached, patch.object(workspace_map, "managed_map", gate)

    def test_chat_builds_real_map_and_automatic_links_without_history_or_manual_pins(self):
        # The existing buttons must be actual UI controls, not a CLI-only API.
        start = self.button("Построить карту")
        self.view.composer.content = "Обычная несохранённая заметка"
        with patch.object(self.view.store, "save_draft", side_effect=AssertionError("implicit save")):
            start()
            self.drain_worker()
            panel = self.view.map_panel
            self.assertIn("Завершено", panel.status.get())
            self.assertIn("Разобрано", panel.status.get())
            self.assertIn("3", panel.status.get())
            panel.choose_links = Mock(return_value=("pkg/use.py", "wrapper"))
            self.button("Связи из карты…")()
            self.drain_worker()
        self.assertIn("pkg/core.py", panel.link_status.get())
        self.assertIn("tests/test_use.py", panel.link_status.get())
        self.assertIn("текущая", panel.link_status.get().lower())
        self.assertIn("не доказывает", panel.link_status.get().lower())
        self.button("Подробнее о связях")()
        self.assertIn("pkg/use.py", panel.detail_status.get())
        self.assertEqual(self.view.composer.content, "Обычная несохранённая заметка")
        self.assertEqual(self.ui.store.conversations(self.view.project.id).items, ())
        self.put(self.root, "pkg/core.py", "def calculate():\n    return 2\n")
        self.commit(self.root)
        self.button("Связи из карты…")()
        self.drain_worker()
        self.assertIn("историческая", panel.link_status.get().lower())
        self.assertNotIn("Обычная несохранённая заметка", panel.link_status.get())

    def test_actual_pause_continue_and_cancel_keep_verified_checkpoint(self):
        panel = self.view.map_panel
        panel.policy = AnalysisPolicy(1, 25, ())
        release = Event()
        reached, gated = self.gated_scan(release)
        with gated:
            self.button("Построить карту")()
            self.assertTrue(reached.wait(30))
            self.assertTrue(self.view._busy)
            self.assertFalse(panel.job.thread.daemon)
            old = panel.job.thread
            try:
                self.button("Пауза")()
                self.ui.callbacks.pop(0)()
                self.assertIn("Запрошена остановка", panel.status.get())
                self.assertIn("Просмотрено: 1", panel.status.get())
                self.assertTrue(old.is_alive())
            finally:
                release.set()
            self.drain_worker()
        self.assertFalse(old.is_alive())
        self.assertIn("Пауза", panel.status.get())
        self.assertIn("Просмотрено: 1", panel.status.get())
        with patch.object(dependency_map, "parse_file", wraps=dependency_map.parse_file) as parse:
            self.button("Продолжить")()
            self.drain_worker()
        self.assertIn("Завершено", panel.status.get())
        self.assertCountEqual([c.args[0] for c in parse.call_args_list], ["pkg/use.py", "tests/test_use.py"])
        self.put(self.root, "pkg/core.py", "def calculate():\n    return 3\n")
        self.commit(self.root)
        reached, gated = self.gated_scan()
        with gated:
            self.button("Построить карту")()
            self.assertTrue(reached.wait(30))
            self.button("Отменить")()
            self.drain_worker()
        self.assertIn("Отменено", panel.status.get())
        self.assertIn("последняя", panel.status.get().lower())
        self.button("Продолжить")()
        self.drain_worker()
        self.assertIn("Завершено", panel.status.get())

    def test_project_switch_and_close_wait_for_actual_worker_before_navigation(self):
        a = self.view.project
        self.repo(self.ui.second)
        self.ui.add(self.ui.second)
        b = self.view.project
        self.view.project_tree.selection_set(a.id)
        self.view.project_selected()
        self.ui.drain()
        self.view.open_section("chat")
        self.view.map_panel.policy = AnalysisPolicy(1, 25, ())
        reached, gated = self.gated_scan()
        with gated:
            self.button("Построить карту")()
            self.assertTrue(reached.wait(30))
            thread = self.view.map_panel.job.thread
            self.view.project_tree.selection_set(b.id)
            self.view.project_selected()
            self.assertEqual(self.view.project, a)
            self.assertTrue(self.view._busy)
            self.drain_worker()
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.view.project, b)
        self.assertNotIn("Просмотрено: 1", self.view.map_panel.status.get())
        self.view.open_section("chat")
        reached, gated = self.gated_scan()
        with gated:
            self.button("Построить карту")()
            self.assertTrue(reached.wait(30))
            thread = self.view.map_panel.job.thread
            closed = Mock(side_effect=lambda: self.assertFalse(thread.is_alive()))
            self.assertFalse(self.view.request_close(closed))
            closed.assert_not_called()
            self.drain_worker()
        closed.assert_called_once()
        self.assertFalse(self.view._busy)

    def test_graph_budget_failure_retains_prior_and_mode_or_version_cannot_adopt_it(self):
        panel = self.view.map_panel
        self.button("Построить карту")()
        self.drain_worker()
        self.assertIn("Завершено", panel.status.get())
        old_scope = panel.scope
        old_state = workspace_map.state_directory(old_scope, create=False)
        old = workspace_map.inspect_map(old_scope, Event()).graph
        self.assertTrue(old.current)
        self.put(self.root, "pkg/core.py", "def calculate():\n    return 99\n")
        self.commit(self.root)
        panel.byte_budget = 1
        self.button("Построить карту")()
        self.drain_worker()
        self.assertIn("Остановлено", panel.status.get())
        self.assertNotIn("Завершено", panel.status.get())
        self.button("Состояние карты")()
        self.drain_worker()
        self.assertIn("Историческая", panel.status.get())
        self.assertIn(old.pin.inventory.commit, panel.status.get())
        panel.choose_links = Mock(return_value=("pkg/use.py", "wrapper"))
        self.button("Связи из карты…")()
        self.drain_worker()
        self.assertEqual(panel.last_result.graph.pin, old.pin)
        self.assertFalse(panel.last_result.graph.current)
        panel.profile.set("broad")
        broad = panel.scope
        self.assertIsNone(panel.last_result)
        self.assertIsNone(workspace_map.state_directory(broad, create=False))
        self.assertNotEqual(workspace_map.state_directory(broad, create=True), old_state)
        panel.profile.set("compact")
        self.assertEqual(panel.scope, old_scope)
        # Simulate the next analyzer release without modifying or migrating the
        # exact former state. The new destination must not adopt a receipt.
        changed = replace(PROFILES["compact"], analyzer=PROFILES["compact"].analyzer + "-next")
        with patch.dict(PROFILES, {"compact": changed}):
            self.assertIsNone(workspace_map.state_directory(old_scope, create=False))
            self.assertNotEqual(workspace_map.state_directory(old_scope, create=True), old_state)
            self.assertIsNone(workspace_map.inspect_map(old_scope, Event()).graph)
        self.assertEqual(workspace_map.inspect_map(old_scope, Event()).graph.pin, old.pin)

    def test_reads_all_graph_pages_but_displays_bounded_links_and_separate_test_examples(self):
        # Many callers plus an outgoing edge; late pages must contribute to counts
        # and the independent test sample without collecting every row.
        self.put(self.root, "tests/test_use.py", "from pkg.use import wrapper\n" +
                 "".join(f"def test_wrapper_{i}():\n    assert wrapper() == 1\n" for i in range(32)))
        self.commit(self.root)
        panel = self.view.map_panel
        with patch.object(dependency_snapshot, "_MAX_EDGES", 8):
            self.button("Построить карту")()
            self.drain_worker()
            self.assertIn("Завершено", panel.status.get())
            panel.choose_links = Mock(return_value=("pkg/use.py", "wrapper"))
            self.button("Связи из карты…")()
            self.drain_worker()
            result = panel.last_result
            self.assertEqual(result.direct_total, 34)
            self.assertEqual(result.test_total, 33)
            self.assertEqual(len(result.direct), 24)
            self.assertEqual(len(result.tests), 12)
            self.assertEqual((result.tests[0].kind, result.tests[0].source_span), ("import", (1, 1)))
            self.assertIn("Прямые статические связи: 34; показано 4", panel.link_status.get())
            self.button("Подробнее о связях")()
            self.assertIn("Прямые статические связи: 34; показано 24", panel.detail_status.get())
            self.assertIn("Ссылки из тестов (не результаты тестирования): 33; показано 12", panel.detail_status.get())

    def test_symbol_continuation_reads_same_verified_graph_without_duplicate_rows(self):
        self.put(self.root,"tests/test_use.py","from pkg.use import wrapper\n" +
                 "".join(f"def test_wrapper_{i}():\n    assert wrapper() == 1\n" for i in range(32)))
        self.put(self.root,"pkg/use.py","from pkg.core import calculate\ndef wrapper():\n    return calculate()\n" +
                 "from pkg import core\n"*9)
        self.commit(self.root)
        panel = self.view.map_panel
        with patch.object(dependency_snapshot,"_MAX_EDGES",8):
            self.button("Построить карту")()
            self.drain_worker()
            panel.choose_links = Mock(return_value=("pkg/use.py","wrapper"))
            self.button("Связи из карты…")()
            self.drain_worker()
            first = panel.last_result
            self.assertEqual((first.direct_total,first.test_total,first.candidate_total),(34,33,9))
            self.assertEqual((len(first.direct),len(first.tests),len(first.candidates)),(24,12,8))
            next_button = self.button("Следующие связи карты")
            self.button("Подробнее о связях")()
            rows = [list(first.direct),list(first.tests),list(first.candidates)]
            pin = first.graph.pin
            while panel.last_result.continuation is not None:
                next_button()
                self.drain_worker()
                result = panel.last_result
                self.assertEqual(result.graph.pin,pin)
                self.assertEqual((result.direct_total,result.test_total,result.candidate_total),(34,33,9))
                self.assertEqual(result.offsets,tuple(map(len,rows)))
                for accumulated,page in zip(rows,(result.direct,result.tests,result.candidates)):
                    accumulated.extend(page)
                self.assertLessEqual(len(rows[0]),34)
            self.assertEqual(tuple(map(len,rows)),(34,33,9))
            self.assertEqual(tuple(len(set(category)) for category in rows),(34,33,9))
            next_button()
            self.assertFalse(panel.active)

    def test_continuation_rejects_other_selection_and_retains_prior_on_cancel(self):
        self.put(self.root,"tests/test_use.py","from pkg.use import wrapper\n" +
                 "".join(f"def test_wrapper_{i}():\n    assert wrapper() == 1\n" for i in range(16)))
        self.commit(self.root)
        panel = self.view.map_panel
        self.button("Построить карту")()
        self.drain_worker()
        panel.choose_links = Mock(return_value=("pkg/use.py","wrapper"))
        self.button("Связи из карты…")()
        self.drain_worker()
        self.button("Подробнее о связях")()
        first = panel.last_result
        cursor = first.continuation
        scope = panel.scope
        self.assertIsNotNone(cursor)
        for wrong_scope, path, symbol, wrong_cursor in (
            (replace(scope,profile="broad"),cursor.path,cursor.symbol,cursor),
            (replace(scope,project=replace(scope.project,id="11111111-1111-4111-8111-111111111111")),cursor.path,cursor.symbol,cursor),
            (scope,cursor.path,"other",cursor),
            (scope,"pkg/core.py",cursor.symbol,cursor),
            (scope,cursor.path,cursor.symbol,replace(cursor,offsets=(True,1,0))),
            (scope,cursor.path,cursor.symbol,replace(cursor,offsets=(999999,1,0))),
        ):
            with self.subTest(path=path,symbol=symbol,cursor=wrong_cursor), self.assertRaises(ValueError):
                workspace_map.observe_links(wrong_scope,path,symbol,Event(),continuation=wrong_cursor)
        stopped = Event()
        stopped.set()
        with self.assertRaises(CancelledError):
            workspace_map.observe_links(scope,cursor.path,cursor.symbol,stopped,continuation=cursor)
        original = workspace_map.observe_links
        entered = Event()

        def wait_before_read(*args, **kwargs):
            cancel = args[3]
            entered.set()
            if not cancel.wait(10):
                raise AssertionError("UI never cancelled page")
            return original(*args, **kwargs)

        prior_text = panel.detail_status.get()
        with patch.object(workspace_map,"observe_links",wait_before_read):
            self.button("Следующие связи карты")()
            self.assertTrue(entered.wait(10))
            self.button("Отменить")()
            self.drain_worker()
        self.assertIs(panel.last_result,first)
        self.assertEqual(panel.detail_status.get(),prior_text)
        # A completed worker can still be cancelled before the Tk poll has
        # accepted its next page. Keep the prior page in this race as well.
        self.button("Следующие связи карты")()
        panel.job.thread.join(timeout=20)
        self.assertFalse(panel.job.thread.is_alive())
        self.button("Отменить")()
        self.drain_worker()
        self.assertIs(panel.last_result,first)
        self.assertEqual(panel.detail_status.get(),prior_text)
        self.put(self.root,"pkg/core.py","def calculate():\n    return 17\n")
        self.commit(self.root)
        with patch.object(workspace_map.LocalGit,"blob",side_effect=AssertionError("source read")):
            history = workspace_map.observe_links(scope,cursor.path,cursor.symbol,Event(),continuation=cursor)
        self.assertEqual(history.graph.pin,first.graph.pin)
        self.assertFalse(history.graph.current)
        self.assertEqual(history.offsets,cursor.offsets)
        self.button("Построить карту")()
        self.drain_worker()
        with self.assertRaises(ValueError):
            workspace_map.observe_links(scope,cursor.path,cursor.symbol,Event(),continuation=cursor)

    def test_query_picker_scope_change_cannot_launch_stale_selection(self):
        panel = self.view.map_panel

        def select():
            panel.profile.set("broad")
            panel.profile.set("compact")
            return "pkg/use.py", "wrapper"

        panel.choose_links = select
        self.button("Связи из карты…")()
        self.assertFalse(panel.active)
        self.assertFalse(self.view._busy)
        self.assertIsNone(panel.last_result)

    def test_map_status_reports_filtered_and_unparseable_without_claiming_completeness(self):
        self.put(self.root, "pkg/broken.py", "def unfinished(:\n")
        self.put(self.root, "secrets/fixture.py", "# harmless synthetic path exclusion\n")
        self.commit(self.root)
        panel = self.view.map_panel
        self.button("Построить карту")()
        self.drain_worker()
        self.assertIn("Завершено", panel.status.get())
        self.assertIn("Не разобрано: 1", panel.status.get())
        self.assertIn("Всего записей Python в Git: 5", panel.status.get())
        self.assertIn("исключённый путь: 1", panel.status.get())
        self.button("Состояние карты")()
        self.drain_worker()
        self.assertIn("pkg/broken.py: исходник не разобран", panel.status.get())
        self.assertIn("исключённый путь: 1", panel.status.get())
        self.assertNotIn("secrets/fixture.py", panel.status.get())
        panel.choose_links = Mock(return_value=("pkg/broken.py", "unfinished"))
        self.button("Связи из карты…")()
        self.drain_worker()
        self.assertIn("Файл не разобран", panel.link_status.get())
        self.assertIn("не доказывает", panel.link_status.get().lower())

    def test_inspection_head_advance_after_graph_confirmation_cannot_report_current(self):
        panel = self.view.map_panel
        self.button("Построить карту")()
        self.drain_worker()
        original = workspace_map._Read.head

        def changed(reader):
            self.put(self.root, "pkg/core.py", "def calculate():\n    return 17\n")
            self.commit(self.root)
            return original(reader)

        with patch.object(workspace_map._Read, "head", changed):
            self.button("Состояние карты")()
            self.drain_worker()
        self.assertIn("Историческая карта", panel.status.get())
        self.assertNotIn("Текущая карта", panel.status.get())

    def test_inspection_unknown_head_after_graph_confirmation_cannot_report_current(self):
        panel = self.view.map_panel
        self.button("Построить карту")()
        self.drain_worker()
        with patch.object(workspace_map._Read, "head", return_value=None):
            self.button("Состояние карты")()
            self.drain_worker()
        self.assertIn("Сохранённая карта (актуальность не подтверждена)", panel.status.get())
        self.assertNotIn("Текущая карта", panel.status.get())
