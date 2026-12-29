"""One fixed local read through CLI, chat and a mock caller; no analysis rebuild."""

import hashlib
import json
import shutil
import unittest
from unittest.mock import Mock, patch

import test_dependency_map as maps
import test_diff_coverage as git_fixture
import test_project_workspace as workspace
from test_plan_local import run_cli

from project_controller import dependency_graph
from project_controller.git_change_inventory import LocalGit


@unittest.skipUnless(git_fixture.GIT, "Git is required for pinned dependency links")
class DependencyLinksTests(unittest.TestCase):
    def setUp(self):
        fixture = maps.DependencyMapTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.repo = fixture.repo
        self.state = fixture.state

    def report(self, revision=None, *flags):
        rc, output, error = run_cli("dependency-map", "--repository", self.repo.root, "--state-dir", self.state,
                                    "--commit", revision or self.fixture.base, *flags)
        self.assertIn(rc, (0, 4), output)
        self.assertEqual(error, "")
        value = json.loads(output)
        return self.state / value["report_file"], value["report_sha256"], value["tree"]

    def request(self, report, *, path="pkg/use.py", symbol="wrapper", repository=None, directory=None, project=None):
        from project_controller.dependency_links import DependencyLinksRequest
        file, pin, tree = report
        return DependencyLinksRequest(str(repository or self.repo.root), str(directory or self.state), tree,
                                      str(file), pin, path, symbol, project=project)

    def call(self, report, *, path="pkg/use.py", symbol="wrapper", repository=None, directory=None, code=4):
        file, pin, tree = report
        rc, output, error = run_cli("dependency-links", "--repository", repository or self.repo.root,
                                    "--state-dir", directory or self.state, "--tree", tree,
                                    "--report", file, pin, "--path", path, "--symbol", symbol)
        self.assertEqual((rc, error), (code, ""), output)
        self.assertLessEqual(len(output.replace("\n", "\r\n").encode("utf-8")), 4096)
        self.assertNotIn(str(self.fixture.root), output)
        self.assertNotIn("PRIVATE_LITERAL", output)
        result = json.loads(output)
        self.assertEqual(result["operation"], "dependency-links-v1")
        self.assertEqual(result["authority"], "not_evaluated")
        return result

    def test_exact_cli_core_mock_parity_incident_links_and_no_reanalysis(self):
        report = self.report(None, "--focus", "pkg/core.py")
        from project_controller.dependency_links import run_operation
        before = {p.name: p.read_bytes() for p in self.state.iterdir()}
        with (patch.object(LocalGit, "blob", side_effect=AssertionError("source read")),
              patch.object(LocalGit, "blobs", side_effect=AssertionError("source batch read")),
              patch.object(dependency_graph, "resolve", side_effect=AssertionError("graph rebuild")),
              patch("project_controller.dependency_map.resolve", side_effect=AssertionError("graph rebuild")),
              patch("project_controller.dependency_map.publish_plan_bytes", side_effect=AssertionError("artifact write"))):
            value = self.call(report)
            mock_adapter = Mock(wraps=run_operation)
            self.assertEqual(mock_adapter("dependency-links-v1", self.request(report)), value)
        self.assertEqual(value["tree"], report[2])
        self.assertEqual(value["report_sha256"], report[1])
        self.assertEqual(value["status"], "incomplete")  # fixture has malformed/redacted/unknown files
        self.assertEqual(value["source_status"], "parsed")
        self.assertEqual(value["source_observation"], "read_or_attempted")
        self.assertEqual(value["definition"]["span"], [2, 3])
        self.assertEqual(value["counts"]["lexical"], {"total": 3, "shown": 3})
        self.assertEqual({(row["direction"], row["kind"], row["source"]["path"], row["target"]["path"], tuple(row["span"]))
                          for row in value["links"]}, {
            ("incoming", "import", "tests/test_use.py", "pkg/use.py", (1, 1)),
            ("incoming", "call", "tests/test_use.py", "pkg/use.py", (3, 3)),
            ("outgoing", "call", "pkg/use.py", "pkg/core.py", (3, 3)),
        })
        self.assertEqual(value["omitted_rows"], 0)
        self.assertEqual({p.name: p.read_bytes() for p in self.state.iterdir()}, before)

    def test_scope_and_exact_pins_fail_closed_and_historical_is_not_current(self):
        report = self.report(None, "--focus", "pkg/core.py")
        from project_controller.dependency_links import run_operation
        with patch("project_controller.dependency_links._bind", side_effect=AssertionError("invalid request read")):
            self.assertEqual(run_operation("unknown", self.request(report))["reason"], "unsupported_operation")
            self.assertEqual(run_operation("dependency-links-v1", self.request(report, path="secrets/private.py"))["reason"], "invalid_request")
        file, pin, tree = report
        self.assertEqual(self.call((file, pin, "1" * 40))["status"], "recheck")
        wrong = self.call((file, "1" * 64, tree))
        self.assertEqual(wrong["status"], "recheck")
        self.assertNotIn("links", wrong)
        self.assertEqual(self.call(report, path="pkg/unrelated.py", symbol="other")["reason"], "outside_relevant_scope")
        self.assertEqual(self.call(report, path="pkg/malformed.py", symbol="broken")["reason"], "source_unparsed")
        self.assertEqual(self.call(report, path="pkg/missing.py", symbol="anything")["reason"], "path_not_observed")
        self.assertEqual(self.call(report, symbol="not_here")["reason"], "symbol_not_observed")
        elsewhere = self.fixture.root / "other-index"
        elsewhere.mkdir(mode=0o700)
        for path in self.state.iterdir():
            shutil.copyfile(path, elsewhere / path.name)
            (elsewhere / path.name).chmod(0o600)
        copied = self.call((elsewhere / file.name, pin, tree), directory=elsewhere)
        self.assertEqual(copied["status"], "recheck")
        index_path = self.state / f"dependency-map-{json.loads(file.read_bytes())['index_sha256']}.json"
        raw = index_path.read_bytes()
        index_path.unlink()
        self.assertEqual(self.call(report)["status"], "recheck")
        index_path.write_bytes(raw)
        index_path.chmod(0o600)
        self.repo.put("pkg/unrelated.py", b"def other():\n    return 17\n")
        self.repo.commit()
        self.assertEqual(self.call(report)["freshness"], "historical_commit")

    def test_candidates_suggestions_and_historical_context_are_not_lexical(self):
        initial = self.report()
        previous = json.loads(initial[0].read_bytes())
        functions = {row["name"]: row for row in previous["functions"]}
        source, target = functions["wrapper"], functions["calculate"]
        response = {"schema_version": 1, "kind": "dependency_suggestions_v1", "analyzer": previous["analyzer"],
                    "commit": previous["commit"], "tree": previous["tree"], "suggestions": [
                    {"source": source["id"], "target": target["id"], "evidence": "mock_semantic_review",
                     "source_span": [2, 3], "target_span": [1, 2]}]}
        answer = self.state / "review.json"
        answer.write_bytes(maps.canonical(response))
        answer.chmod(0o600)
        suggested = self.report(None, "--previous", *self.fixture.index(previous), "--suggestions", answer,
                                hashlib.sha256(answer.read_bytes()).hexdigest())
        value = self.call(suggested)
        self.assertEqual(value["counts"]["suggested"]["total"], 1)
        self.assertTrue(any(row["category"] == "suggested" and row["evidence"] == "mock_semantic_review" for row in value["links"]))
        self.repo.put("pkg/use.py", b"from pkg import core\ndef wrapper():\n    return core.calculate()\n")
        changed = self.repo.commit()
        later = self.report(changed, "--previous", *self.fixture.index(json.loads(suggested[0].read_bytes())))
        value = self.call(later)
        self.assertGreater(value["counts"]["candidate_context"]["total"], 0)
        self.assertGreater(value["counts"]["historical"]["total"], 0)
        self.assertEqual(value["counts"]["stale_context"]["total"], 1)
        self.assertEqual(value["counts"]["suggested"]["total"], 0)
        self.assertFalse(any(row["category"] == "lexical" and row["kind"] == "call" and row["direction"] == "outgoing" for row in value["links"]))

    def test_bounded_rows_exact_totals_and_true_zero_only_in_observed_scope(self):
        for index in range(24):
            self.repo.put(f"pkg/caller_{index:02}.py", b"from pkg.core import calculate\ndef work():\n    return calculate()\n")
        revision = self.repo.commit()
        report = self.report(revision)
        value = self.call(report, path="pkg/core.py", symbol="calculate")
        self.assertEqual(value["counts"]["lexical"]["total"], 50)
        self.assertGreater(value["omitted_rows"], 0)
        self.assertEqual(value["omitted_rows"], sum(row["total"]-row["shown"] for row in value["counts"].values()))
        self.assertEqual(len(value["links"]), sum(row["shown"] for row in value["counts"].values()))
        zero = self.call(report, path="pkg/unrelated.py", symbol="other")
        self.assertEqual(zero["connection_status"], "no_recorded_connections_in_scope")
        self.assertEqual(zero["links"], [])
        outside = self.call(self.report(revision, "--focus", "pkg/core.py"), path="pkg/unrelated.py", symbol="other")
        self.assertNotEqual(outside.get("connection_status"), "no_recorded_connections_in_scope")

    def test_complete_zero_and_malformed_re_pinned_report_still_require_valid_shape(self):
        from project_controller.dependency_map import _artifact_bytes
        for name in ("pkg/malformed.py", "pkg/dynamic.py", "secrets/private.py"):
            (self.repo.root / name).unlink()
        report = self.report(self.repo.commit())
        value = self.call(report, path="pkg/unrelated.py", symbol="other", code=0)
        self.assertEqual(value["status"], "observed")
        self.assertEqual(value["connection_status"], "no_recorded_connections_in_scope")
        self.assertEqual(value["freshness"], "head_commit_matches_worktree_not_checked")
        self.assertEqual(value["runtime"], "not_observed")
        raw = json.loads(report[0].read_bytes())
        index_path, _ = self.fixture.index(raw)
        # A newly supplied matching file hash does not excuse invalid endpoint shape.
        raw["edges"][0]["source"]["span"] = [0, 0]
        data = _artifact_bytes(raw, index_path.read_bytes())
        pin = hashlib.sha256(data).hexdigest()
        path = self.state / f"dependency-report-{pin}.json"
        path.write_bytes(data)
        path.chmod(0o600)
        result = self.call((path, pin, report[2]))
        self.assertEqual(result["status"], "recheck")
        self.assertNotIn("links", result)
        with patch("project_controller.dependency_links._bind", side_effect=AssertionError("invalid flags read")):
            code, _, _ = run_cli("dependency-links", "--repository", self.repo.root, "--state-dir", self.state,
                                 "--tree", report[2], "--tree", report[2], "--report", report[0], report[1],
                                 "--path", "pkg/core.py", "--symbol", "calculate")
            self.assertEqual(code, 2)

    def test_unreadable_source_is_not_a_zero_connection_claim(self):
        oid = self.repo.git("rev-parse", self.fixture.base + ":pkg/core.py")
        actual = LocalGit.blobs
        def read(repository, oids, limit):
            result = actual(repository, oids, limit)
            if oid in result:
                result[oid] = None
            return result
        with patch.object(LocalGit, "blobs", autospec=True, side_effect=read):
            report = self.report()
        value = self.call(report, path="pkg/core.py", symbol="calculate")
        self.assertEqual(value["reason"], "source_unreadable")
        self.assertNotIn("connection_status", value)

    def _clean_sources(self):
        for name in ("pkg/malformed.py", "pkg/dynamic.py", "secrets/private.py"):
            (self.repo.root / name).unlink()

    def _repin(self, report, *, index=None):
        from project_controller.dependency_map import _artifact_bytes
        from project_controller.dependency_metadata import canonical
        if index is None:
            index_path, _ = self.fixture.index(report)
            companion = index_path.read_bytes()
        else:
            companion = canonical(index)
            pin = hashlib.sha256(companion).hexdigest()
            index_path = self.state / f"dependency-map-{pin}.json"
            index_path.write_bytes(companion)
            index_path.chmod(0o600)
        data = _artifact_bytes(report, companion)
        pin = hashlib.sha256(data).hexdigest()
        path = self.state / f"dependency-report-{pin}.json"
        path.write_bytes(data)
        path.chmod(0o600)
        return path, pin, report["tree"]

    def test_recorded_worklist_issue_cannot_be_cancelled_by_lower_count_and_observed_label(self):
        self._clean_sources()
        self.repo.put("pkg/problem.py", b"import ordinary_missing_module\ndef problem():\n    return 1\n")
        report = self.report(self.repo.commit(), "--focus", "pkg/problem.py")
        value = json.loads(report[0].read_bytes())
        self.assertEqual(value["status"], "incomplete")
        self.assertEqual(value["coverage"]["uncertain_files"], 1)
        self.assertIn("module_unavailable", next(row["reasons"] for row in value["review_worklist"] if row["path"] == "pkg/problem.py"))
        index_path, _ = self.fixture.index(value)
        index = json.loads(index_path.read_bytes())
        self.assertEqual(next(row["issues"] for row in index["files"] if row["path"] == "pkg/problem.py"), [])
        self.assertEqual(self.call(report, path="pkg/problem.py", symbol="problem")["status"], "incomplete")
        value["status"] = "observed"
        value["coverage"]["uncertain_files"] = 0
        result = self.call(self._repin(value), path="pkg/problem.py", symbol="problem")
        self.assertEqual(result["status"], "recheck")
        self.assertNotIn("links", result)

    def test_recorded_non_python_change_cannot_claim_shared_resources_unanalyzed_away(self):
        self._clean_sources()
        self.repo.put("README.md", b"initial text\n")
        revision = self.repo.commit()
        base = self.report(revision)
        previous = json.loads(base[0].read_bytes())
        self.assertEqual(previous["status"], "observed")
        self.repo.put("README.md", b"updated text\n")
        changed = self.repo.commit()
        report = self.report(changed, "--previous", *self.fixture.index(previous), "--focus", "pkg/unrelated.py")
        value = json.loads(report[0].read_bytes())
        self.assertEqual(value["status"], "incomplete")
        self.assertEqual(value["coverage"]["shared_resources"], "changed_unexamined")
        self.assertEqual(value["changes"], [{"path": "README.md", "status": "modified"}])
        self.assertEqual(self.call(report, path="pkg/unrelated.py", symbol="other")["status"], "incomplete")
        value["status"] = "observed"
        value["coverage"]["shared_resources"] = "not_analyzed"
        result = self.call(self._repin(value), path="pkg/unrelated.py", symbol="other")
        self.assertEqual(result["status"], "recheck")
        self.assertNotIn("links", result)

    def test_shared_change_promotion_preserves_existing_outside_issue_reasons(self):
        self._clean_sources()
        self.repo.put("pkg/problem.py", b"import ordinary_missing_module\ndef problem():\n    return 1\n")
        self.repo.put("README.md", b"initial text\n")
        revision = self.repo.commit()
        base = self.report(revision, "--focus", "pkg/unrelated.py")
        previous = json.loads(base[0].read_bytes())
        self.assertIn({"path": "pkg/problem.py", "reasons": ["module_unavailable"]}, previous["outside_scope_unexamined"])
        self.repo.put("README.md", b"updated text\n")
        changed = self.repo.commit()
        report = self.report(changed, "--previous", *self.fixture.index(previous), "--focus", "pkg/unrelated.py")
        value = json.loads(report[0].read_bytes())
        self.assertEqual(value["coverage"]["uncertain_files"], 1)
        self.assertEqual(value["relevant_paths"], previous["relevant_paths"])
        self.assertEqual(value["outside_scope_unexamined"], [])
        self.assertIn({"path": "pkg/problem.py", "reasons": ["candidate_scope_unconfirmed", "module_unavailable"]}, value["review_worklist"])
        self.assertEqual(self.call(report, path="pkg/unrelated.py", symbol="other")["status"], "incomplete")
        # An earlier inconsistent artifact is still unconfirmed; never rewrite it.
        next(row for row in value["review_worklist"] if row["path"] == "pkg/problem.py")["reasons"].remove("module_unavailable")
        earlier = self._repin(value)
        before = earlier[0].read_bytes()
        self.assertEqual(self.call(earlier, path="pkg/unrelated.py", symbol="other")["status"], "recheck")
        self.assertEqual(earlier[0].read_bytes(), before)

    def test_recorded_nonstale_semantic_endpoints_require_unique_modules(self):
        self._clean_sources()
        revision = self.repo.commit()
        initial = self.report(revision)
        previous = json.loads(initial[0].read_bytes())
        functions = {row["name"]: row for row in previous["functions"]}
        source, target = functions["wrapper"], functions["calculate"]
        response = {"schema_version": 1, "kind": "dependency_suggestions_v1", "analyzer": previous["analyzer"],
                    "commit": previous["commit"], "tree": previous["tree"], "suggestions": [
                    {"source": source["id"], "target": target["id"], "evidence": "mock_semantic_review",
                     "source_span": [2, 3], "target_span": [1, 2]}]}
        answer = self.state / "ambiguous-review.json"
        answer.write_bytes(maps.canonical(response))
        answer.chmod(0o600)
        suggested = self.report(revision, "--previous", *self.fixture.index(previous), "--suggestions", answer,
                                hashlib.sha256(answer.read_bytes()).hexdigest())
        self.assertEqual(self.call(suggested, code=0)["counts"]["suggested"]["total"], 1)
        self.repo.put("pkg/core/__init__.py", b"def calculate():\n    return 3\n")
        ambiguous = self.repo.commit()
        report = self.report(ambiguous, "--previous", *self.fixture.index(json.loads(suggested[0].read_bytes())))
        value = json.loads(report[0].read_bytes())
        self.assertEqual(value["suggestions"][0]["status"], "stale")
        original = self.call(report)
        self.assertEqual(original["counts"]["stale_context"]["total"], 1)
        self.assertEqual(original["counts"]["suggested"]["total"], 0)
        index_path, _ = self.fixture.index(value)
        index = json.loads(index_path.read_bytes())
        self.assertFalse(next(row["unique_module"] for row in index["files"] if row["path"] == "pkg/core.py"))
        self.assertEqual(index["suggestions"][0]["target"], target["id"])
        value["suggestions"][0]["status"] = "suggested"
        index["suggestions"][0]["status"] = "suggested"
        result = self.call(self._repin(value, index=index))
        self.assertEqual(result["status"], "recheck")
        self.assertNotIn("links", result)

    def test_chat_explicit_action_dirty_cancel_stale_and_transient_no_history_write(self):
        report = self.report(None, "--focus", "pkg/core.py")
        ui = workspace.WorkspaceViewTests()
        ui.setUp()
        self.addCleanup(ui.doCleanups)
        view = ui.view
        ui.add(self.repo.root)
        view.open_section("chat")
        view.new_conversation()
        view.composer.content = "Локальная заметка без отправки"
        view.choose_dependency_links = Mock(return_value=self.request(report, project=view.project))
        action = next(c.kwargs["command"] for c in ui.widgets.Button.call_args_list
                      if c.kwargs.get("text") == "Связи функции…")
        with patch.object(view.store, "save_draft", side_effect=AssertionError("implicit save")):
            action()
            ui.drain()
        self.assertIn(report[1], view.chat_links_status.get())
        self.assertIn("pkg/use.py", view.chat_links_status.get())
        self.assertIn("pkg/core.py", view.chat_links_status.get())
        self.assertEqual(view.composer.content, "Локальная заметка без отправки")
        self.assertEqual(ui.store.conversations(view.project.id).items, ())
        self.assertNotIn(report[1], view.history.content)
        view.save()
        ui.drain()
        saved_id = view.conversation_id
        restarted, _, _ = ui.build()
        ui.drain()
        restarted.project_tree.selection_set(view.project.id)
        restarted.project_selected()
        ui.drain()
        restarted.open_section("chat")
        restarted.project_tree.selection_set("note:" + saved_id)
        restarted.project_selected()
        ui.drain()
        self.assertIn("Локальная заметка без отправки", restarted.history.content)
        self.assertNotIn(report[1], restarted.chat_links_status.get())
        view.choose_dependency_links.return_value = None
        action()
        ui.drain()
        self.assertNotIn(report[1], view.chat_links_status.get())
        self.assertIn("отмен", view.chat_links_status.get().lower())
        view.choose_dependency_links.return_value = self.request(report, project=view.project)
        action()
        view._new_conversation()  # actual UI blocks this while the worker is busy
        ui.drain()
        self.assertNotIn(report[1], view.chat_links_status.get())
        self.assertEqual(len(ui.store.conversations(view.project.id).items), 1)
        self.assertEqual(len(ui.store.messages(view.project.id, saved_id).items), 1)
        self.assertFalse(view._busy)
