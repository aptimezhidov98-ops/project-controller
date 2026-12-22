"""Static-use observations from fixed source; none of these snippets are executed."""

import ast
import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import patch

import test_diff_coverage as inventory

from project_controller.context_imports import locate_context_imports
from project_controller.diff_complexity import compare_function_file
from project_controller.diff_coverage import diff_coverage_command
from project_controller.git_change_inventory import LocalGit
from project_controller.python_function_inventory import read_function_diffs
from project_controller.python_imports import parse_python_source

_TARGETS = {"pkg.api": {"parse"}}
_IMPORT = "from .api import parse as p\n"


def observed(source):
    from project_controller.python_call_hints import inspect_static_uses

    tree, issues = parse_python_source(source.encode())
    if not isinstance(tree, ast.Module) or issues:
        raise AssertionError("Invalid fixture")
    uses = inspect_static_uses(tree, "pkg/client.py", _TARGETS)
    return {(r.kind, r.line, r.via_alias, r.symbol) for r in uses.hints}, uses.unknown


class StaticUseTests(unittest.TestCase):
    def test_reference_is_not_a_call_and_both_first_locations_survive(self):
        for body, call, reference in (
            ("callback = p\np(1)\np(2)\n", 3, 2),
            ("p(1)\np(2)\ncallback = p\n", 2, 4),
            ("def f():\n    assert p(1)\n    return p\n", 3, 4),
            ("p.method()\np()\n", 3, 2),
        ):
            with self.subTest(body=body):
                self.assertEqual(observed(_IMPORT + body), ({
                    ("call", call, True, "pkg.api.parse"), ("reference", reference, True, "pkg.api.parse")}, False))

    def test_distinct_bindings_deduplicate_by_target_kind_and_alias_flag_not_spelling(self):
        src = ("from pkg.api import parse, parse as a, parse as b\n"
               "b(); parse(); a()\nx = a\ny = parse\n")
        self.assertEqual(observed(src), ({("call", 2, True, "pkg.api.parse"),
                                          ("call", 2, False, "pkg.api.parse"),
                                          ("reference", 3, True, "pkg.api.parse"),
                                          ("reference", 4, False, "pkg.api.parse")}, False))

    def test_uncertain_binding_does_not_hide_unrelated_static_binding(self):
        src = "from pkg.api import parse as p, parse as q\np = None\np(); q()"
        self.assertEqual(observed(src), ({("call", 3, True, "pkg.api.parse")}, True))

    def test_plain_name_different_module_and_source_order(self):
        self.assertEqual(observed("from pkg.api import parse; parse()"),
                         ({("call", 1, False, "pkg.api.parse")}, False))
        self.assertEqual(observed("p(); from .api import parse as p"), (set(), True))
        self.assertEqual(observed("from other.api import parse as p; p()"), (set(), False))
        self.assertEqual(observed(_IMPORT + "p.method()"),
                         ({("reference", 2, True, "pkg.api.parse")}, False))

    def test_every_competing_binding_invalidates_the_alias_even_in_other_scope(self):
        for statement in (
            "p = 1", "del p", "def f(p): pass", "def p(): pass", "class p: pass",
            "import p.mod", "from other import p", "from pkg.api import parse as p",
            "def f():\n    global p", "def f():\n    nonlocal p",
            "try: pass\nexcept Exception as p: pass", "match x:\n    case [*p]: pass",
            "match x:\n    case {'a': x, **p}: pass", "match x:\n    case p: pass",
        ):
            with self.subTest(statement=statement):
                self.assertEqual(observed(_IMPORT + "p()\n" + statement), (set(), True))

    def test_unknown_dynamic_or_conditional_binding_does_not_authorize_call(self):
        for text in ("if x:\n    from pkg.api import parse as p\np()",
                     _IMPORT + "from other import *\np()",
                     _IMPORT + "vars().update(data)\np()",
                     _IMPORT + "from builtins import globals as namespace\nnamespace().update(data)\np()",
                     _IMPORT + "globals()['p'] = x\np()",
                     _IMPORT + "exec(value)\np()"):
            with self.subTest(text=text):
                self.assertEqual(observed(text), (set(), True))

    def test_excluded_regions_are_unknown_not_calls(self):
        for body in ("f = lambda: p()", "x = [p() for i in items]", "@p()\ndef f(): pass",
                     "def f(x=p()): pass", "def f(x: p()): pass", "class T:\n    a = p()",
                     "def f():\n    def g(): return p()", "if ready:\n    p()",
                     "def f():\n    if ready: return p()", "x: p() = 3"):
            with self.subTest(body=body):
                self.assertEqual(observed(_IMPORT + body), (set(), True))


class StaticUseFlagTests(unittest.TestCase):
    def test_previous_repair_error_precedes_inapplicable_read_option(self):
        args = ["--repository", "unread", "--base", "a" * 40, "--result", "b" * 40,
                "--previous-repair", "demo.json", "--compare-direct-import-reads"]
        errors = StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as result:
            diff_coverage_command(args)
        self.assertEqual(result.exception.code, 2)
        self.assertEqual(errors.getvalue().splitlines()[-1], "project_controller diff-coverage: error: "
                         "Provide one previous repair and exact SHA-256 pin with --assess-change.")

    def test_invalid_combinations_rejected_before_io(self):
        args = ["--repository", "unread", "--base", "a" * 40, "--result", "b" * 40]
        flag = "--with-static-calls"
        direct = ["--format", "context", "--with-direct-imports"]
        for flags in ([flag], ["--format", "context", flag], [*direct, flag, flag],
                      [*direct, "--compare-direct-import-reads", flag]):
            with self.subTest(flags=flags), redirect_stderr(StringIO()), patch(
                    "project_controller.diff_coverage.LocalGit") as git, self.assertRaises(SystemExit) as result:
                try:
                    diff_coverage_command(args + flags)
                finally:
                    git.assert_not_called()
            self.assertEqual(result.exception.code, 2)


