"""One offline, immutable dependency snapshot, not runtime or acceptance evidence."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_diff_coverage as git_fixture
from test_plan_local import run_cli

from project_controller import lesson_git_scope
from project_controller.git_change_inventory import LocalGit


def canonical(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


@unittest.skipUnless(git_fixture.GIT, "Git is required for exact dependency observations")
class DependencyMapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        exists = lesson_git_scope._exists
        outer = frozenset(parent / marker for parent in self.root.parents
                          for marker in lesson_git_scope._MARKERS if exists(parent / marker))
        # Same fixture-only outer infrastructure marker isolation as lesson registry.
        isolation = patch.object(lesson_git_scope, "_exists", new=lambda path: path not in outer and exists(path))
        isolation.start()
        self.addCleanup(isolation.stop)
        self.state = self.root / "index"
        self.state.mkdir(mode=0o700)
        self.repo = git_fixture.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)
        for path, body in {
            "pkg/core.py": b"def calculate():\n    return 1\n",
            "pkg/use.py": b"from pkg.core import calculate as calc\ndef wrapper():\n    return calc()\n",
            "tests/test_use.py": b"from pkg.use import wrapper\ndef test_wrapper():\n    assert wrapper() == 1\n",
            "pkg/unrelated.py": b"def other():\n    return 9\n",
            "pkg/malformed.py": b"def broken(:\n",
            "pkg/dynamic.py": b"def lookup(name):\n    return __import__(name)\n",
            "secrets/private.py": b"PRIVATE_LITERAL = 'not for output'\n",
        }.items():
            self.repo.put(path, body)
        self.base = self.repo.commit()

    def call(self, revision, *extra, code=None, repo=None, state=None):
        rc, out, err = run_cli("dependency-map", "--repository", repo or self.repo.root,
                               "--state-dir", state or self.state, "--commit", revision, "--full", *extra)
        self.assertEqual(err, "", out)
        if code is not None:
            self.assertEqual(rc, code, out)
        report = json.loads(out)
        self.assertEqual(report["kind"], "dependency_map_v1")
        self.assertEqual(report["authority"], "not_evaluated")
        self.assertNotIn(str(self.root), out)
        self.assertNotIn("secrets/private.py", out)
        self.assertNotIn("PRIVATE_LITERAL", out)
        return report

    def index(self, report):
        pin = report["index_sha256"]
        path = self.state / f"dependency-map-{pin}.json"
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), pin)
        return path, pin

    def test_graph_spans_reverse_and_forward_worklist_and_unknown_regions(self):
        report = self.call(self.base, "--focus", "pkg/core.py", code=4)
        self.index(report)
        self.assertEqual(report["relevant_paths"], ["pkg/core.py", "pkg/use.py", "tests/test_use.py"])
        self.assertIn("pkg/malformed.py", {x["path"] for x in report["review_worklist"]})
        self.assertIn("pkg/dynamic.py", {x["path"] for x in report["review_worklist"]})
        self.assertTrue(set(report["relevant_paths"]) <= {x["path"] for x in report["review_worklist"]})
        self.assertEqual(report["coverage"]["filtered"], 1)
        self.assertEqual(report["coverage"]["semantic"], "not_evaluated")
        self.assertEqual(report["coverage"]["runtime"], "not_observed")
        calls = [e for e in report["edges"] if e["kind"] == "call"]
        self.assertEqual({(e["source"]["path"], e["source"]["name"], e["target"]["name"], e["span"][0]) for e in calls},
                         {("pkg/use.py", "wrapper", "calculate", 3), ("tests/test_use.py", "test_wrapper", "wrapper", 3)})
        self.assertTrue(any(e["source"]["path"] == "tests/test_use.py" and e["kind"] == "call" for e in report["test_references"]))
        self.assertTrue(any(e["target"]["qualified_name"] == "pkg.core.calculate" for e in calls))
        self.assertNotIn("pkg/unrelated.py", report["relevant_paths"])
        source = self.repo.root / "pkg/core.py"
        source.write_bytes(b"not the pinned tree")
        reopened = self.call(self.base, "--focus", "pkg/core.py", code=4)
        self.assertEqual(reopened["graph_sha256"], report["graph_sha256"])
        self.assertEqual(reopened["index_sha256"], report["index_sha256"])
        self.assertEqual(source.read_bytes(), b"not the pinned tree")

    def test_incremental_reuses_only_exact_unchanged_parse_and_matches_rebuild(self):
        before = self.call(self.base, code=4)
        previous = self.index(before)
        self.repo.put("pkg/core.py", b"def calculate():\n    return 2\n")
        current = self.repo.commit()
        actual = LocalGit.blob
        reads = []
        def read(repo, oid, limit):
            reads.append(oid)
            return actual(repo, oid, limit)
        with patch.object(LocalGit, "blob", autospec=True, side_effect=read):
            incremental = self.call(current, "--previous", *previous, code=4)
        self.assertEqual(incremental["metrics"]["reused"], 4)  # malformed/dynamic metadata may be reusable; failures not read as proof.
        self.assertEqual(incremental["metrics"]["read"], 2)
        self.assertEqual(len(reads), 2)
        self.assertEqual(sum(row["source"] == "pinned_metadata_not_reread" for row in incremental["source_observations"]), 4)
        rebuilt = self.call(current, code=4)
        self.assertEqual(incremental["graph_sha256"], rebuilt["graph_sha256"])
        self.assertEqual(incremental["relevant_paths"], ["pkg/core.py", "pkg/use.py", "tests/test_use.py"])
        self.assertEqual(incremental["changes"], [{"path": "pkg/core.py", "status": "modified"}])

    def test_add_delete_rename_and_ambiguity_re_resolve_unchanged_endpoints(self):
        previous = self.index(self.call(self.base, code=4))
        self.repo.put("pkg/core/__init__.py", b"def calculate():\n    return 0\n")
        ambiguous = self.repo.commit()
        report = self.call(ambiguous, "--previous", *previous, code=4)
        self.assertFalse(any(e["kind"] == "call" and e["target"]["name"] == "calculate" for e in report["edges"]))
        self.assertIn("pkg/use.py", {x["path"] for x in report["review_worklist"]})
        self.assertEqual({e["target"]["path"] for e in report["candidate_edges"] if e["source"]["path"] == "pkg/use.py"},
                         {"pkg/core.py", "pkg/core/__init__.py"})
        previous = self.index(report)
        (self.repo.root / "pkg/core/__init__.py").unlink()
        (self.repo.root / "pkg/core.py").rename(self.repo.root / "pkg/renamed.py")
        (self.repo.root / "pkg/use.py").write_bytes(b"from pkg.renamed import calculate as calc\ndef wrapper():\n    return calc()\n")
        latest = self.repo.commit()
        moved = self.call(latest, "--previous", *previous, code=4)
        self.assertEqual({x["path"] for x in moved["changes"]}, {"pkg/core.py", "pkg/core/__init__.py", "pkg/renamed.py", "pkg/use.py"})
        self.assertTrue(any(e["kind"] == "call" and e["target"]["path"] == "pkg/renamed.py" for e in moved["edges"]))
        self.assertEqual(moved["graph_sha256"], self.call(latest, code=4)["graph_sha256"])

    def test_manual_semantic_evidence_is_separate_immutable_and_stales(self):
        report = self.call(self.base, code=4)
        previous = self.index(report)
        functions = {n["name"]: n for n in report["functions"]}
        source, target = functions["wrapper"], functions["calculate"]
        suggestion = {"schema_version": 1, "kind": "dependency_suggestions_v1", "analyzer": report["analyzer"],
                      "commit": report["commit"], "tree": report["tree"], "suggestions": [
                          {"source": source["id"], "target": target["id"], "evidence": "manual_source_review", "source_span": [2, 3], "target_span": [1, 2]}]}
        path = self.state / "review.json"
        path.write_bytes(canonical(suggestion))
        if path.stat().st_mode & 0o077:
            path.chmod(0o600)
        pin = hashlib.sha256(path.read_bytes()).hexdigest()
        accepted = self.call(self.base, "--previous", *previous, "--suggestions", path, pin, code=4)
        self.assertNotEqual(accepted["index_sha256"], report["index_sha256"])
        self.assertEqual(accepted["graph_sha256"], report["graph_sha256"])
        self.assertEqual(accepted["suggestions"][0]["status"], "suggested")
        self.assertEqual(previous[0].read_bytes(), canonical(json.loads(previous[0].read_bytes())))
        marked = self.index(accepted)
        self.repo.put("pkg/unrelated.py", b"def other():\n    return 10\n")
        unrelated = self.repo.commit()
        carried = self.call(unrelated, "--previous", *marked, code=4)
        self.assertEqual(carried["suggestions"][0]["status"], "suggested")
        marked = self.index(carried)
        self.repo.put("pkg/core.py", b"def calculate():\n    return 2\n")
        current = self.repo.commit()
        stale = self.call(current, "--previous", *marked, code=4)
        self.assertEqual(stale["suggestions"][0]["status"], "stale")
        self.assertNotIn("suggested", [e["kind"] for e in stale["edges"]])
        bad = {**suggestion, "commit": current}
        path.write_bytes(canonical(bad))
        rejected = self.call(current, "--suggestions", path, hashlib.sha256(path.read_bytes()).hexdigest(), code=4)
        self.assertIsNone(rejected["index_sha256"])

    def test_new_target_resolves_cached_source_and_removed_source_is_historical(self):
        self.repo.put("pkg/waiting.py", b"from pkg.future import ready\ndef waiting():\n    return ready()\n")
        base = self.repo.commit()
        previous = self.index(self.call(base, code=4))
        self.repo.put("pkg/future.py", b"def ready():\n    return True\n")
        added = self.repo.commit()
        report = self.call(added, "--previous", *previous, code=4)
        self.assertIn("pkg/waiting.py", report["affected_paths"])
        self.assertTrue(any(e["kind"] == "call" and e["source"]["path"] == "pkg/waiting.py" and e["target"]["name"] == "ready" for e in report["edges"]))
        previous = self.index(report)
        (self.repo.root / "pkg/waiting.py").unlink()
        removed = self.repo.commit()
        report = self.call(removed, "--previous", *previous, code=4)
        self.assertFalse(any(e["source"]["path"] == "pkg/waiting.py" for e in report["edges"]))
        self.assertTrue(any(e["source"]["path"] == "pkg/waiting.py" for e in report["historical_edges"]))

    def test_rebound_function_is_not_a_unique_call_and_shared_resource_is_candidate_scope(self):
        previous = self.index(self.call(self.base, code=4))
        self.repo.put("pkg/core.py", b"def calculate():\n    return 2\ncalculate = print\n")
        self.repo.put("settings.json", b"{}\n")
        current = self.repo.commit()
        report = self.call(current, "--previous", *previous, code=4)
        self.assertFalse(any(e["kind"] == "call" and e["target"]["name"] == "calculate" for e in report["edges"]))
        self.assertEqual(report["coverage"]["shared_resources"], "changed_unexamined")
        candidate = next(row for row in report["review_worklist"] if row["path"] == "pkg/unrelated.py")
        self.assertIn("candidate_scope_unconfirmed", candidate["reasons"])
        self.assertNotIn("pkg/unrelated.py", report["relevant_paths"])

    def test_actual_size_is_reported_and_byte_cap_is_explicit(self):
        report = self.call(self.base, code=4)
        index, _ = self.index(report)
        self.assertEqual(report["index_bytes"], len(index.read_bytes()))
        self.assertEqual(report["output_bytes"], len(json.dumps(report, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")) + 1)
        with patch("project_controller.dependency_map._MAX_BYTES", 128):
            failure = self.call(self.base, code=4)
        self.assertEqual(failure["reason"], "resource_limit")
        self.assertIsNone(failure["index_sha256"])

    def test_default_summary_points_to_exact_full_immutable_report(self):
        rc, output, error = run_cli("dependency-map", "--repository", self.repo.root, "--state-dir", self.state,
                                    "--commit", self.base, "--focus", "pkg/core.py")
        self.assertEqual((rc, error), (4, ""))
        summary = json.loads(output)
        self.assertNotIn("edges", summary)
        self.assertNotIn("functions", summary)
        self.assertEqual(summary["scope"]["relevant_paths"], 3)
        path = self.state / summary["report_file"]
        raw = path.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), summary["report_sha256"])
        self.assertEqual(len(raw), summary["report_bytes"])
        self.assertEqual(json.loads(raw)["output_bytes"], len(raw))
        full = self.call(self.base, "--focus", "pkg/core.py", code=4)
        self.assertEqual(json.loads(raw), full)
        self.assertEqual(path.read_bytes(), raw)

    def test_fixture_local_git_ancestor_refuses_storage(self):
        marker = self.root / ".git"
        marker.write_bytes(b"not a clean boundary\n")
        report = self.call(self.base, code=4)
        self.assertIsNone(report["index_sha256"])
        self.assertEqual(list(self.state.iterdir()), [])

    def test_namespace_parent_missing_keeps_known_child_as_candidate(self):
        self.repo.put("pkg/use.py", b"from pkg import core\ndef wrapper():\n    return core.calculate()\n")
        self.assertFalse((self.repo.root / "pkg/__init__.py").exists())
        revision = self.repo.commit()
        report = self.call(revision, "--focus", "pkg/core.py", code=4)
        candidates = [e for e in report["candidate_edges"] if e["source"]["path"] == "pkg/use.py"]
        self.assertEqual([(e["target"]["path"], e["span"], e["evidence"]) for e in candidates],
                         [("pkg/core.py", [1, 1], "unconfirmed_lexical_candidate")])
        self.assertFalse(any(e["source"]["path"] == "pkg/use.py" and e["target"]["path"] == "pkg/core.py" for e in report["edges"]))
        self.assertIn("pkg/use.py", report["affected_paths"])
        self.assertIn("pkg/use.py", {row["path"] for row in report["review_worklist"]})
        # An ambiguous parent must retain the child possibility as well.
        self.repo.put("pkg.py", b"pass\n")
        self.repo.put("pkg/__init__.py", b"pass\n")
        ambiguous = self.call(self.repo.commit(), "--focus", "pkg/core.py", code=4)
        self.assertTrue(any(e["source"]["path"] == "pkg/use.py" and e["target"]["path"] == "pkg/core.py" for e in ambiguous["candidate_edges"]))
        self.assertFalse(any(e["source"]["path"] == "pkg/use.py" and e["target"]["path"] == "pkg/core.py" for e in ambiguous["edges"]))

    def test_imported_module_member_store_and_del_suppress_only_unconfirmed_calls(self):
        prefix = b"import pkg.core as core\ndef replacement():\n    return 2\n"
        suffix = b"def wrapper():\n    return core.calculate()\n"
        self.repo.put("pkg/use.py", prefix + suffix)
        positive = self.call(self.repo.commit(), "--focus", "pkg/core.py", code=4)
        self.assertTrue(any(e["kind"] == "call" and e["source"]["name"] == "wrapper" and e["target"]["name"] == "calculate" for e in positive["edges"]))
        for statement in (b"core.calculate = replacement\n", b"del core.calculate\n"):
            with self.subTest(statement=statement):
                self.repo.put("pkg/use.py", prefix + statement + suffix)
                report = self.call(self.repo.commit(), "--focus", "pkg/core.py", code=4)
                self.assertFalse(any(e["kind"] == "call" and e["source"]["name"] == "wrapper" and e["target"]["name"] == "calculate" for e in report["edges"]))
                self.assertTrue(any(e["kind"] == "import" and e["source"]["path"] == "pkg/use.py" and e["target"]["path"] == "pkg/core.py" for e in report["edges"]))
                reasons = next(row["reasons"] for row in report["review_worklist"] if row["path"] == "pkg/use.py")
                self.assertIn("lexical_call_unresolved", reasons)
        # Equivalent aliases of the same imported module share the uncertainty.
        self.repo.put("pkg/use.py", prefix + b"import pkg.core as another\ncore.calculate = replacement\n"
                      b"def wrapper():\n    return another.calculate()\n")
        aliases = self.call(self.repo.commit(), "--focus", "pkg/core.py", code=4)
        self.assertFalse(any(e["kind"] == "call" and e["source"]["name"] == "wrapper" and e["target"]["name"] == "calculate" for e in aliases["edges"]))

    def test_from_import_after_module_member_mutation_is_unconfirmed(self):
        prefix = b"import pkg.core as core\ndef replacement():\n    return 2\n"
        suffix = b"from pkg.core import calculate as calc\ndef wrapper():\n    return calc()\n"
        self.repo.put("pkg/use.py", prefix + suffix)
        positive = self.call(self.repo.commit(), "--focus", "pkg/core.py", code=4)
        self.assertTrue(any(e["kind"] == "call" and e["source"]["name"] == "wrapper" and e["target"]["name"] == "calculate" for e in positive["edges"]))
        for statement in (b"core.calculate = replacement\n", b"del core.calculate\n"):
            with self.subTest(statement=statement):
                self.repo.put("pkg/use.py", prefix + statement + suffix)
                report = self.call(self.repo.commit(), "--focus", "pkg/core.py", code=4)
                self.assertFalse(any(e["kind"] == "call" and e["source"]["name"] == "wrapper" and e["target"]["name"] == "calculate" for e in report["edges"]))
                self.assertTrue(any(e["kind"] == "import" and e["source"]["path"] == "pkg/use.py" and e["target"]["path"] == "pkg/core.py" for e in report["edges"]))
                reasons = next(row["reasons"] for row in report["review_worklist"] if row["path"] == "pkg/use.py")
                self.assertIn("lexical_call_unresolved", reasons)

    def test_legacy_analyzer_profile_is_not_reused(self):
        current = self.call(self.base, code=4)
        index, _ = self.index(current)
        for version in ("v1", "v2"):
            with self.subTest(version=version):
                old = json.loads(index.read_bytes())
                self.assertIn("lexical-v3-", old["analyzer"])
                old["analyzer"] = old["analyzer"].replace("lexical-v3-", f"lexical-{version}-")
                data = canonical(old)
                pin = hashlib.sha256(data).hexdigest()
                path = self.state / f"dependency-map-{pin}.json"
                path.write_bytes(data)
                if path.stat().st_mode & 0o077:
                    path.chmod(0o600)
                before = set(self.state.iterdir())
                report = self.call(self.base, "--previous", path, pin, code=4)
                self.assertIsNone(report["index_sha256"])
                self.assertEqual(set(self.state.iterdir()), before)
                self.assertEqual(path.read_bytes(), data)

    def test_binding_pins_and_limits_are_fail_closed(self):
        previous = self.index(self.call(self.base, code=4))
        files = set(self.state.iterdir())
        report = self.call(self.base, "--previous", previous[0], "0" * 64, code=4)
        self.assertIsNone(report["index_sha256"])
        another = git_fixture.DiffCoverageTests()
        another.setUp()
        self.addCleanup(another.doCleanups)
        another.put("other.py", b"def other(): pass\n")
        self.assertIsNone(self.call(another.commit(), "--previous", *previous, repo=another.root, code=4)["index_sha256"])
        self.assertEqual(set(self.state.iterdir()), files)
        with patch("project_controller.dependency_map._MAX_FILES", 2):
            limited = self.call(self.base, code=4)
        self.assertGreater(limited["coverage"]["omitted"], 0)
        self.assertEqual(limited["coverage"]["semantic"], "not_evaluated")
