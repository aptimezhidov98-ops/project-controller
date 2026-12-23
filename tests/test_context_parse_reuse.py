"""Fresh pinned bytes remain authoritative even when a successful syntax tree is reused."""

import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

import test_diff_coverage as inventory

from project_controller.change_context import observe_change_context
from project_controller.diff_coverage import diff_coverage_command
from project_controller.git_change_inventory import LocalGit, _run_git


@unittest.skipUnless(inventory.GIT, "Git is required for exact pins")
class ParseReuseTests(unittest.TestCase):
    def setUp(self):
        self.repo = inventory.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)

    def pins(self, modules=12, padding=0):
        for i in range(modules):
            self.repo.put(f"pkg/m{i}.py", b"def parse(value): return value\n")
        for i in range(8):
            self.repo.put(f"pkg/client{i}.py", f"from pkg.m{i} import parse\n".encode())
        base = self.repo.commit()
        for i in range(modules):
            self.repo.put(f"pkg/m{i}.py", b"def parse(value): return value.strip()\n" + b"#" * padding)
        return base, self.repo.commit()

    def cli(self, pins, *options, imports=True):
        args = ["--repository", str(self.repo.root), "--base", pins[0], "--result", pins[1], "--format", "context"]
        if imports:
            args.append("--with-direct-imports")
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = diff_coverage_command([*args, *options])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def compare(self, pins, *options, expected=0):
        code, raw, error = self.cli(pins, "--compare-context-parse-reuse", *options)
        self.assertEqual((code, error), (expected, ""))
        self.assertNotIn("pkg/", raw)
        return json.loads(raw)

    def test_equal_observations_and_git_commands_but_fewer_parser_runs(self):
        pins = self.pins()
        self.repo.put("pkg/m0.py", b"worktree is not evidence")
        for route in ((), ("--direct-import-read-mode", "sequential")):
            traces = []
            for option in ((), ("--context-parse-reuse", "off"), ("--context-parse-reuse", "on")):
                with patch("project_controller.git_change_inventory._run_git", wraps=_run_git) as git:
                    output = self.cli(pins, *route, *option)
                traces.append((output, [(c.args[2:4], c.kwargs) for c in git.call_args_list]))
            self.assertEqual(traces[0], traces[1])
            self.assertEqual(traces[1], traces[2])
            report = self.compare(pins, *route)
            self.assertEqual(report["status"], "equal")
            self.assertIs(report["observations_equal"], True)
            self.assertEqual((report["base_commit"], report["result_commit"]), pins)
            for name, runs, hits in (("off", 44, 0), ("on", 32, 12)):
                arm = report[name]
                self.assertEqual((arm["parse_requests"], arm["parser_runs"], arm["hits"]), (44, runs, hits))
                self.assertEqual(arm["retained_entries"], hits)
                self.assertEqual(arm["retained_source_bytes"], hits * len(b"def parse(value): return value.strip()\n"))

    def test_reuse_never_substitutes_for_missing_or_changed_batch_bytes(self):
        pins = self.pins()
        repo = LocalGit(str(self.repo.root))
        base_tree, result_tree = map(repo.tree, pins)
        changes = repo.changes(base_tree, result_tree)
        oid, original = changes[0].result_blob, repo.blobs
        for substitute in (None, b"def invalid(:\n", b"from pkg.m0 import parse\n"):
            def altered(oids, limit, value=substitute):
                mapping = original(oids, limit)
                mapping[oid] = value
                return mapping
            with self.subTest(substitute=substitute), patch.object(repo, "blobs", side_effect=altered):
                off, on = [observe_change_context(repo, *pins, changes, import_tree=result_tree, parse_mode=mode)
                           for mode in ("off", "on")]
                self.assertEqual(off, on)
                self.assertEqual(on.parse_stats.hits, 0)
                self.assertEqual(on.incomplete, substitute is None or substitute.startswith(b"def invalid"))

    def test_caps_and_each_observation_starts_without_prior_work(self):
        for n, padding, kept in ((18, 0, 16), (18, 4057, 8), (18, 4096, 0)):
            pins = self.pins(n, padding)
            for _ in range(2):
                report = self.compare(pins)
                self.assertEqual(report["on"]["retained_entries"], kept)
                self.assertEqual(report["on"]["hits"], kept)
                self.assertLessEqual(report["on"]["retained_source_bytes"], 32768)

    def test_unavailable_inventory_or_partial_scan_is_never_complete(self):
        pins = self.pins()
        with patch.object(LocalGit, "blobs", side_effect=TimeoutError):
            report = self.compare(pins, expected=4)
        self.assertEqual((report["status"], report["on"]["hits"]), ("incomplete", 0))
        self.assertEqual(self.compare((pins[0], "f" * 40), expected=4)["status"], "unavailable")
        self.repo.put("pkg/m0/__init__.py", b"")
        mixed = self.compare((pins[0], self.repo.commit()), expected=4)
        self.assertEqual(mixed["status"], "incomplete")
        self.assertIs(mixed["observations_equal"], True)

    def test_syntax_failure_and_incomplete_definitions_are_not_retained(self):
        pins = self.pins()
        self.repo.put("pkg/m0.py", b"def broken(:\n")
        self.repo.put("pkg/m1.py", b"def repeated(): pass\ndef repeated(): pass\n")
        report = self.compare((pins[0], self.repo.commit()), expected=4)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual((report["on"]["retained_entries"], report["on"]["hits"]), (10, 10))
        self.assertEqual(report["off"]["parser_runs"] - report["on"]["parser_runs"], 10)

    def test_same_client_and_oid_in_new_tree_gets_new_target_resolution(self):
        pins = self.pins()
        options = ("--context-parse-reuse", "on")
        self.assertIn(' -> "pkg.m0.parse".', self.cli(pins, *options)[1])
        self.repo.put("pkg/m0.py", b"def renamed(): pass\n")
        later = self.repo.commit()
        current = self.cli((pins[1], later), *options)
        self.assertNotIn(' -> "pkg.m0.parse".', current[1])
        self.assertEqual(current, self.cli((pins[1], later)))

    def test_invalid_combinations_rejected_before_io(self):
        pins = ("a" * 40, "b" * 40)
        reuse, compare = ("--context-parse-reuse", "on"), ("--compare-context-parse-reuse",)
        for arguments in (reuse + reuse, compare + compare, reuse + compare, ("--context-parse-reuse", "invalid"),
                          *(option + (other,) for option in (reuse, compare)
                            for other in ("--compare-direct-import-reads", "--with-static-calls", "--with-source-manifest"))):
            with self.subTest(arguments=arguments), patch("project_controller.git_change_inventory._run_git") as git:
                self.assertEqual(self.cli(pins, *arguments)[0], 2)
                git.assert_not_called()
        for option in (compare, reuse):
            with patch("project_controller.git_change_inventory._run_git") as git:
                self.assertEqual(self.cli(pins, *option, imports=False)[0], 2)
                git.assert_not_called()


