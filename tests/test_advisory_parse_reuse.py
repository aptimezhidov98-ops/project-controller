"""The combined optional analyses can reuse syntax but never skip a pinned Git blob read."""

import ast
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

import test_diff_coverage as inventory

from project_controller import python_imports
from project_controller.diff_coverage import diff_coverage_command
from project_controller.git_change_inventory import LocalGit, _run_git

FLAGS = ("--compare-complexity", "--compare-duplicates", "--compare-tests",
         "--compare-module-calls", "--compare-default-calls")


@unittest.skipUnless(inventory.GIT, "Git is required for exact local observations")
class AdvisoryReuseCLI(unittest.TestCase):
    def setUp(self):
        self.repo = inventory.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)

    def pins(self, size=6):
        for index in range(size):
            self.repo.put(f"tests/test_mod{index}.py", f"def test_{index}(x=None): return x\n".encode())
        base = self.repo.commit()
        for index in range(size):
            self.repo.put(f"tests/test_mod{index}.py", f"def test_{index}(x=f()): return x or {index}\ng()\n".encode())
        return base, self.repo.commit()

    def compare(self, pins, *flags, status=0):
        run = self.repo.call(*pins, *flags, "--compare-advisory-parse-reuse")
        self.assertEqual((run.returncode, run.stderr), (status, b""))
        return json.loads(run.stdout)

    def test_six_files_keep_every_read_and_advisory_block(self):
        pins = self.pins()
        general = self.repo.call(*pins, *FLAGS)
        self.assertEqual(general.returncode, 0)
        for mode in ("on", "off"):
            run = self.repo.call(*pins, *FLAGS, "--advisory-parse-reuse", mode)
            self.assertEqual((run.returncode, run.stdout, run.stderr),
                             (general.returncode, general.stdout, general.stderr))
        report = self.compare(pins, *FLAGS)
        self.assertEqual(report["status"], "equal")
        self.assertTrue(report["observations_equal"])
        for mode, runs, hits in (("off", 36, 0), ("on", 12, 24)):
            arm = report[mode]
            self.assertEqual((arm["blob_reads"], arm["parser_runs"], arm["hits"]), (36, runs, hits))
            self.assertEqual(len(arm["block_status"]), 5)
            self.assertEqual(set(arm["block_status"].values()), {"measured"})
        self.assertEqual(report["on"]["report_bytes"], report["off"]["report_bytes"])
        self.assertNotIn("test_mod", json.dumps(report))


    def local(self, pins, *options):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            try:
                code = diff_coverage_command(["--repository", str(self.repo.root), "--base", pins[0],
                                              "--result", pins[1], *options])
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def test_all_three_modes_run_the_same_fixed_git_queries_ignore_worktree(self):
        pins = self.pins(2)
        self.repo.put("tests/test_mod0.py", b"worktree data not committed")
        results = []
        for options in ((), ("--advisory-parse-reuse", "off"), ("--advisory-parse-reuse", "on")):
            with patch("project_controller.git_change_inventory._run_git", wraps=_run_git) as git:
                actual = self.local(pins, *FLAGS, *options)
            results.append((actual, [(c.args[2:4], c.kwargs) for c in git.call_args_list]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], results[2])
        self.assertEqual(results[0][0][0], 0)
        self.assertEqual(len([c for c, _ in results[0][1] if c[0][:2] == ("cat-file", "blob")]), 12)

    def test_visitors_do_not_modify_the_shared_trees_including_locations(self):
        pins = self.pins(2)
        original = python_imports.parse_python_source
        saved = []

        def capture(data, *, max_tokens):
            tree, issues = original(data, max_tokens=max_tokens)
            saved.append((tree, ast.dump(tree, include_attributes=True)))
            return tree, issues

        with patch.object(python_imports, "parse_python_source", side_effect=capture):
            run = self.local(pins, *FLAGS, "--advisory-parse-reuse", "on")
        self.assertEqual(run[0], 0)
        self.assertEqual(len(saved), 4)
        self.assertTrue(all(ast.dump(tree, include_attributes=True) == before for tree, before in saved))

    def test_missing_data_malformed_syntax_or_deadline_is_not_an_equal_complete_comparison(self):
        base, result = self.pins(1)
        missing = self.compare((base, "f" * 40), *FLAGS, status=4)
        self.assertIsNone(missing["off"])
        self.assertEqual(missing["status"], "unavailable")
        self.repo.put("tests/test_mod0.py", b"def broken(:\n")
        report = self.compare((result, self.repo.commit()), *FLAGS, status=4)
        self.assertEqual((report["status"], report["observations_equal"]), ("incomplete", True))
        self.assertEqual((report["on"]["blob_reads"], report["on"]["parser_runs"]), (6, 4))
        with patch.object(LocalGit, "blob", side_effect=TimeoutError()):
            code, raw, _ = self.local((base, result), *FLAGS, "--compare-advisory-parse-reuse")
        unavailable = json.loads(raw)
        self.assertEqual((code, unavailable["status"], unavailable["on"]["hits"]), (4, "incomplete", 0))
        self.assertEqual(unavailable["on"]["blob_reads"], 6)
        with patch("project_controller.advisory_syntax.monotonic", return_value=float("inf")):
            code, raw, _ = self.local((base, result), *FLAGS, "--compare-advisory-parse-reuse")
        late = json.loads(raw)
        self.assertEqual((code, late["status"], late["on"]["hits"], late["on"]["deadline_reached"]),
                         (4, "incomplete", 0, True))

    def test_same_rendered_advice_is_not_comparable_when_pinned_reads_disagree(self):
        pins = self.pins(1)
        read = LocalGit.blob
        calls = 0

        def changed_byte(repo, oid, limit):
            nonlocal calls
            calls += 1
            blob = read(repo, oid, limit)
            return blob + b"# changed bytes\n" if calls == 7 else blob

        with patch.object(LocalGit, "blob", changed_byte):
            code, raw, _ = self.local(pins, *FLAGS, "--compare-advisory-parse-reuse")
        report = json.loads(raw)
        self.assertEqual((code, report["status"], report["observations_equal"]), (4, "noncomparable", None))
        self.assertEqual(report["off"]["block_status"], report["on"]["block_status"])
        self.assertEqual(report["on"]["identity_mismatches"], 1)

    def test_three_flags_on_single_inventory_are_one_consumer_invalid_before_git(self):
        for options in ((FLAGS[:3] + ("--advisory-parse-reuse", "on")),
                        ("--compare-advisory-parse-reuse",), (*FLAGS, "--advisory-parse-reuse", "invalid"),
                        (*FLAGS, "--advisory-parse-reuse", "on", "--compare-advisory-parse-reuse"),
                        (*FLAGS, "--compare-advisory-parse-reuse", "--compare-advisory-parse-reuse"),
                        (*FLAGS, "--advisory-parse-reuse", "on", "--advisory-parse-reuse", "off"),
                        (*FLAGS, "--advisory-parse-reuse", "on", "--format", "context"),
                        (*FLAGS, "--compare-advisory-parse-reuse", "--assess-change"),
                        (*FLAGS, "--compare-advisory-parse-reuse", "--reviewed-plan", "unread")):
            with self.subTest(flags=options), patch("project_controller.git_change_inventory._run_git") as git:
                self.assertEqual(self.local(("a"*40, "b"*40), *options)[0], 2)
                git.assert_not_called()

    def test_not_applicable_and_cap_fallback_do_not_claim_parse_reduction(self):
        pins = self.pins(1)
        self.assertEqual(self.compare((pins[0], pins[0]), *FLAGS, status=4)["status"], "not_applicable")
        for version in (1, 2):
            self.repo.put("wide.py", f"x={version}\n".encode() + b"#"*4100)
            if version == 1:
                base = self.repo.commit()
        obs = self.compare((base, self.repo.commit()), *FLAGS[-2:])
        self.assertEqual((obs["status"], obs["on"]["hits"]), ("no_parse_reduction", 0))

    def test_shared_blob_paths_and_added_deleted_sides_remain_distinct(self):
        for file in ("a.py", "b.py", "gone.py"):
            self.repo.put(file, b"old()\n")
        base = self.repo.commit()
        (self.repo.root/"gone.py").unlink()
        for file in ("a.py", "b.py", "new.py"):
            self.repo.put(file, b"new()\n")
        pins = base, self.repo.commit()
        default = self.repo.call(*pins, *FLAGS)
        run = self.repo.call(*pins, *FLAGS, "--advisory-parse-reuse", "on")
        self.assertEqual(default.stdout, run.stdout)
        self.assertEqual([x["file"] for x in json.loads(run.stdout)["module_calls"]["added"]],
                         ["a.py", "b.py", "new.py"])
        measure = self.compare(pins, *FLAGS)
        self.assertEqual((measure["on"]["parser_runs"], measure["on"]["blob_reads"]), (2, 16))
        self.assertEqual(measure["on"]["hits"], 14)