@unittest.skipUnless(inventory.GIT, "Git is required for pinned evidence")
class StaticUseCLITests(unittest.TestCase):
    def test_pinned_public_brief_preserves_literal_import_even_when_use_is_unknown(self):
        repo = inventory.DiffCoverageTests()
        repo.setUp()
        self.addCleanup(repo.doCleanups)
        repo.put("pkg/api.py", b"def parse(value): return value\n")
        repo.put("tests/test_client.py", b"from pkg.api import parse as private_alias\n"
                                         b"def test_client():\n    assert private_alias(3)\n")
        repo.put("pkg/maybe.py", b"from pkg.api import parse\ndef f(parse): return parse(1)\n")
        repo.put("pkg/ref.py", b"from pkg.api import parse\ncallback = parse\n")
        repo.put("pkg/other.py", b"from other.api import parse\nparse()\n")
        base = repo.commit()
        repo.put("pkg/api.py", b"def parse(value): return value.strip()\n")
        result = repo.commit()
        repo.put("pkg/ref.py", b"from pkg.api import parse\nparse()\n")
        repo.put("tests/test_client.py", b"")
        flags = ("--format", "context", "--with-direct-imports")
        old = repo.call(base, result, *flags)
        new = repo.call(base, result, *flags, "--with-static-calls")
        sequential = repo.call(base, result, *flags, "--direct-import-read-mode", "sequential", "--with-static-calls")
        self.assertEqual((new.returncode, new.stderr), (0, b""))
        self.assertEqual(sequential.stdout, new.stdout)
        text = new.stdout.decode()
        self.assertIn('Import: "pkg/maybe.py":1 -> "pkg.api.parse".', text)
        self.assertIn('Static reference: "pkg/ref.py":2 -> "pkg.api.parse".', text)
        self.assertIn('Syntactic call (possible test, alias): "tests/test_client.py":3 -> "pkg.api.parse".', text)
        self.assertIn("unknown files: 1", text)
        self.assertIn("not execution or test coverage", text)
        self.assertNotIn("private_alias", text)
        self.assertNotIn('"pkg/other.py"', text)
        self.assertNotIn(b"Syntactic call", old.stdout)
        self.assertNotIn(b"Static reference", old.stdout)
        self.assertLessEqual(len(("\r\n".join(text.splitlines()) + "\r\n").encode()), 4096)

    def test_parse_budget_per_selected_file_and_no_second_read_or_parse_for_aliases(self):
        repo = inventory.DiffCoverageTests()
        repo.setUp()
        self.addCleanup(repo.doCleanups)
        for i in range(60):
            repo.put(f"pkg/client_{i:02}.py", b"from pkg.api import parse as p, parse as q\np(); q()\n")
        repo.put("pkg/api.py", b"def parse(value): return value\n")
        base = repo.commit()
        repo.put("pkg/api.py", b"def parse(value): return value.strip()\n")
        result = repo.commit()
        repository = LocalGit(str(repo.root))
        tree = repository.tree(result)
        changes = repository.changes(repository.tree(base), tree)
        targets = [compare_function_file(item) for item in read_function_diffs(
            repository, changes, with_body=False, max_tokens=4096)]
        with patch("project_controller.context_imports.parse_python_source", wraps=parse_python_source) as parser:
            scan = locate_context_imports(repository, tree, targets, max_tokens=4096, static_calls=True)
        self.assertEqual((scan.scanned, scan.total, len(scan.selection), parser.call_count), (48, 61, 48, 48))
        self.assertEqual(len(scan.uses), 47)
        self.assertTrue(scan.incomplete)
        with patch("project_controller.context_imports.monotonic", return_value=repository.deadline):
            expired = locate_context_imports(repository, tree, targets, max_tokens=4096, static_calls=True)
        self.assertEqual((expired.scanned, len(expired.uses)), (0, 0))
        self.assertTrue(expired.incomplete)
        with patch("project_controller.context_imports.monotonic", side_effect=[0, 0, repository.deadline,
                                                                              repository.deadline]):
            crossed = locate_context_imports(repository, tree, targets, max_tokens=4096, static_calls=True)
        self.assertEqual((crossed.scanned, crossed.unverified, crossed.unknown_uses), (1, 1, 1))
        self.assertTrue(crossed.incomplete)
        run = repo.call(base, result, "--format", "context", "--with-direct-imports", "--with-static-calls")
        self.assertEqual(run.returncode, 0)
        self.assertIn(b"47 syntactic calls", run.stdout)
        self.assertIn(b"Omitted detail lines:", run.stdout)
        self.assertLessEqual(len(b"\r\n".join(run.stdout.splitlines()) + b"\r\n"), 4096)
