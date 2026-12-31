"""Opt-in per-file token budget, isolated analyzer identities and existing bounds."""

import hashlib
import json
import subprocess
import unittest
from unittest.mock import patch

import test_dependency_map as maps
import test_diff_coverage as git_fixture
from test_plan_local import run_cli

from project_controller import dependency_graph, dependency_map
from project_controller.dependency_metadata import (
    COMPACT_PROFILE,
    canonical,
    parse_file,
    profile_for_analyzer,
    safe_path,
    valid_file,
)
from project_controller.git_change_inventory import InventoryError, LocalGit
from project_controller.python_function_inventory import definition_locations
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
            self.assertNotIn("function_limit", files["pkg/defs.py"]["issues"])
            self.assertEqual(len(files["pkg/defs.py"]["functions"]), 65)
            self.assertNotIn("fact_limit", files["pkg/facts.py"]["issues"])
            self.assertEqual(len(files["pkg/facts.py"]["imports"]), 129)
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

    def _cap_revision(self):
        # Keep distinct blobs for the read-order assertions. Import one pack
        # without staging hundreds of individual files on the Windows runner.
        stream = bytearray(b"commit refs/heads/cap-fixture\n"
                           b"committer Fixture <fixture@example.test> 1000000000 +0000\n"
                           b"data 3\ncap\nfrom " + self.fixture.base.encode() + b"\n")
        for i in range(513):
            body = f"def value():\n    return {i}\n".encode()
            stream.extend(f"M 100644 inline cap/entry_{i:04}.py\ndata {len(body)}\n".encode())
            stream.extend(body)
        stream.extend(b"\ndone\n")
        subprocess.run((git_fixture.GIT, "fast-import", "--quiet", "--done"), cwd=self.repo.root,
                       input=bytes(stream), timeout=10, check=True)
        return self.repo.git("rev-parse", "refs/heads/cap-fixture")

    def test_broad_keeps_first_512_sorted_paths_and_no_outside_cap_read(self):
        revision = self._cap_revision()
        git = LocalGit(str(self.repo.root))
        listing = sorted((entry for entry in git.python_files(git.tree(revision)) if safe_path(entry.path)), key=lambda row: row.path)
        self.assertEqual([entry.path for entry in listing[:513]], [f"cap/entry_{i:04}.py" for i in range(513)])
        self.assertEqual(len({entry.blob for entry in listing[:513]}), 513)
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

    def test_map_definition_boundaries_and_legacy_locations(self):
        for count in (63, 64, 65, 128, 129):
            source = b"".join(f"def f{i:03}():\n    return {i}\n".encode() for i in range(count - 1))
            source += f"def zcaller():\n    return f{count-2:03}()\n".encode()
            self.repo.put(f"pkg/functions_{count}.py", source)
            old, issue = definition_locations(source, max_tokens=4096)
            self.assertEqual(len(old), min(64, count))
            self.assertEqual(issue, "function_limit" if count > 64 else None)
        revision = self.repo.commit()
        for flags in ([], ["--profile", "broad"]):
            report = self.fixture.call(revision, *flags, code=4)
            files = {f["path"]: f for f in self._index(report)["files"]}
            for count in (63, 64, 65, 128, 129):
                path = f"pkg/functions_{count}.py"
                row = files[path]
                with self.subTest(count=count, flags=flags):
                    expected = [f"f{i:03}" for i in range(count - 1)]
                    if count <= 128:
                        expected.append("zcaller")
                    self.assertEqual([f[0] for f in row["functions"]], expected)
                    self.assertEqual("function_limit" in row["issues"], count > 128)
                    calls = [e for e in report["edges"] if e["source"]["path"] == path and e["kind"] == "call"]
                    self.assertEqual(len(calls), int(count <= 128))
                    if calls:
                        self.assertEqual(calls[0]["source"]["name"], "zcaller")
                        self.assertEqual(calls[0]["target"]["name"], f"f{count-2:03}")
            omitted = self._links(report, "pkg/functions_129.py", "zcaller")
            self.assertIsNone(omitted.get("definition"))
            self.assertEqual(omitted["reason"], "definitions_incomplete")
            self.assertIn("function_limit", omitted["scope_reasons"])
            late = self._links(report, "pkg/functions_128.py", "zcaller")
            self.assertIsNotNone(late["definition"])
            self.assertEqual(late["counts"]["lexical"]["total"], 1)
            self.assertIn("lexical-v7-", report["analyzer"])
            incremental = self.fixture.call(revision, *flags, "--previous", *self.fixture.index(report), code=4)
            self.assertEqual(incremental["graph_sha256"], report["graph_sha256"])
            self.assertEqual(self._index(incremental)["files"], self._index(report)["files"])
            self.assertGreaterEqual(incremental["metrics"]["reused"], 5)

    def test_late_duplicate_and_rebinding_are_not_hidden_by_definition_boundary(self):
        fillers = b"".join(f"def f{i:03}():\n    pass\n".encode() for i in range(129))
        cases = {
            "duplicate": fillers + b"def f000():\n    pass\n",
            "classes": b"class C:\n    def method(self):\n        pass\n" + fillers + b"class C:\n    pass\n",
            "rebound": fillers[:fillers.index(b"def f066")] + b"f064 = f000\ndef wrapper():\n    return f064()\n",
            "nested": fillers[:fillers.index(b"def f064")] + b"def outer():\n    if True:\n        def inner():\n            pass\n",
            "omitted_target": fillers[:fillers.index(b"def f127")] + b"def ztarget():\n    pass\ndef acaller():\n    return ztarget()\n",
        }
        for name, source in cases.items():
            self.repo.put(f"pkg/{name}.py", source)
        report = self.fixture.call(self.repo.commit(), code=4)
        files = {f["path"]: f for f in self._index(report)["files"]}
        for name, symbol in (("duplicate", "f000"), ("classes", "C.method")):
            path = f"pkg/{name}.py"
            with self.subTest(path=path):
                self.assertIn("ambiguous_function_name", files[path]["issues"])
                self.assertEqual(files[path]["functions"], [])
                self.assertEqual(self._links(report, path, symbol)["reason"], "definitions_incomplete")
        rebound = files["pkg/rebound.py"]
        self.assertIn("ambiguous_function_binding", rebound["issues"])
        self.assertTrue(next(f for f in rebound["functions"] if f[0] == "f064")[3])
        self.assertIn("lexical_call_unresolved", rebound["issues"])
        self.assertFalse(any(c[0] == "wrapper" for c in rebound["calls"]))
        nested = files["pkg/nested.py"]
        self.assertIn(["outer", 129, 132, False], nested["functions"])
        self.assertIn(["outer.<locals>.inner", 131, 132, True], nested["functions"])
        omitted = files["pkg/omitted_target.py"]
        self.assertIn("function_limit", omitted["issues"])
        self.assertIn("lexical_call_unresolved", omitted["issues"])
        self.assertFalse(any(c[0] == "acaller" for c in omitted["calls"]))
        self.assertEqual(self._links(report, "pkg/omitted_target.py", "ztarget")["reason"], "definitions_incomplete")

    def test_map_location_scan_does_not_inspect_body_scores_or_digests(self):
        source = b"def sample():\n    return 17\n"
        with (patch("project_controller.python_function_inventory._score", side_effect=AssertionError("body score")),
              patch("project_controller.python_function_inventory._syntax_digest", side_effect=AssertionError("body digest"))):
            row = parse_file("pkg/sample.py", "1" * 40, source)
        self.assertEqual(row["functions"], [["sample", 1, 2, False]])

    def test_exact_legacy_analyzer_read_only_and_new_cache_invalidation(self):
        # Construct v3/v4-format fixtures from unchanged small-file metadata and
        # exact historical node identities, not a relabel of a production file.
        current = self.fixture.call(self.fixture.base, code=4)
        self.assertIn("lexical-v7-", current["analyzer"])
        for version in (3, 4, 5):
            for flags, tokens in (([], 4096), (["--profile", "broad"], 6144)):
                with self.subTest(tokens=tokens, version=version):
                    current = self.fixture.call(self.fixture.base, *flags, code=4)
                    index = self._index(current)
                    legacy = current["analyzer"].replace("lexical-v7-", f"lexical-v{version}-")
                    old_profile = profile_for_analyzer(legacy)
                    self.assertIsNotNone(old_profile)
                    metrics = {**current["metrics"], "reused_paths": []}
                    old, _ = dependency_map._report(current["commit"], current["tree"], None, None,
                        index["files"], index["counts"], metrics, [], 0, True, None, None, profile=old_profile)
                    index["analyzer"] = legacy
                    self._repin(old, index)
                    response = self._response(old, f"legacy-{version}-{tokens}.json")
                    before = {path.name: path.read_bytes() for path in self.state.iterdir()}
                    with (patch.object(LocalGit, "blobs", side_effect=AssertionError("source read")),
                          patch.object(LocalGit, "blob", side_effect=AssertionError("source read")),
                          patch.object(dependency_map, "resolve", side_effect=AssertionError("graph rebuild")),
                          patch.object(dependency_graph, "resolve", side_effect=AssertionError("graph rebuild")),
                          patch.object(dependency_map, "_publish", side_effect=AssertionError("publication"))):
                        observed = self._links(old, "pkg/use.py", "wrapper")
                        self.assertEqual(observed["analyzer"], legacy)
                        self.assertEqual(observed["counts"], self._links(current, "pkg/use.py", "wrapper")["counts"])
                        self.assertNotEqual(observed["definition"]["id"], self._links(current, "pkg/use.py", "wrapper")["definition"]["id"])
                        for option, pair in (("--previous", self.fixture.index(old)), ("--suggestions", response)):
                            failure = self.fixture.call(self.fixture.base, *flags, option, *pair, code=4)
                            self.assertIsNone(failure["index_sha256"])
                    self.assertEqual({path.name: path.read_bytes() for path in self.state.iterdir()}, before)
                    mismatched = self._repin(json.loads(canonical(old)), self._index(current))
                    self.assertEqual(self._links(mismatched, "pkg/use.py", "wrapper")["status"], "recheck")

    def test_map_whole_location_scan_ignores_deep_unrelated_value_expressions(self):
        expression = b"value = " + b" + ".join([b"1"] * 400) + b"\n"
        module = b"".join(f"def f{i:03}():\n    pass\n".encode() for i in range(129))
        class_body = b"class Catalog:\n" + b"".join(
            f"    def f{i:03}(self):\n        pass\n".encode() for i in range(129))
        sources = {
            "pkg/module_values.py": (module + expression, ""),
            "pkg/class_values.py": (class_body + b"    " + expression, "Catalog."),
            "pkg/conditional_values.py": (
                module + b"if True:\n    " + expression + b"    def f000():\n        pass\n", ""),
        }
        for path, (data, _) in sources.items():
            self.assertTrue(_within_limits(data.decode(), 4096))
            self.repo.put(path, data)
        revision = self.repo.commit()
        for flags in ([], ["--profile", "broad"]):
            report = self.fixture.call(revision, *flags, code=4)
            rows = {row["path"]: row for row in self._index(report)["files"]}
            for path, (_, prefix) in sources.items():
                with self.subTest(path=path, flags=flags):
                    row = rows[path]
                    self.assertEqual(row["status"], "parsed")
                    self.assertNotIn("source_too_complex", row["issues"])
                    if path.endswith("conditional_values.py"):
                        self.assertEqual(row["functions"], [])
                        self.assertIn("ambiguous_function_name", row["issues"])
                    else:
                        self.assertEqual([item[0] for item in row["functions"]],
                                         [f"{prefix}f{i:03}" for i in range(128)])
                        self.assertIn("function_limit", row["issues"])
                        self.assertEqual(self._links(report, path, f"{prefix}f128")["reason"], "definitions_incomplete")

    def test_location_scan_refusal_is_explicit_in_pinned_links(self):
        # The source parse succeeds. Only the subsequent location scan fails.
        with patch("project_controller.python_function_inventory._MapDefinitions.visit", side_effect=RecursionError):
            report = self.fixture.call(self.fixture.base, code=4)
        row = next(item for item in self._index(report)["files"] if item["path"] == "pkg/use.py")
        self.assertEqual(row["status"], "parsed")
        self.assertIn("source_too_complex", row["issues"])
        self.assertEqual(row["functions"], [])
        query = self._links(report, "pkg/use.py", "wrapper")
        self.assertEqual(query["reason"], "definitions_incomplete")
        self.assertIn("source_too_complex", query["scope_reasons"])
        self.assertIsNone(query.get("definition"))

    def test_map_statement_containers_preserve_conditional_locations(self):
        source = b"""try:
    def from_try():
        pass
except Exception:
    def from_except():
        pass
else:
    def from_else():
        pass
finally:
    def from_finally():
        pass
match 1:
    case 1:
        def from_case():
            pass
"""
        old, issue = definition_locations(source, max_tokens=4096)
        self.assertIsNone(issue)
        row = parse_file("pkg/conditional.py", "1" * 40, source)
        self.assertEqual(row["issues"], [])
        self.assertEqual(row["functions"],
                         [[name, location.def_line, location.end_line, True] for name, location in sorted(old.items())])
        self.assertEqual(len(row["functions"]), 5)

    def test_all_admitted_import_rows_members_and_call_occurrences_roundtrip(self):
        for count in (127, 128, 129):
            self.repo.put(f"pkg/imports_{count}.py", b"import pkg.core\n" * count)
            self.repo.put(f"pkg/calls_{count}.py",
                          b"from pkg.core import calculate as calc\ndef wrapper():\n" + b"    calc()\n" * count)
        members = [f"missing{i:03}" for i in range(128)] + ["calculate"]
        self.repo.put("pkg/members.py", ("from pkg.core import " + ", ".join(members) + "\n").encode())
        self.repo.put("pkg/same_line.py", b"from pkg.core import calculate as calc\n" + b"calc(); " * 128 + b"calc()\n")
        revision = self.repo.commit()
        for flags in ([], ["--profile", "broad"]):
            report = self.fixture.call(revision, *flags, code=4)
            rows = {row["path"]: row for row in self._index(report)["files"]}
            for count in (127, 128, 129):
                with self.subTest(count=count, flags=flags):
                    imports = rows[f"pkg/imports_{count}.py"]
                    calls = rows[f"pkg/calls_{count}.py"]
                    self.assertEqual(len(imports["imports"]), count)
                    self.assertEqual(len(calls["calls"]), count)
                    self.assertEqual([row[3][0] for row in calls["calls"]], list(range(3, 3 + count)))
                    self.assertNotIn("fact_limit", imports["issues"] + calls["issues"])
            self.assertEqual(rows["pkg/members.py"]["imports"][0][1], members)
            self.assertNotIn("fact_limit", rows["pkg/members.py"]["issues"])
            self.assertTrue(any(edge["source"]["path"] == "pkg/members.py" and edge["target"]["name"] == "calculate"
                                for edge in report["edges"]))
            same_line = rows["pkg/same_line.py"]["calls"]
            self.assertEqual(len(same_line), 129)
            self.assertTrue(all(call == same_line[0] for call in same_line))
            self.assertEqual(sum(edge["source"]["path"] == "pkg/same_line.py" and edge["kind"] == "call"
                                 for edge in report["edges"]), 1)
            links = self._links(report, "pkg/core.py", "calculate")
            total = sum(edge["target"]["path"] == "pkg/core.py" and edge["target"]["name"] == "calculate"
                        for edge in report["edges"])
            self.assertEqual(links["counts"]["lexical"]["total"], total)
            self.assertGreater(total, 384)
            self.assertLess(links["counts"]["lexical"]["shown"], total)
            incremental = self.fixture.call(revision, *flags, "--previous", *self.fixture.index(report), code=4)
            self.assertEqual(self._index(incremental)["files"], self._index(report)["files"])
            self.assertEqual(incremental["graph_sha256"], report["graph_sha256"])

    def test_call_bound_is_source_bytes_not_outer_fstring_token_count(self):
        data = b"def c():\n    pass\n" + (b'f"' + b"{c()}" * 160 + b'"\n') * 27
        self.assertTrue(_within_limits(data.decode(), 4096))
        row = parse_file("pkg/fstrings.py", "1" * 40, data)
        self.assertEqual(row["status"], "parsed")
        self.assertEqual(len(row["calls"]), 4320)
        self.assertNotIn("fact_limit", row["issues"])
        self.assertTrue(valid_file(row))
        for version in (3, 4):
            old = profile_for_analyzer(COMPACT_PROFILE.analyzer.replace("lexical-v7-", f"lexical-v{version}-"))
            self.assertIsNotNone(old)
            self.assertFalse(valid_file(row, profile=old))

    def test_late_whole_ast_binding_and_mutation_remain_conservative(self):
        prefix = b"import pkg.core as core\nfrom pkg.core import calculate as calc\n"
        filler = b"core.calculate()\n" * 129
        cases = {
            "late_mutation": prefix + filler + b"core.calculate = None\ncalc()\n",
            "late_rebind": prefix + b"calc()\n" * 129 + b"calc = None\n",
            "conditional": prefix + b"if True:\n    import pkg.core\n" + b"calc()\n" * 129,
            "wildcard": prefix + filler + b"from pkg.core import *\n",
        }
        for name, source in cases.items():
            row = parse_file(f"pkg/{name}.py", "1" * 40, source)
            with self.subTest(name=name):
                self.assertNotIn("fact_limit", row["issues"])
                if name == "conditional":
                    self.assertIn("conditional_import", row["issues"])
                    self.assertEqual(len(row["calls"]), 129)
                else:
                    self.assertEqual(row["calls"], [])
                    self.assertIn("wildcard_import_unresolved" if name == "wildcard" else "lexical_call_unresolved", row["issues"])

    def test_raw_edge_budget_stops_before_constructing_next_emission(self):
        # A small exact budget makes the boundary deterministic. Count actual
        # edge construction, including ambiguous-module candidate expansions.
        self.repo.put("pkg/amb.py", b"pass\n")
        self.repo.put("pkg/amb/__init__.py", b"pass\n")
        self.repo.put("pkg/abefore.py", b"import pkg.core\n")
        self.repo.put("pkg/use.py", b"import pkg.amb\nimport pkg.amb\n")
        revision = self.repo.commit()
        with (patch.object(dependency_graph, "_MAX_EDGES", 3),
              patch.object(dependency_graph, "_edge", wraps=dependency_graph._edge) as mechanical,
              patch.object(dependency_graph, "_candidate", wraps=dependency_graph._candidate) as candidate,
              patch.object(dependency_map, "_publish", side_effect=AssertionError("partial graph publication"))):
            failed = self.fixture.call(revision, code=4)
        self.assertEqual(failed["reason"], "resource_limit")
        self.assertEqual(mechanical.call_count + candidate.call_count, 3)
        self.assertEqual(candidate.call_count, 2)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_whole_file_metadata_budget_and_profile_validation(self):
        data = b"import pkg.core\n" * 129
        path = "aaa_many.py"
        self.repo.put(path, data)
        revision = self.repo.commit()
        repository = LocalGit(str(self.repo.root))
        tree = repository.tree(revision)
        files, counts, _ = dependency_map._scan(repository, tree, None)
        first = files[0]
        self.assertEqual(first["path"], path)
        self.assertEqual(len(first["imports"]), 129)
        # A complete row exceeding the remaining budget is not cropped.
        with patch.object(dependency_map, "_MAX_BYTES", len(canonical(first)) - 1):
            omitted, bounded, _ = dependency_map._scan(repository, tree, None)
        self.assertEqual(omitted, [])
        self.assertEqual(bounded["omitted"], counts["total"] - counts["filtered"])
        old = profile_for_analyzer(COMPACT_PROFILE.analyzer.replace("lexical-v7-", "lexical-v4-"))
        self.assertIsNotNone(old)
        self.assertFalse(valid_file(first, profile=old))
        for profile in (COMPACT_PROFILE, profile_for_analyzer(COMPACT_PROFILE.analyzer.replace("-t4096-", "-t6144-"))):
            with self.subTest(profile=profile.analyzer):
                over = {**first, "imports": [["pkg.core", ["calculate"] * profile.max_tokens, [1, 1]]]}
                self.assertFalse(valid_file(over, profile=profile))
                over["imports"] = [["pkg.core", [], [1, 1]]] * (profile.max_tokens + 1)
                self.assertFalse(valid_file(over, profile=profile))

    def test_raw_call_occurrences_share_edge_budget_before_deduplication(self):
        row = parse_file("pkg/use.py", "1" * 40, b"def c():\n    pass\nc(); c(); c()\n")
        row["unique_module"] = True
        self.assertEqual(len(row["calls"]), 3)
        with patch.object(dependency_graph, "_MAX_EDGES", 3):
            graph = dependency_graph.resolve([row])
        self.assertEqual(len(graph.edges), 1)
        with (patch.object(dependency_graph, "_MAX_EDGES", 2),
              patch.object(dependency_graph, "_edge", wraps=dependency_graph._edge) as edge,
              self.assertRaises(dependency_graph.DependencyLimit)):
            dependency_graph.resolve([row])
        self.assertEqual(edge.call_count, 2)
