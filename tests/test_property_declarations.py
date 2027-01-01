"""Exercise static declarations through the public CLI and a real, local Git tree."""

import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_diff_coverage as git_fixture
from test_quality_python import run_cli

from project_controller.git_change_inventory import LocalGit

FILE = "tests/test_selected.py"
GIVEN = "from hypothesis import given as generate\n"
CASE = "@generate(1)\ndef test_one(): pass\n"


@unittest.skipUnless(git_fixture.GIT, "Git is required for exact local observations")
class PropertyDeclarationTests(unittest.TestCase):
    def setUp(self):
        self.repo = git_fixture.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)

    def commit(self, source, path=FILE):
        self.repo.put(path, source.encode())
        return self.repo.commit()

    def invoke(self, sha, path=FILE, *extra):
        return run_cli("quality", "--property-tests", "--repository", self.repo.root, "--commit", sha,
                       "--path", path, *extra)

    def report(self, sha, status, path=FILE):
        code, out, err = self.invoke(sha, path)
        self.assertEqual((code, err), (0 if status in ("declared", "none_in_supported_forms") else 4, ""))
        self.assertLessEqual(len(out.encode("ascii")) + 1, 16 * 1024)
        result = json.loads(out)
        self.assertEqual((result["detection"], result["language"], result["tool"]), (status, "python", "hypothesis"))
        self.assertEqual((result["execution"], result["tool_availability"], result["acceptance"]),
                         ("not_observed", "not_observed", "not_evaluated"))
        return result

    def test_exact_pins_aliases_and_never_execute_or_use_dirty_worktree(self):
        source = (GIVEN + "import hypothesis as hy\nraise RuntimeError('not executed')\n" + CASE
                  + "class Checks:\n    @hy.given(2)\n    async def test_method(self): pass\n")
        sha = self.commit(source)
        self.repo.put(FILE, b"")
        run = subprocess.run([sys.executable, "-B", "-m", "project_controller", "quality", "--property-tests",
                              "--repository", str(self.repo.root), "--commit", sha, "--path", FILE],
                             cwd=git_fixture.ROOT, capture_output=True, timeout=15)
        result = self.report(sha, "declared")
        self.assertEqual((run.returncode, run.stderr, json.loads(run.stdout)), (0, b"", result))
        self.assertNotIn(b"not executed", run.stdout)
        self.assertEqual((result["commit"], result["tree"], result["blob"], result["path"]),
                         (sha, self.repo.git("rev-parse", sha + "^{tree}"), self.repo.git("rev-parse", sha + ":" + FILE), FILE))
        self.assertEqual(result["cases"], [{"id": "test_one", "def_line": 5}, {"id": "Checks.test_method", "def_line": 8}])

    def test_foreign_decorator_and_comments_are_not_hypothesis(self):
        sha = self.commit("# from hypothesis import given as generate\nfrom fixture import given as generate\n" + CASE)
        self.assertEqual(self.report(sha, "none_in_supported_forms")["cases"], [])

    def test_bindings_and_enclosing_scopes_that_are_not_proven_do_not_count(self):
        for source in (
            GIVEN + "generate = custom\n" + CASE, GIVEN + "class Checks:\n    generate = custom\n"
            "    @generate(1)\n    def test_one(self): pass\n", CASE + GIVEN,
            GIVEN + "from fixture import *\n" + CASE, "if flag:\n    " + GIVEN + CASE,
            GIVEN + CASE + "def test_one(): pass\n", "import hypothesis as hy\nhy.given = other\n"
            "@hy.given(1)\ndef test_one(): pass\n", GIVEN + "class Checks:\n    " + CASE.replace("\n", "\n    ").rstrip()
            + "\nclass Checks: pass\n", GIVEN + "alias = generate\n@alias(1)\ndef test_one(): pass\n",
            GIVEN + "if flag:\n    @generate(1)\n    def test_one(): pass\n",
            GIVEN + "def outer():\n    @generate(1)\n    def test_nested(): pass\n",
            GIVEN + "@generate\ndef test_one(): pass\n",
            "@given(0)\ndef test_missing(): pass\n",
            "import hypothesis.strategies\n@hypothesis.given(0)\ndef test_indirect(): pass\n",
            "@hypothesis.given(0)\ndef test_missing_module(): pass\n",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.report(self.commit(source), "partial")["cases"], [])

    def test_missing_canonical_decorator_is_not_resolved_by_an_unrelated_or_late_binding(self):
        bare = "@given(1)\ndef test_missing(): pass\n"
        module = "@hypothesis.given(1)\ndef test_missing(): pass\n"
        for source in (bare + "def helper(given): return given\n",
                       "def helper():\n    given = other\n" + bare,
                       "from hypothesis import given as g\n@g(1)\ndef test_real(): pass\n" + bare
                       + "def helper(given): return given\n",
                       bare + "from elsewhere import given\n",
                       "class Other:\n    def helper(self, hypothesis): pass\n" + module,
                       module + "import elsewhere as hypothesis\n"):
            with self.subTest(source=source):
                self.assertEqual(self.report(self.commit(source), "partial")["cases"], [])
        for source in ("from elsewhere import given\n" + bare, "import elsewhere as hypothesis\n" + module):
            self.assertEqual(self.report(self.commit(source), "none_in_supported_forms")["cases"], [])

    def test_explicit_header_rebindings_and_class_member_writes_are_not_declarations(self):
        method = GIVEN + "class Checks:\n    @generate(1)\n    def test_one(self): pass\n"
        examples = (GIVEN + CASE + "def helper(marker=(test_one := None)): pass\n",
                    GIVEN + CASE + "class Next((test_one := object)): pass\n",
                    method + "    def helper(self, mark=(test_one := None)): pass\n",
                    method + "Checks.test_one = None\n", method + "del Checks.test_one\n",
                    method + "Checks.test_one += value\n")
        for source in examples:
            with self.subTest(source=source):
                self.assertEqual(self.report(self.commit(source), "partial")["cases"], [])
        self.assertEqual(len(self.report(self.commit(method + "Other.test_one = None\n"), "declared")["cases"]), 1)

    def test_explicit_class_global_writes_invalidate_only_the_selected_module_identity(self):
        function = GIVEN + CASE
        method = GIVEN + "class Checks:\n    @generate(1)\n    def test_one(self): pass\n"
        for source in (function + "class Local:\n    global test_one\n    test_one = None\n",
                       function + "class Local:\n    global test_one\n    del test_one\n",
                       method + "class Local:\n    global Checks\n    Checks = None\n",
                       method + "class Local:\n    global Checks\n    del Checks\n",
                       function + "class Outer:\n    class Inner:\n        global test_one\n        test_one = None\n"):
            with self.subTest(source=source):
                self.assertEqual(self.report(self.commit(source), "partial")["cases"], [])
        for independent in ("class Local:\n    global unrelated\n    unrelated = None\n",
                            "class Local:\n    test_one = None\n",
                            "class Local:\n    global test_one\n    marker = 2\n",
                            "class First:\n    global test_one\nclass Second:\n    test_one = None\n",
                            "def unused():\n    class Local:\n        global test_one\n        test_one = None\n"):
            with self.subTest(independent=independent):
                self.assertEqual([x["id"] for x in self.report(self.commit(function + independent), "declared")["cases"]],
                                 ["test_one"])

    def test_well_formed_ast_is_not_necessarily_valid_python(self):
        for body in ("def test_bad(x, x): pass\n", "def test_bad(x, /, *, x): pass\n",
                     "def test_bad():\n    break\n", "def test_bad():\n    nonlocal missing\n"):
            with self.subTest(body=body):
                self.assertEqual(self.report(self.commit(GIVEN + "@generate(1)\n" + body), "unknown")["cases"], [])

    def test_optional_import_must_terminate_failed_module_load(self):
        for block, status in (
            ("except ModuleNotFoundError:\n    raise\n", "declared"),
            ("except ModuleNotFoundError:\n    generate = fake\n", "partial"),
            ("except ModuleNotFoundError:\n    if fail: raise\n", "partial"),
            ("except ModuleNotFoundError:\n    raise\nfinally:\n    generate = fake\n", "partial"),
            ("except ModuleNotFoundError:\n    raise\nelse:\n    generate = fake\n", "partial"),
        ):
            with self.subTest(block=block):
                sha = self.commit("try:\n    " + GIVEN + block + CASE)
                self.assertEqual(len(self.report(sha, status)["cases"]), int(status == "declared"))

    def test_source_record_wire_limits_syntax_and_digest(self):
        for source in ("def test_broken(:\n", "#" + "x" * 65536, ("value = 1\n" * 1400)):
            self.assertEqual(self.report(self.commit(source), "unknown")["cases"], [])
        def cases(n, pad):
            return GIVEN + "".join(f"@generate(0)\ndef test_{'x'*pad}{i}(): pass\n" for i in range(n))
        self.assertEqual(len(self.report(self.commit(cases(64, 0)), "declared")["cases"]), 64)
        self.assertEqual(self.report(self.commit(cases(65, 0)), "unknown")["cases"], [])
        self.assertEqual(self.report(self.commit(cases(64, 300)), "unknown")["cases"], [])
        sha = self.commit(GIVEN + CASE)
        with patch.object(LocalGit, "blob", return_value=b"def test_another(): pass\n"):
            self.assertEqual(self.report(sha, "unknown")["cases"], [])
        self.report(self.repo.git("rev-parse", sha + "^{tree}"), "unknown")
        self.report("f" * 40, "unknown")
        self.report(sha, "unknown", "tests/test_missing.py")

    def test_each_class_has_its_own_method_and_unpinned_entries_are_not_regular_files(self):
        src = GIVEN + "".join(f"class {name}:\n    @generate(1)\n    def test_same(self): pass\n"
                              for name in ("First", "Second"))
        self.repo.put(FILE, src.encode())
        self.repo.put("tests/test_link.py", b"test_selected.py")
        self.repo.git("add", "-A")
        oid = self.repo.git("hash-object", "-w", "tests/test_link.py")
        self.repo.git("update-index", "--cacheinfo", f"120000,{oid},tests/test_link.py")
        self.repo.git("commit", "--no-gpg-sign", "-qm", "benign fixture")
        commit = self.repo.git("rev-parse", "HEAD")
        self.assertEqual([x["id"] for x in self.report(commit, "declared")["cases"]],
                         ["First.test_same", "Second.test_same"])
        with patch.object(LocalGit, "blob", side_effect=AssertionError("not a regular blob")):
            self.report(commit, "unknown", "tests/test_link.py")

    def test_invalid_args_never_open_repository(self):
        with patch.object(LocalGit, "__init__", side_effect=AssertionError):
            for sha, path, extra in (("HEAD", FILE, ()), ("1"*40, "pkg/test_one.py", ()),
                                     ("1"*40, "tests/private_keys/test_demo.py", ()),
                                     ("1"*40, FILE, ("--property-tests",)), ("1"*40, FILE, ("--path", FILE)),
                                     ("1"*40, FILE, ("--plan", "foo")), ("1"*40, FILE, ("--display", "full"))):
                with self.subTest(path=path, extra=extra):
                    self.assertEqual(self.invoke(sha, path, *extra)[:2], (2, ""))

    def test_actual_history_and_reservation_sources_have_three_and_one_declarations(self):
        paths = ["tests/test_history_freshness_properties.py", "tests/test_reservation_snapshot_properties.py"]
        for path in paths:
            self.repo.put(path, (git_fixture.ROOT / path).read_bytes())
        sha = self.repo.commit()
        self.assertEqual([x["id"] for x in self.report(sha, "declared", paths[0])["cases"]], [
            "HistoryFreshnessProperties.test_number_loss_or_rollback_blocks_a_current_same_sha_update",
            "HistoryFreshnessProperties.test_lower_attempt_cannot_pass_after_arbitrary_unknown_and_absent_observations",
            "HistoryFreshnessProperties.test_wait_history_is_independent_of_nonterminal_order"])
        self.assertEqual([x["id"] for x in self.report(sha, "declared", paths[1])["cases"]], [
            "SnapshotCapacityProperties.test_exact_capacity_follows_distinct_scope_limits_and_holds"])

    def test_generated_protocol_source_declares_all_three_required_cases(self):
        path = "tests/test_protocol_traces_properties.py"
        sha = self.commit((git_fixture.ROOT / path).read_text(encoding="utf-8"), path)
        self.assertEqual([x["id"] for x in self.report(sha, "declared", path)["cases"]], [
            "ProtocolTraceProperties.test_budgeted_restart_trace",
            "ProtocolTraceProperties.test_reassigned_late_receipt_trace",
            "ProtocolTraceProperties.test_claim_bound_credit_trace"])
