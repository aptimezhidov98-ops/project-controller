"""One private-name call has two distinct lexical bindings in the same file."""
import json
import unittest
from threading import Event

import test_dependency_links as legacy
import test_workspace_map as managed
from test_plan_local import run_cli

from project_controller import workspace_map

SOURCE = """def __go(): return 1
def _C__go(): return 2
class C:
    def run(self):
        return __go()
def plain():
    return __go()
"""


class RefutationPublicTests(unittest.TestCase):
    def test_legacy_observes_distinct_private_binding(self):
        case = legacy.DependencyLinksTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.repo.put("m.py", SOURCE.encode())
        report = case.report(case.repo.commit(), "--focus", "m.py")
        result = case.call(report, path="m.py", symbol="C.run")
        self.assertEqual([r["target"]["symbol"] for r in result["links"]], ["__go"])
        file, pin, tree = report
        def links(name):
            rc, out, error = run_cli("dependency-links", "--effective", "--repository", case.repo.root,
                                     "--state-dir", case.state, "--tree", tree, "--report", file, pin,
                                     "--path", "m.py", "--symbol", name)
            self.assertIn(rc, (0, 4))
            self.assertEqual(error, "")
            value = json.loads(out)
            self.assertEqual(value["proof"]["status"], "checked")
            return [(r["source"]["symbol"], r["target"]["symbol"]) for r in value["links"] if r["category"] == "lexical"]
        self.assertEqual(links("C.run"), [("C.run", "_C__go")])
        self.assertEqual(links("_C__go"), [("C.run", "_C__go")])
        self.assertEqual(links("__go"), [("plain", "__go")])
        self.assertEqual(links("plain"), [("plain", "__go")])

    def test_connection_status_ignores_only_refuted_diagnostics(self):
        from dataclasses import replace
        from unittest.mock import Mock

        import test_project_workspace as workspace

        from project_controller.dependency_links import OPERATION, run_operation

        case = legacy.DependencyLinksTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.repo.put("m.py", SOURCE.replace("def plain():\n    return __go()", "def isolated(): return 0").encode())
        report = case.report(case.repo.commit(), "--focus", "m.py")
        ui = workspace.WorkspaceViewTests()
        ui.setUp()
        self.addCleanup(ui.doCleanups)
        ui.add(case.repo.root)
        view = ui.view
        view.open_section("chat")
        view.new_conversation()
        action = next(c.kwargs["command"] for c in ui.widgets.Button.call_args_list
                      if c.kwargs.get("text") == "С проверкой привязок…")
        for name, effective, lexical_count, refuted_count in [
            ("__go", False, 1, 0), ("__go", True, 0, 1),
            ("_C__go", False, 0, 0), ("_C__go", True, 1, 1),
            ("C.run", True, 1, 1), ("isolated", False, 0, 0), ("isolated", True, 0, 0),
        ]:
            with self.subTest(name=name, effective=effective):
                request = case.request(report, path="m.py", symbol=name, project=view.project)
                result = run_operation(OPERATION, replace(request, effective=effective))
                self.assertEqual(result["counts"]["lexical"]["total"], lexical_count)
                self.assertEqual(result["counts"].get("refuted", {}).get("total", 0), refuted_count)
                self.assertEqual(len(result["links"]), lexical_count + refuted_count)
                self.assertEqual(result["omitted_rows"], 0)
                self.assertTrue(all(result["counts"][key]["total"] == 0
                                    for key in ("candidate_context", "suggested", "stale_context", "historical")))
                expected = "recorded_in_scope" if lexical_count else "no_recorded_connections_in_scope"
                with self.subTest(consumer="operation"):
                    self.assertEqual(result["connection_status"], expected)
            if effective:
                with self.subTest(name=name, consumer="chat"):
                    view.choose_dependency_links = Mock(return_value=request)
                    action()
                    ui.drain()
                    label = view.chat_links_status.get()
                    self.assertEqual("это не доказывает их отсутствие" in label, not lexical_count)
                    if refuted_count:
                        self.assertIn("class_private_name_mangled", label)

    def test_managed_observes_distinct_private_binding(self):
        case = managed.WorkspaceMapTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.put(case.root, "m.py", SOURCE)
        case.commit(case.root)
        case.button("Построить карту")()
        case.drain_worker()
        scope = case.view.map_panel._scope()
        result = workspace_map.observe_links(scope, "m.py", "C.run", Event())
        self.assertEqual([r.target_name for r in result.direct], ["__go"])
        for name, pair in [("C.run", ("C.run", "_C__go")), ("_C__go", ("C.run", "_C__go")),
                           ("__go", ("plain", "__go")), ("plain", ("plain", "__go"))]:
            result = workspace_map.observe_links(scope, "m.py", name, Event(), effective=True)
            self.assertEqual([(r.source_name, r.target_name) for r in result.direct], [pair])
        case.view.map_panel.choose_links = lambda: ("m.py", "C.run")
        case.button("Проверить привязки имён…")()
        case.drain_worker()
        self.assertIn("вместо __go Python ищет _C__go", case.view.map_panel.link_status.get())

    def test_legacy_chat_and_source_change_recompute_with_no_writes(self):
        from dataclasses import replace
        from unittest.mock import Mock

        import test_project_workspace as workspace

        from project_controller.dependency_links import OPERATION, run_operation

        case = legacy.DependencyLinksTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.repo.put("m.py", SOURCE.encode())
        report = case.report(case.repo.commit(), "--focus", "m.py")
        before = {path.name: path.read_bytes() for path in case.state.iterdir() if path.is_file()}
        ui = workspace.WorkspaceViewTests()
        ui.setUp()
        self.addCleanup(ui.doCleanups)
        ui.add(case.repo.root)
        view = ui.view
        view.open_section("chat")
        view.new_conversation()
        view.choose_dependency_links = Mock(return_value=case.request(report, path="m.py", symbol="C.run", project=view.project))
        action = next(c.kwargs["command"] for c in ui.widgets.Button.call_args_list
                      if c.kwargs.get("text") == "С проверкой привязок…")
        action()
        ui.drain()
        self.assertIn("class_private_name_mangled", view.chat_links_status.get())
        self.assertIn("corrected_direct_lexical_binding", view.chat_links_status.get())
        self.assertEqual(before, {path.name: path.read_bytes() for path in case.state.iterdir() if path.is_file()})
        changed = SOURCE.replace("run(self)", "run(self, _C__go)")
        case.repo.put("m.py", changed.encode())
        latest = case.report(case.repo.commit(), "--focus", "m.py")
        req = case.request(latest, path="m.py", symbol="C.run")
        value = run_operation(OPERATION, replace(req, effective=True))
        self.assertEqual([r["target"]["symbol"] for r in value["links"]], ["__go"])
        self.assertNotEqual(value["proof"]["status"], "checked")

    def test_real_large_profile_over_verifier_limit_retains_raw(self):
        from dataclasses import replace

        from project_controller.dependency_links import OPERATION, run_operation

        case = legacy.DependencyLinksTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.repo.put("m.py", SOURCE.encode() + b"#" + b"x" * 65536 + b"\n")
        report = case.report(case.repo.commit(), "--focus", "m.py", "--profile", "large")
        request = case.request(report, path="m.py", symbol="C.run")
        raw = run_operation(OPERATION, request)
        effective = run_operation(OPERATION, replace(request, effective=True))
        self.assertEqual(raw["links"], effective["links"])
        self.assertEqual(effective["proof"]["status"], "source_unavailable_or_over_limit")

    def test_pins_historical_non_python_environment_and_one_read(self):
        from dataclasses import replace
        from unittest.mock import patch

        from project_controller import dependency_refutation as refute
        from project_controller.dependency_links import OPERATION, run_operation
        from project_controller.git_change_inventory import LocalGit

        case = legacy.DependencyLinksTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.repo.put("m.py", SOURCE.encode())
        report = case.report(case.repo.commit(), "--focus", "m.py")
        request = replace(case.request(report, path="m.py", symbol="C.run"), effective=True)
        blob = LocalGit.blob
        with patch.object(LocalGit, "blob", autospec=True, side_effect=blob) as read:
            fresh = run_operation(OPERATION, request)
            self.assertEqual(read.call_count, 1)
        self.assertEqual((fresh["proof"]["status"], fresh["proof"]["working_tree"]), ("checked", "unverified"))
        self.assertEqual(next(row["columns_utf8"] for row in fresh["links"] if row["category"] == "refuted"), [15, 21])
        with patch.object(refute, "current_compiler_target", return_value=None):
            unavailable = run_operation(OPERATION, request)
        self.assertEqual(unavailable["proof"]["status"], "unverified_scope")
        self.assertEqual([r["target"]["symbol"] for r in unavailable["links"]], ["__go"])
        case.repo.put("external.data", b"resource change")
        next_commit = case.repo.commit()
        historical = run_operation(OPERATION, request)
        self.assertEqual(historical["proof"]["status"], "historical_or_unconfirmed")
        self.assertEqual([r["target"]["symbol"] for r in historical["links"]], ["__go"])
        next_report = case.report(next_commit, "--focus", "m.py", "--previous", *case.fixture.index(json.loads(report[0].read_bytes())))
        new = run_operation(OPERATION, replace(case.request(next_report, path="m.py", symbol="C.run"), effective=True))
        self.assertEqual(new["coverage"]["shared_resources"], "changed_unexamined")
        self.assertNotEqual(new["tree"], fresh["tree"])
        self.assertEqual(new["proof"]["status"], "checked")
        self.assertEqual(new["authority"], "not_evaluated")
        other = legacy.DependencyLinksTests()
        other.setUp()
        self.addCleanup(other.doCleanups)
        other.repo.put("m.py", SOURCE.encode())
        other_report = other.report(other.repo.commit(), "--focus", "m.py")
        local = run_operation(OPERATION, replace(other.request(other_report, path="m.py", symbol="C.run"), effective=True))
        self.assertNotEqual(local["proof"]["binding"], fresh["proof"]["binding"])
        mixed = run_operation(OPERATION, replace(request, repository=str(other.repo.root)))
        self.assertEqual(mixed["status"], "recheck")

    def test_page_mode_version_cancellation_and_receipt(self):
        from concurrent.futures import CancelledError
        from dataclasses import replace
        from unittest.mock import patch

        from project_controller import dependency_refutation as refute
        from project_controller.dependency_links import OPERATION, run_operation
        from project_controller.dependency_receipt import ReceiptStore

        source = SOURCE + "".join(f"def use_{n}(): return __go()\n" for n in range(30))
        case = legacy.DependencyLinksTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.repo.put("m.py", source.encode())
        report = case.report(case.repo.commit(), "--focus", "m.py")
        raw = case.request(report, path="m.py", symbol="__go")
        request = replace(raw, effective=True)
        first = run_operation(OPERATION, request)
        self.assertEqual(first["counts"]["lexical"]["total"], 31)
        self.assertEqual(first["counts"]["refuted"]["total"], 1)
        cursor = first["page"]["next"]
        self.assertEqual(run_operation(OPERATION, replace(raw, continuation=cursor))["status"], "recheck")
        other = run_operation(OPERATION, raw)["page"]["next"]
        self.assertEqual(run_operation(OPERATION, replace(request, continuation=other))["status"], "recheck")
        with patch.object(refute, "VERIFIER", "different-verifier"):
            self.assertEqual(run_operation(OPERATION, replace(request, continuation=cursor))["status"], "recheck")
        following_page = run_operation(OPERATION, replace(request, continuation=cursor))
        self.assertNotEqual(following_page["status"], "recheck")
        self.assertEqual(following_page["connection_status"], "recorded_in_scope")
        self.assertEqual(following_page["counts"]["refuted"]["total"], 1)

        gui = managed.WorkspaceMapTests()
        gui.setUp()
        self.addCleanup(gui.doCleanups)
        gui.put(gui.root, "m.py", source)
        gui.commit(gui.root)
        gui.button("Построить карту")()
        gui.drain_worker()
        scope = gui.view.map_panel._scope()
        state = workspace_map.state_directory(scope, create=False)
        receipt = ReceiptStore(scope.project, state, scope.profile).path
        before = receipt.read_bytes()
        first_page = workspace_map.observe_links(scope, "m.py", "__go", Event(), effective=True)
        cursor = first_page.continuation
        self.assertEqual((first_page.direct_total, len(first_page.refuted)), (31, 1))
        with self.assertRaises(ValueError):
            workspace_map.observe_links(scope, "m.py", "__go", Event(), continuation=cursor)
        with patch.object(refute, "VERIFIER", "different-verifier"), self.assertRaises(ValueError):
            workspace_map.observe_links(scope, "m.py", "__go", Event(), continuation=cursor, effective=True)
        following = workspace_map.observe_links(scope, "m.py", "__go", Event(), continuation=cursor, effective=True)
        self.assertEqual(len(following.direct) + len(first_page.direct), 31)
        stopped = Event()
        stopped.set()
        with self.assertRaises(CancelledError):
            workspace_map.observe_links(scope, "m.py", "__go", stopped, effective=True)
        gui.put(gui.root, "other.txt", "change")
        gui.commit(gui.root)
        history = workspace_map.observe_links(scope, "m.py", "C.run", Event(), effective=True)
        self.assertEqual(history.proof_status, "historical_or_unconfirmed")
        self.assertEqual([row.target_name for row in history.direct], ["__go"])
        self.assertEqual(receipt.read_bytes(), before)