class SyntaxIdentityTests(unittest.TestCase):
    def test_reuse_requires_matching_identity_profile_bytes_and_remaining_time(self):
        from project_controller.context_parse_reuse import ContextParseReuse
        from project_controller.git_change_inventory import TreePythonFile

        context = ContextParseReuse("b" * 40, "on", 10)
        file = TreePythonFile("pkg/api.py", "c" * 40)
        data = b"def parse(value): return value\n"
        module, issues = context.fresh(data, max_tokens=40)
        self.assertFalse(issues)
        context.remember_result(file.path, file.blob, data, module, max_tokens=40)
        cases = [
            ("b" * 40, file, data, 40, 9, True),
            ("a" * 40, file, data, 40, 9, False),
            ("b" * 40, TreePythonFile("other.py", file.blob), data, 40, 9, False),
            ("b" * 40, TreePythonFile(file.path, "d" * 40), data, 40, 9, False),
            ("b" * 40, file, data, 2, 9, False),
            ("b" * 40, file, data + b"#", 40, 9, False),
            ("b" * 40, file, data, 40, 10, False),
        ]
        for tree, entry, source, limit, now, hit in cases:
            with patch("project_controller.context_parse_reuse.monotonic", return_value=now):
                parsed, issues = context.scan(tree, entry, source, limit)
                self.assertEqual(parsed is module, hit)
                self.assertEqual(issues, {"source_too_complex"} if limit == 2 else set())
        self.assertEqual(context.stats().hits, 1)
