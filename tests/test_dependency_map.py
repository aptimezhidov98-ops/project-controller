"""One offline, immutable dependency snapshot, not runtime or acceptance evidence."""

import hashlib
import json
import tempfile
import unittest
from functools import cached_property
from pathlib import Path
from unittest.mock import patch

import test_diff_coverage as git_fixture
from test_plan_local import run_cli

from project_controller import dependency_map, lesson_git_scope
from project_controller.git_change_inventory import LocalGit
from project_controller.task_plan import is_input_revision


def observed_listing(entries, limit=512):
    from project_controller.dependency_listing import MapListing
    result = MapListing()
    for entry in sorted(entries, key=lambda row: row.path):
        result.observe(entry.path, entry.blob, limit)
    return result


def canonical(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


class LazyDependencyMapFixture:
    """Only tests using a real map get its private state and Git repository."""

    @cached_property
    def fixture(self):
        # If a test catches a setup failure, a different property must not
        # silently create another partially initialized fixture.
        if getattr(self, "_dependency_fixture_attempted", False):
            raise RuntimeError("Dependency map fixture setup already attempted.")
        self._dependency_fixture_attempted = True
        self.addCleanup(self.__dict__.pop, "_dependency_fixture_attempted", None)
        fixture = DependencyMapTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(self.__dict__.pop, "fixture", None)
        return fixture

    @property
    def repo(self):
        return self.fixture.repo

    @property
    def state(self):
        return self.fixture.state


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
        self.repo = git_fixture.new_diff_repository(self)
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
        self._unconfirmed_reports = []

    def call(self, revision, *extra, code=None, repo=None, state=None):
        observe = dependency_map._observe
        category = None
        def observed(args):
            nonlocal category
            try:
                return observe(args)
            except dependency_map._ERRORS as error:
                # The CLI intentionally redacts exceptions. Keep a safe,
                # fixture-local category without exposing paths or payloads.
                category = type(error).__name__
                if type(error) is ValueError and error.args == ("Private state intersects a possible Git boundary.",):
                    category = "state_git_boundary"
                raise
        with patch.object(dependency_map, "_observe", new=observed):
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
        if category is not None:
            self._unconfirmed_reports.append((report, category))
        return report

    def index(self, report):
        pin = report["index_sha256"]
        if not is_input_revision(pin):
            category = next((label for failed, label in self._unconfirmed_reports if failed is report), "unavailable")
            reason = report.get("reason")
            if reason not in ("resource_limit", "index_or_observation_unconfirmed"):
                reason = "unavailable"
            self.fail(f"Dependency index not confirmed: reason={reason} category={category}")
        path = self.state / f"dependency-map-{pin}.json"
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), pin)
        return path, pin

    def test_missing_index_reports_actual_refusal_before_read_and_preserves_prior_artifacts(self):
        from time import monotonic

        first = self.call(self.base, code=4)
        self.index(first)
        before = {p.name: p.read_bytes() for p in self.state.iterdir()}
        with patch.object(dependency_map, "monotonic", lambda: monotonic() + 26):
            timeout = self.call(self.base, code=4)
        marker = self.root / "objects"
        marker.mkdir()
        try:
            blocked = self.call(self.base, code=4)
        finally:
            marker.rmdir()
        for report, reason, category in (
            (timeout, "resource_limit", "StepExpired"),
            (blocked, "index_or_observation_unconfirmed", "state_git_boundary"),
        ):
            with self.subTest(reason=reason):
                self.assertIsNone(report["index_sha256"])
                with (patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected index read")),
                      self.assertRaises(AssertionError) as caught):
                    self.index(report)
                self.assertIn("reason=" + reason, str(caught.exception))
                self.assertIn("category=" + category, str(caught.exception))
                self.assertNotIn(str(self.root), str(caught.exception))
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.state.iterdir()})

    def test_large_historical_tree_publishes_and_reopens_only_after_verified_listing(self):
        import subprocess

        oid = self.repo.git("rev-parse", self.base + ":pkg/core.py")
        prefix = ("100644 blob " + oid + "\t").encode()
        raw = b"".join(prefix + f"file{i:05}.txt\0".encode() for i in range(4500)) + prefix + b"ok.py\0"
        tree = subprocess.check_output((git_fixture.GIT, "mktree", "-z"), cwd=self.repo.root, input=raw).decode().strip()
        historical = self.repo.git("commit-tree", tree, "-m", "other pinned tree")
        first = self.call(historical, code=0)
        index, pin = self.index(first)
        self.assertEqual(first["coverage"]["total"], 1)
        self.assertEqual(first["metrics"]["parse_attempts"], 1)
        cached = self.call(historical, "--previous", index, pin, code=0)
        self.assertEqual(cached["graph_sha256"], first["graph_sha256"])
        self.assertEqual((cached["metrics"]["reused"], cached["metrics"]["read"]), (1, 0))

        before = {p.name: p.read_bytes() for p in self.state.iterdir()}
        from io import BytesIO
        def incomplete(repo, tree, consume):
            return consume(BytesIO(prefix + b"ok.py\0" + prefix + b"z.txt"))
        with (patch.object(LocalGit, "read_map_tree", new=incomplete),
              patch.object(LocalGit, "blobs", side_effect=AssertionError("premature blob read"))):
            failed = self.call(historical, code=4)
        self.assertIsNone(failed["index_sha256"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.state.iterdir()})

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
        actual = LocalGit.blobs
        reads = []
        def read(repo, oids, limit):
            reads.extend(oids)
            return actual(repo, oids, limit)
        with (patch.object(LocalGit, "blobs", autospec=True, side_effect=read),
              patch.object(LocalGit, "blob", side_effect=AssertionError("individual blob read"))):
            incremental = self.call(current, "--previous", *previous, code=4)
        self.assertEqual(incremental["metrics"]["reused"], 4)  # malformed/dynamic metadata may be reusable; failures not read as proof.
        self.assertEqual(incremental["metrics"]["read"], 2)
        self.assertEqual(len(reads), 2)
        self.assertEqual(set(reads), {self.repo.git("rev-parse", current + ":pkg/core.py"),
                                      self.repo.git("rev-parse", current + ":pkg/malformed.py")})
        self.assertEqual(sum(row["source"] == "pinned_metadata_not_reread" for row in incremental["source_observations"]), 4)
        rebuilt = self.call(current, code=4)
        self.assertEqual(incremental["graph_sha256"], rebuilt["graph_sha256"])
        self.assertEqual(incremental["relevant_paths"], ["pkg/core.py", "pkg/use.py", "tests/test_use.py"])
        self.assertEqual(incremental["changes"], [{"path": "pkg/core.py", "status": "modified"}])

    def _many_paths(self):
        for number in range(49):
            self.repo.put(f"pkg/many_{number:02}.py", f"def value():\n    return {number}\n".encode())
        return self.repo.commit()

    def test_lazy_batch_windows_and_real_slot_parity_with_individual_read(self):
        from project_controller import dependency_map
        from project_controller.quality_report import MAX_SOURCE_BYTES
        self.repo.git("config", "gc.auto", "0")  # fixture objects remain loose
        self._many_paths()
        duplicate = b"from .core import calculate\n"
        self.repo.put("pkg/a/use.py", duplicate)
        self.repo.put("pkg/b/use.py", duplicate)
        self.repo.put("pkg/empty.py", b"")
        self.repo.put("pkg/oversized.py", b"#" + b"x" * MAX_SOURCE_BYTES)
        self.repo.put("pkg/missing.py", b"# unique absent blob\n")
        self.repo.put("link-target.txt", b"qa non-regular entry target")
        revision = self.repo.commit()
        missing = self.repo.git("rev-parse", revision + ":pkg/missing.py")
        link = self.repo.git("rev-parse", revision + ":link-target.txt")
        self.repo.git("update-index", "--add", "--cacheinfo", f"120000,{link},pkg/link.py")
        self.repo.git("commit", "--no-gpg-sign", "-qm", "pinned nonregular entry")
        revision = self.repo.git("rev-parse", "HEAD")
        missing_blob = self.repo.root / ".git" / "objects" / missing[:2] / missing[2:]
        missing_blob.chmod(0o600)  # writable on Windows; only this synthetic object
        missing_blob.unlink()
        filtered = self.repo.git("rev-parse", revision + ":secrets/private.py")
        same = self.repo.git("rev-parse", revision + ":pkg/a/use.py")
        actual = LocalGit.blobs
        groups = []
        def batch(repo, oids, limit):
            groups.append(oids)
            return actual(repo, oids, limit)
        with (patch.object(LocalGit, "blobs", autospec=True, side_effect=batch),
              patch.object(LocalGit, "blob", side_effect=AssertionError("individual blob read"))):
            result = self.call(revision, code=4)
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(0 < len(group) <= 48 for group in groups))
        flat = [oid for group in groups for oid in group]
        self.assertNotIn(link, flat)
        self.assertNotIn(filtered, flat)
        self.assertEqual(flat.count(same), 1)
        index_path, _ = self.index(result)
        files = {row["path"]: row for row in json.loads(index_path.read_bytes())["files"]}
        self.assertEqual(files["pkg/empty.py"]["status"], "parsed")
        self.assertEqual(files["pkg/missing.py"]["status"], "unreadable")
        self.assertEqual(files["pkg/oversized.py"]["status"], "unreadable")
        self.assertEqual(files["pkg/link.py"]["status"], "unsupported")
        self.assertEqual(files["pkg/malformed.py"]["status"], "unparsed")
        self.assertEqual(files["pkg/a/use.py"]["blob"], files["pkg/b/use.py"]["blob"])
        self.assertEqual(files["pkg/a/use.py"]["imports"][0][0], "pkg.a.core")
        self.assertEqual(files["pkg/b/use.py"]["imports"][0][0], "pkg.b.core")
        self.assertEqual(result["metrics"]["read"], len(files) - 1)  # path count, not Git request count
        def individual(repo, oids, limit):
            data = {}
            for oid in oids:
                try:
                    data[oid] = repo.blob(oid, limit)
                except dependency_map._ERRORS:
                    data[oid] = None
            return data
        # Same exact project/tree/binding and two read strategies, no metric or byte drift.
        original_bytes = index_path.read_bytes()
        with patch.object(LocalGit, "blobs", autospec=True, side_effect=individual):
            other = self.call(revision, code=4)
        self.assertEqual(other, result)
        self.assertEqual(self.index(other)[0].read_bytes(), original_bytes)

    def test_cached_group_no_read_and_invalid_batch_slots_are_not_parsed(self):
        from project_controller import dependency_map
        from project_controller.git_change_inventory import TreePythonFile
        from project_controller.quality_report import MAX_SOURCE_BYTES
        for name in ("pkg/malformed.py", "pkg/dynamic.py", "secrets/private.py"):
            (self.repo.root / name).unlink()
        revision = self.repo.commit()
        initial = self.call(revision, code=0)
        with patch.object(LocalGit, "blobs", side_effect=AssertionError("cached group read")):
            reused = self.call(revision, "--previous", *self.index(initial), code=0)
        self.assertEqual(reused["metrics"]["read"], 0)
        self.assertEqual(reused["metrics"]["parsed"], 0)
        self.assertEqual(reused["metrics"]["reused"], 4)
        # Simulate the shared batch reader's known individual None slot (missing,
        # nonblob or oversized) and unexpected bytes after a valid header.
        from project_controller.git_change_inventory import git_blob_digest
        empty = git_blob_digest(b"").hex()
        absent, wrong_kind, wrong_digest, too_large = "1"*40, "2"*40, "3"*40, "4"*40
        entries = [TreePythonFile(f"pkg/{name}.py", oid) for name, oid in (
            ("empty", empty), ("absent", absent), ("nonblob", wrong_kind), ("wrong", wrong_digest), ("oversized", too_large))]
        repository = LocalGit(str(self.repo.root))
        with (patch.object(dependency_map, "_map_listing", return_value=observed_listing(entries)),
              patch.object(repository, "blobs", return_value={empty: b"", absent: None, wrong_kind: None,
                                                                wrong_digest: b"bad bytes", too_large: b"x" * (MAX_SOURCE_BYTES+1)}) as batch,
              patch.object(repository, "blob", side_effect=AssertionError("unexpected fallback"))):
            files, counts, metrics = dependency_map._scan(repository, initial["tree"], None)
        batch.assert_called_once()
        self.assertEqual({row["path"]: row["status"] for row in files}, {
            "pkg/empty.py": "parsed", "pkg/absent.py": "unreadable", "pkg/nonblob.py": "unreadable",
            "pkg/wrong.py": "unreadable", "pkg/oversized.py": "unreadable"})
        self.assertEqual(metrics["read"], 5)
        self.assertEqual(metrics["parse_attempts"], 1)
        self.assertEqual(counts["omitted"], 0)

    def test_selected_window_cap_preserves_all_listing_module_ambiguity(self):
        from project_controller import dependency_map
        from project_controller.git_change_inventory import (
            TreePythonFile,
            git_blob_digest,
        )
        data = b"def value():\n    return 1\n"
        oid = git_blob_digest(data).hex()
        omitted, filtered = "1"*40, "2"*40
        repository = LocalGit(str(self.repo.root))
        listing = [TreePythonFile("secrets/private.py", filtered), TreePythonFile("pkg/core/__init__.py", omitted),
                   TreePythonFile("pkg/core.py", oid)]
        with (patch.object(dependency_map, "_map_listing", return_value=observed_listing(listing, 1)),
              patch.object(repository, "blobs", return_value={oid: data}) as batch):
            files, counts, metrics = dependency_map._scan(repository, self.repo.git("rev-parse", self.base + "^{tree}"), None)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["path"], "pkg/core.py")
        self.assertFalse(files[0]["unique_module"])
        self.assertEqual(counts, {"total": 3, "filtered": 1, "omitted": 1})
        self.assertEqual(metrics["read"], 1)
        batch.assert_called_once_with((oid,), dependency_map.MAX_SOURCE_BYTES)

    def test_group_failure_and_deadline_do_not_publish_or_fallback(self):
        from project_controller import dependency_map
        from project_controller.git_change_inventory import InventoryError
        revision = self._many_paths()
        existing = self.call(self.base, code=4)
        before = {path.name: path.read_bytes() for path in self.state.iterdir()}
        actual = LocalGit.blobs
        calls = []
        def fail_second(repo, oids, limit):
            calls.append(oids)
            if len(calls) == 2:
                raise InventoryError("Batch framing unavailable.")
            return actual(repo, oids, limit)
        with (patch.object(LocalGit, "blobs", autospec=True, side_effect=fail_second),
              patch.object(LocalGit, "blob", side_effect=AssertionError("unexpected fallback"))):
            failure = self.call(revision, code=4)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(failure["index_sha256"])
        self.assertEqual({path.name: path.read_bytes() for path in self.state.iterdir()}, before)
        self.index(existing)
        def expire(repo, oids, limit):
            found = actual(repo, oids, limit)
            repo.deadline = 0
            return found
        with (patch.object(LocalGit, "blobs", autospec=True, side_effect=expire),
              patch.object(dependency_map, "_publish", side_effect=AssertionError("expired scan publication"))):
            failure = self.call(revision, code=4)
        self.assertIsNone(failure["index_sha256"])
        self.assertEqual({path.name: path.read_bytes() for path in self.state.iterdir()}, before)
        repository = LocalGit(str(self.repo.root))
        tree = repository.tree(revision)
        with (patch.object(dependency_map, "_MAX_BYTES", 1),
              patch.object(repository, "blobs", wraps=repository.blobs) as batches):
            files, counts, _ = dependency_map._scan(repository, tree, None)
        self.assertEqual(files, [])
        self.assertGreater(counts["omitted"], 48)
        self.assertEqual(batches.call_count, 1)  # no later window after metadata cap

    def test_expiry_after_verified_temporary_write_stops_before_atomic_publication(self):
        from project_controller import dependency_map, project_plan_save
        actual_bind, actual_read = dependency_map._bind, project_plan_save.read_bound_file
        repositories = []
        def bind(*args):
            result = actual_bind(*args)
            repositories.append(result[1])
            return result
        def expire(*args, **kwargs):
            result = actual_read(*args, **kwargs)
            repositories[-1].deadline = 0
            return result
        with (patch.object(dependency_map, "_bind", side_effect=bind),
              patch.object(project_plan_save, "read_bound_file", side_effect=expire),
              patch.object(project_plan_save, "_publish", wraps=project_plan_save._publish) as publication):
            failure = self.call(self.base, code=4)
        self.assertIsNone(failure["index_sha256"])
        publication.assert_not_called()
        self.assertEqual(list(self.state.iterdir()), [])
        # If time expires only while staging the report, the already published
        # immutable index is preserved; don't falsely report a confirmed pair.
        reads = []
        def expire_second(*args, **kwargs):
            result = actual_read(*args, **kwargs)
            reads.append(result)
            if len(reads) == 2:
                repositories[-1].deadline = 0
            return result
        with (patch.object(dependency_map, "_bind", side_effect=bind),
              patch.object(project_plan_save, "read_bound_file", side_effect=expire_second),
              patch.object(project_plan_save, "_publish", wraps=project_plan_save._publish) as publication):
            failure = self.call(self.base, code=4)
        self.assertIsNone(failure["index_sha256"])
        self.assertEqual(publication.call_count, 1)
        paths = list(self.state.iterdir())
        self.assertEqual(len(paths), 1)
        self.assertTrue(paths[0].name.startswith("dependency-map-"))
        self.assertEqual(paths[0].name, f"dependency-map-{hashlib.sha256(paths[0].read_bytes()).hexdigest()}.json")

    def test_prior_graph_is_resolved_once_and_invalid_prior_suggestion_still_refuses(self):
        from project_controller import dependency_map
        with patch.object(dependency_map, "resolve", wraps=dependency_map.resolve) as graph:
            first = self.call(self.base, code=4)
        self.assertEqual(graph.call_count, 1)
        previous = self.index(first)
        self.repo.put("pkg/core.py", b"def calculate():\n    return 17\n")
        current = self.repo.commit()
        with patch.object(dependency_map, "resolve", wraps=dependency_map.resolve) as graph:
            incremental = self.call(current, "--previous", *previous, code=4)
        self.assertEqual(graph.call_count, 2)
        self.assertEqual(incremental["graph_sha256"], self.call(current, code=4)["graph_sha256"])
        prior = json.loads(previous[0].read_bytes())
        prior["suggestions"] = [{"source": "1"*64, "target": "2"*64, "evidence": "mock_semantic_review",
                                  "source_span": [1, 1], "target_span": [1, 1], "source_path": "pkg/use.py",
                                  "target_path": "pkg/core.py", "status": "suggested", "response_sha256": "3"*64,
                                  "commit": prior["commit"], "tree": prior["tree"]}]
        data = dependency_map.canonical(prior)
        pin = hashlib.sha256(data).hexdigest()
        bad = self.state / f"dependency-map-{pin}.json"
        bad.write_bytes(data)
        bad.chmod(0o600)
        before = {path.name: path.read_bytes() for path in self.state.iterdir()}
        with (patch.object(dependency_map, "resolve", wraps=dependency_map.resolve) as graph,
              patch.object(LocalGit, "blobs", side_effect=AssertionError("invalid prior read"))):
            failure = self.call(current, "--previous", bad, pin, code=4)
        self.assertEqual(graph.call_count, 1)
        self.assertIsNone(failure["index_sha256"])
        self.assertEqual({path.name: path.read_bytes() for path in self.state.iterdir()}, before)
        # Even a stale suggestion still requires its original exact metadata shape.
        prior["suggestions"][0].update(status="stale", source_span=[0, 0])
        data = dependency_map.canonical(prior)
        pin = hashlib.sha256(data).hexdigest()
        bad = self.state / f"dependency-map-{pin}.json"
        bad.write_bytes(data)
        bad.chmod(0o600)
        with (patch.object(dependency_map, "resolve", side_effect=AssertionError("invalid stale shape graph")),
              patch.object(LocalGit, "blobs", side_effect=AssertionError("invalid stale shape read"))):
            self.assertIsNone(self.call(current, "--previous", bad, pin, code=4)["index_sha256"])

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
        for version in ("v1", "v2", "v3", "v4", "v5"):
            with self.subTest(version=version):
                old = json.loads(index.read_bytes())
                self.assertIn("lexical-v7-", old["analyzer"])
                old["analyzer"] = old["analyzer"].replace("lexical-v7-", f"lexical-{version}-")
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