class ProofBoundaries(unittest.TestCase):
    def inputs(self, source, profile, name="C.run", target="__go"):
        from unittest.mock import Mock

        from project_controller.dependency_graph import _edge, _node
        from project_controller.dependency_metadata import parse_file
        from project_controller.git_change_inventory import git_blob_digest

        data = source.encode()
        oid = git_blob_digest(data).hex()
        file = parse_file("m.py", oid, data, profile=profile)
        file["unique_module"] = True
        nodes = {n: _node(file, n, [start, end], profile=profile) for n, start, end, _ in file["functions"]}
        span = [i for i, line in enumerate(source.splitlines(), 1) if "return " + target + "(" in line][0]
        edge = _edge("call", nodes[name], nodes[target], [span, span])
        git = Mock()
        git.blob.return_value = data
        return file, [edge], git

    def test_proof_profiles_and_conflicting_or_unavailable_facts(self):
        from dataclasses import replace

        from project_controller.dependency_metadata import PROFILES
        from project_controller.dependency_refutation import verify

        for profile in PROFILES.values():
            with self.subTest(profile=profile.name):
                file, rows, git = self.inputs(SOURCE, profile)
                verdict = verify(file, rows, profile, git)
                self.assertEqual(verdict.at(rows[0]).replacement["name"], "_C__go")
                self.assertFalse(verify(file, [*rows, dict(rows[0], target=verdict.at(rows[0]).replacement)],
                                        profile, git).sites)
                self.assertFalse(verify(dict(file, issues=["fact_limit"]), rows, profile, git).sites)
                self.assertFalse(verify(dict(file, functions=file["functions"][:-1]), rows, profile, git).sites)
                self.assertFalse(verify(file, rows, replace(profile, analyzer="stale-analyzer"), git).sites)
                self.assertFalse(verify(file, rows * 129, profile, git).sites)
                git.blob.return_value = b"wrong blob"
                self.assertEqual(verify(file, rows, profile, git).status, "conflicting_evidence")
                git.blob.side_effect = ValueError("unavailable")
                self.assertFalse(verify(file, rows, profile, git).sites)

    def test_shadowing_unsupported_forms_and_line_collisions_do_not_exclude(self):
        from project_controller.dependency_metadata import COMPACT_PROFILE as profile
        from project_controller.dependency_refutation import verify

        for label, src, caller, target in [
            ("parameter", SOURCE.replace("run(self)", "run(self, _C__go)"), "C.run", "__go"),
            ("alias", SOURCE + "alias = _C__go\n", "C.run", "__go"),
            ("global", SOURCE.replace("        return", "        global __go\n        return"), "C.run", "__go"),
            ("rebind", SOURCE + "_C__go = __go\n", "C.run", "__go"),
            ("decorated", SOURCE.replace("    def run", "    @staticmethod\n    def run"), "C.run", "__go"),
            ("same line", SOURCE.replace("return __go()", "return __go() or __go()"), "C.run", "__go"),
            ("dunder", SOURCE.replace("__go", "__go__"), "C.run", "__go__"),
            ("underscores", SOURCE.replace("class C:", "class ___:"), "___.run", "__go"),
            ("absent alternate", SOURCE.replace("_C__go(): return 2", "_other(): return 2"), "C.run", "__go"),
            ("dynamic", SOURCE + "def dynamic(): return globals()\n", "C.run", "__go"),
            ("local", SOURCE.replace("        return", "        def nested(): return 0\n        return"), "C.run", "__go"),
            ("nonlocal", SOURCE + "def outer():\n    x = 1\n    def inner():\n        nonlocal x\n", "C.run", "__go"),
        ]:
            with self.subTest(label=label):
                file, rows, git = self.inputs(src, profile, caller, target)
                # Even a superficially valid snapshot claiming complete coverage
                # is not allowed to establish a stronger claim than the source.
                self.assertFalse(verify(dict(file, issues=[]), rows, profile, git).sites)
