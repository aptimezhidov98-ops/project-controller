"""Opt-in per-file token budget, isolated analyzer identities and existing bounds."""

import hashlib
import json
import unittest
from unittest.mock import patch

import test_dependency_map as maps
import test_diff_coverage as git_fixture
from test_plan_local import run_cli

from project_controller import dependency_graph, dependency_map
from project_controller.dependency_metadata import canonical, safe_path
from project_controller.git_change_inventory import InventoryError, LocalGit
from project_controller.python_imports import _within_limits


def boundary_source(tokens):
    # The 17 lexical tokens below are a real imported function and call.
    # Each preceding expression contributes exactly one nonignored token.
    return b"0\n" * (tokens - 17) + b"from pkg.core import calculate as calc\ndef wrapper():\n    return calc()\n"


@unittest.skipUnless(git_fixture.GIT, "Git is required for pinned dependency profiles")
class DependencyProfileTests(unittest.TestCase):
    def setUp(self):
        fixture = maps.DependencyMapTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.repo = fixture.repo
        self.state = fixture.state

    def _index(self, report):
        return json.loads(self.fixture.index(report)[0].read_bytes())

    def _report_file(self, report):
        data = canonical(report)
        pin = hashlib.sha256(data).hexdigest()
        path = self.state / f"dependency-report-{pin}.json"
        self.assertEqual(path.read_bytes(), data)
        return path, pin

    def _links(self, report, path, symbol, *, code=4):
        file, pin = self._report_file(report)
        rc, output, error = run_cli("dependency-links", "--repository", self.repo.root, "--state-dir", self.state,
                                    "--tree", report["tree"], "--report", file, pin, "--path", path, "--symbol", symbol)
        self.assertEqual((rc, error), (code, ""), output)
        self.assertLessEqual(len(output.replace("\n", "\r\n").encode("utf-8")), 4096)
        return json.loads(output)

    def _repin(self, report, index):
        data = canonical(index)
        pin = hashlib.sha256(data).hexdigest()
        path = self.state / f"dependency-map-{pin}.json"
        path.write_bytes(data)
        path.chmod(0o600)
        raw = dependency_map._artifact_bytes(report, data)
        pin = hashlib.sha256(raw).hexdigest()
        path = self.state / f"dependency-report-{pin}.json"
        path.write_bytes(raw)
        path.chmod(0o600)
        return report

    def test_exact_token_thresholds_meaningful_calls_and_old_bounds(self):
        for tokens in (4096, 4097, 6144, 6145):
            source = boundary_source(tokens)
            self.assertTrue(_within_limits(source.decode(), tokens))
            self.assertFalse(_within_limits(source.decode(), tokens-1))
            self.repo.put(f"pkg/at{tokens}.py", source)
        self.repo.put("pkg/deep.py", b"x = " + b"("*65 + b"0" + b")"*65 + b"\n")
        self.repo.put("pkg/fstring.py", b"x = f'" + b"a"*1025 + b"'\n")
        self.repo.put("pkg/encoding.py", b"# coding: latin-1\nx = 1\n")
        self.repo.put("pkg/oversize.py", b"#" + b"x"*65536)
        self.repo.put("pkg/defs.py", b"".join(f"def n{i}():\n    pass\n".encode() for i in range(65)))
        self.repo.put("pkg/facts.py", b"import pkg.core\n" * 129)
        revision = self.repo.commit()
        compact = self.fixture.call(revision, code=4)
        explicit = self.fixture.call(revision, "--profile", "compact", code=4)
        self.assertEqual(explicit, compact)
        self.assertEqual(self._report_file(explicit), self._report_file(compact))
        self.assertEqual(self.fixture.index(explicit), self.fixture.index(compact))
        broad = self.fixture.call(revision, "--profile", "broad", code=4)
        self.assertIn("-t4096-", compact["analyzer"])
        self.assertEqual(broad["analyzer"], compact["analyzer"].replace("-t4096-", "-t6144-"))
        for report, accepted in ((compact, {4096}), (broad, {4096, 4097, 6144})):
            files = {row["path"]: row for row in self._index(report)["files"]}
            for tokens in (4096, 4097, 6144, 6145):
                path = f"pkg/at{tokens}.py"
                row = files[path]
                with self.subTest(analyzer=report["analyzer"], tokens=tokens):
                    if tokens in accepted:
                        self.assertEqual(row["status"], "parsed")
                        self.assertEqual(row["functions"], [["wrapper", tokens-15, tokens-14, False]])
                        self.assertTrue(any(edge["source"]["path"] == path and edge["kind"] == "call" and edge["target"]["name"] == "calculate" for edge in report["edges"]))
                    else:
                        self.assertEqual(row["status"], "unparsed")
                        self.assertEqual(row["issues"], ["source_too_complex"])
                        self.assertEqual(row["functions"], [])
            self.assertEqual(files["pkg/deep.py"]["issues"], ["source_too_complex"])
            self.assertEqual(files["pkg/fstring.py"]["issues"], ["source_too_complex"])
            self.assertEqual(files["pkg/encoding.py"]["issues"], ["unsupported_source"])
            self.assertEqual(files["pkg/malformed.py"]["issues"], ["unparseable_source"])
            self.assertEqual(files["pkg/oversize.py"]["status"], "unreadable")
            self.assertIn("function_limit", files["pkg/defs.py"]["issues"])
            self.assertEqual(files["pkg/defs.py"]["functions"], [])
            self.assertIn("fact_limit", files["pkg/facts.py"]["issues"])
            self.assertEqual(len(files["pkg/facts.py"]["imports"]), 128)
            self.assertEqual(report["coverage"]["file_limit"], 512)
            self.assertEqual(report["coverage"]["source_limit_bytes"], 65536)
        def core(report):
            return next(row for row in report["functions"] if row["path"] == "pkg/core.py")
        self.assertNotEqual(core(compact)["id"], core(broad)["id"])
        self.assertEqual(core(compact)["span"], core(broad)["span"])

    def _response(self, report, name):
        functions = {row["name"]: row for row in report["functions"]}
        source, target = functions["wrapper"], functions["calculate"]
        value = {"schema_version": 1, "kind": "dependency_suggestions_v1", "analyzer": report["analyzer"],
                 "commit": report["commit"], "tree": report["tree"], "suggestions": [
                    {"source": source["id"], "target": target["id"], "evidence": "mock_semantic_review",
                     "source_span": source["span"], "target_span": target["span"]}]}
        path = self.state / name
        path.write_bytes(canonical(value))
        path.chmod(0o600)
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def test_profile_cross_pins_fail_before_source_reads_same_profile_reuses(self):
        compact = self.fixture.call(self.fixture.base, code=4)
        broad = self.fixture.call(self.fixture.base, "--profile", "broad", code=4)
        compact_response = self._response(compact, "compact-review.json")
        broad_response = self._response(broad, "broad-review.json")
        before = {path.name: path.read_bytes() for path in self.state.iterdir()}
        with (patch.object(LocalGit, "blobs", side_effect=AssertionError("cross-profile source read")),
              patch.object(LocalGit, "blob", side_effect=AssertionError("cross-profile individual read")),
              patch.object(dependency_map, "_publish", side_effect=AssertionError("cross-profile publication"))):
            for flags, old, suggestion in ((["--profile", "broad"], compact, compact_response), ([], broad, broad_response)):
                for option, pair in (("--previous", self.fixture.index(old)), ("--suggestions", suggestion)):
                    with self.subTest(flags=flags, option=option):
                        failure = self.fixture.call(self.fixture.base, *flags, option, *pair, code=4)
                        self.assertIsNone(failure["index_sha256"])
        self.assertEqual({path.name: path.read_bytes() for path in self.state.iterdir()}, before)
        suggested = self.fixture.call(self.fixture.base, "--profile", "broad", "--previous", *self.fixture.index(broad),
                                      "--suggestions", *broad_response, code=4)
        self.assertEqual(suggested["suggestions"][0]["status"], "suggested")
        self.assertEqual(suggested["metrics"]["reused"], 5)
        self.repo.put("pkg/core.py", b"def calculate():\n    return 17\n")
        changed = self.repo.commit()
        incremental = self.fixture.call(changed, "--profile", "broad", "--previous", *self.fixture.index(suggested), code=4)
        fresh = self.fixture.call(changed, "--profile", "broad", code=4)
        self.assertEqual(incremental["analyzer"], broad["analyzer"])
        self.assertEqual(incremental["graph_sha256"], fresh["graph_sha256"])
        self.assertEqual(incremental["metrics"]["reused"], 4)
        self.assertEqual(incremental["suggestions"][0]["status"], "stale")
        self.assertEqual(incremental["base_commit"], self.fixture.base)
        self.assertTrue(incremental["historical_edges"])

    def test_links_broad_current_historical_and_exact_runtime_companion_no_rebuild(self):
        revision = self.fixture.base
        compact = self.fixture.call(revision, code=4)
        broad = self.fixture.call(revision, "--profile", "broad", code=4)
        self.repo.put("pkg/use.py", boundary_source(4097))
        changed = self.repo.commit()
        current = self.fixture.call(changed, "--profile", "broad", "--previous", *self.fixture.index(broad), code=4)
        with (patch.object(LocalGit, "blob", side_effect=AssertionError("source read")),
              patch.object(LocalGit, "blobs", side_effect=AssertionError("source batch read")),
              patch.object(dependency_graph, "resolve", side_effect=AssertionError("graph rebuild")),
              patch.object(dependency_map, "resolve", side_effect=AssertionError("graph rebuild")),
              patch.object(dependency_map, "_publish", side_effect=AssertionError("query publication"))):
            value = self._links(current, "pkg/use.py", "wrapper")
            self.assertEqual(value["analyzer"], broad["analyzer"])
            self.assertEqual(value["source_status"], "parsed")
            self.assertEqual(value["definition"]["id"], next(row["id"] for row in current["functions"] if row["path"] == "pkg/use.py"))
            self.assertGreater(value["counts"]["historical"]["total"], 0)
            self.assertGreater(value["counts"]["lexical"]["total"], 0)
            index = self._index(current)
            unknown = json.loads(canonical(current))
            unknown["analyzer"] += "-other-runtime"
            self.assertEqual(self._links(self._repin(unknown, index), "pkg/use.py", "wrapper")["status"], "recheck")
            wrong_index = json.loads(canonical(index))
            wrong_index["analyzer"] = compact["analyzer"]
            self.assertEqual(self._links(self._repin(json.loads(canonical(current)), wrong_index), "pkg/use.py", "wrapper")["status"], "recheck")
            wrong_index["analyzer"] = broad["analyzer"] + "-other-runtime"
            self.assertEqual(self._links(self._repin(json.loads(canonical(current)), wrong_index), "pkg/use.py", "wrapper")["status"], "recheck")
            # Current and historical nodes must both use the same exact analyzer ID.
            wrong_history = json.loads(canonical(current))
            old = wrong_history["historical_edges"][0]["source"]
            old["id"] = hashlib.sha256(canonical([compact["analyzer"], old["path"], old["blob"], old["name"], old["span"]])).hexdigest()
            self.assertEqual(self._links(self._repin(wrong_history, index), "pkg/use.py", "wrapper")["status"], "recheck")

    def test_broad_keeps_first_512_sorted_paths_and_no_outside_cap_read(self):
        for i in range(513):
            self.repo.put(f"cap/entry_{i:04}.py", f"def value():\n    return {i}\n".encode())
        revision = self.repo.commit()
        git = LocalGit(str(self.repo.root))
        listing = sorted((entry for entry in git.python_files(git.tree(revision)) if safe_path(entry.path)), key=lambda row: row.path)
        actual = LocalGit.blobs
        calls = []
        def read(repo, oids, limit):
            calls.append(oids)
            return actual(repo, oids, limit)
        with patch.object(LocalGit, "blobs", autospec=True, side_effect=read):
            report = self.fixture.call(revision, "--profile", "broad", code=4)
        self.assertEqual(report["coverage"]["file_limit"], 512)
        self.assertEqual(report["coverage"]["omitted"], len(listing)-512)
        self.assertEqual([row["path"] for row in self._index(report)["files"]], [entry.path for entry in listing[:512]])
        self.assertTrue(all(0 < len(group) <= 48 for group in calls))
        self.assertEqual([oid for group in calls for oid in group], [entry.blob for entry in listing[:512]])
        self.assertNotIn(listing[512].blob, [oid for group in calls for oid in group])

    def test_broad_deadline_group_failure_and_invalid_profile_are_not_publication(self):
        actual = LocalGit.blobs
        def expire(repo, oids, limit):
            value = actual(repo, oids, limit)
            repo.deadline = 0
            return value
        with patch.object(dependency_map, "_bind", side_effect=AssertionError("invalid profile I/O")):
            for flags in (("--profile", "other"), ("--profile", "compact", "--profile", "broad")):
                rc, _, _ = run_cli("dependency-map", "--repository", self.repo.root, "--state-dir", self.state,
                                   "--commit", self.fixture.base, *flags)
                self.assertEqual(rc, 2)
        for failure in (InventoryError("batch unavailable"), expire):
            with (patch.object(LocalGit, "blobs", autospec=True, side_effect=failure),
                  patch.object(dependency_map, "_publish", side_effect=AssertionError("unconfirmed map publication"))):
                result = self.fixture.call(self.fixture.base, "--profile", "broad", code=4)
            self.assertIsNone(result["index_sha256"])
            self.assertEqual(list(self.state.iterdir()), [])
