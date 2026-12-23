"""Public checks for the selected-file projection of one bounded Git observation."""

import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

import test_diff_coverage as inventory

from project_controller.diff_coverage import diff_coverage_command
from project_controller.git_change_inventory import _run_git

FLAGS = ("--format", "context", "--with-direct-imports")
SELECTED = "pkg/target.py"


@unittest.skipUnless(inventory.GIT, "Git is required for pinned change context")
class ContextFocusTests(unittest.TestCase):
    def setUp(self):
        self.repo = inventory.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)

    def crowd(self):
        names = [f"pkg/a{i:02}.py" for i in range(16)] + [SELECTED]
        for path, target in (("x.py", "a00"), ("tests/test_x.py", "a00"),
                             ("consumer_target.py", "target"), ("tests/test_consumer_target.py", "target")):
            self.repo.put(path, f"from pkg.{target} import f0\n".encode())
        def put(value):
            for name in names:
                self.repo.put(name, "".join(f"def f{n}():\n    return {value}\n" for n in range(4)).encode())
        put(1)
        self.base = self.repo.commit()
        put(2)
        self.result = self.repo.commit()

    def call(self, *flags, code=0):
        obs = self.repo.call(self.base, self.result, *FLAGS, *flags)
        self.assertEqual((obs.returncode, obs.stderr), (code, b""), obs.stdout)
        text = obs.stdout.decode().replace("\r\n", "\n")
        self.assertLessEqual(len(text.replace("\n", "\r\n").encode()), 4096)
        return text

    def focus(self, label=SELECTED, *, compare=False, code=0):
        args = ["--focus-file", label]
        if compare:
            args.append("--compare-context-focus")
        text = self.call(*args, code=code)
        return json.loads(text) if compare else text

    def test_real_crowded_brief_hides_six_rows_that_the_file_view_shows(self):
        self.crowd()
        general, brief, measurement = self.call(), self.focus(), self.focus(compare=True)
        for token in ('"pkg/target.py": "f0"', '"pkg/target.py": "f1"', '"pkg/target.py": "f2"',
                      '"pkg/target.py": "f3"', '"consumer_target.py":1', '"tests/test_consumer_target.py":1'):
            self.assertNotIn(token, general)
            self.assertIn(token, brief)
        self.assertNotIn('"x.py"', brief)
        self.assertEqual((measurement["general"]["visible"], measurement["focused"]["visible"]),
                         ({"definitions": 0, "imports": 0, "possible_tests": 0},
                          {"definitions": 4, "imports": 1, "possible_tests": 1}))
        for key, actual in (("general", general), ("focused", brief)):
            self.assertEqual(measurement[key]["crlf_bytes"], len(actual.replace("\n", "\r\n").encode()))
        self.assertEqual(measurement["scan"]["inspected"], 21)
        self.assertEqual(measurement["acceptance"], "not_evaluated")
        self.repo.put(SELECTED, b"not python!")
        self.repo.put("tests/test_consumer_target.py", b"from pkg.a00 import f1")
        self.assertEqual(brief, self.focus())
        self.assertEqual(measurement, self.focus(compare=True))

    def test_both_arms_observe_exactly_the_ordinary_git_reads(self):
        self.crowd()
        def trace(extra):
            args = ["--repository", str(self.repo.root), "--base", self.base, "--result", self.result, *FLAGS, *extra]
            with redirect_stdout(StringIO()), patch("project_controller.git_change_inventory._run_git",
                                                    wraps=_run_git) as observed:
                self.assertEqual(diff_coverage_command(args), 0)
                return [(call.args[2], call.args[3], call.kwargs) for call in observed.call_args_list]
        ordinary = trace(())
        self.assertTrue(ordinary)
        for extra in (("--focus-file", SELECTED), ("--focus-file", SELECTED, "--compare-context-focus")):
            self.assertEqual(trace(extra), ordinary)

    def setup_one(self, before, after, extras=None):
        self.repo.put(SELECTED, before)
        for label, data in (extras or {}).items():
            self.repo.put(label, data)
        self.base = self.repo.commit()
        self.repo.put(SELECTED, after)
        self.result = self.repo.commit()

    def test_only_exact_resolved_target_excludes_namesakes_and_removed_imports(self):
        old = b"def parse(): return 0\ndef retired(): return 1\n"
        new = b"def parse(): return 2\ndef parse_long(): return 0\n"
        self.setup_one(old, new, {
            "pkg/target_extra.py": b"def parse(): return 1",
            "x.py": b"from pkg.target import parse as p\nfrom pkg.target import parse_long\n",
            "decoy.py": b"from pkg.target_extra import parse\nfrom pkg.target import retired\n",
            "tests/test_x.py": b"from pkg.target import parse",
        })
        doc = self.focus(compare=True)
        self.assertEqual(doc["target"], "resolved")
        self.assertEqual(doc["observed"], {"definitions": 3, "imports": 2, "possible_tests": 1})
        text = self.focus()
        self.assertIn('"retired" (removed; before line 2; after line -)', text)
        self.assertNotIn("decoy", text)
        self.assertIn(' -> "pkg.target.parse_long".', text)

    def test_ambiguous_module_and_unavailable_source_do_not_fabricate_related_rows(self):
        before, after = b"def guess(): return 0", b"def guess(): return 1"
        self.setup_one(before, after, {"pkg/target/__init__.py": before, "client.py": b"from pkg.target import guess"})
        doc = self.focus(compare=True, code=4)
        self.assertEqual((doc["target"], doc["scan"]["ambiguous"], doc["observed"]["imports"]),
                         ("ambiguous_module", 1, 0))
        self.repo.put(SELECTED, b"def (")
        self.result = self.repo.commit()
        doc = self.focus(compare=True, code=4)
        self.assertEqual(doc["target"], "unavailable_target")
        self.assertNotEqual(doc["definitions"], "compared")

    def test_moved_definition_keeps_before_and_after_paths_separate(self):
        self.repo.put(SELECTED, b"def moved(): return 1")
        self.repo.put("client.py", b"from pkg.target import moved")
        self.base = self.repo.commit()
        self.repo.put("pkg/moved.py", b"def moved(): return 1")
        (self.repo.root / SELECTED).unlink()
        self.repo.put("client.py", b"from pkg.moved import moved")
        self.result = self.repo.commit()
        old = self.focus(compare=True)
        self.assertEqual((old["target"], old["observed"]["definitions"], old["observed"]["imports"]),
                         ("no_result_side_top_level_changes", 1, 0))
        moved = self.focus("pkg/moved.py", compare=True)
        self.assertEqual((moved["target"], moved["observed"]["imports"]), ("resolved", 1))
        self.assertNotIn("client.py", self.focus())

    def test_scan_cap_is_still_unknown_and_no_extra_selected_importer_is_opened(self):
        extras = {f"a{i:02}.py": b"pass" for i in range(50)}
        extras["zzz.py"] = b"from pkg.target import parse"
        self.setup_one(b"def parse(): return 1", b"def parse(): return 2", extras)
        doc = self.focus(compare=True, code=4)
        self.assertEqual((doc["scan"]["inspected"], doc["scan"]["total"], doc["observed"]["imports"]), (48, 52, 0))
        self.assertIn("Uninspected files may contain additional links", self.focus(code=4))

    def test_unicode_truncation_and_hidden_importers_never_expose_private_labels(self):
        names = ["ф" * 25 + str(i) for i in range(48)]
        def source(n):
            return "".join(f"def {name}(): return {n}\n" for name in names).encode()
        hint = f"from pkg.target import {names[0]}".encode()
        self.setup_one(source(0), source(1), {"x.py": hint, "tests/test_x.py": hint, "secrets/PRIVATE.py": hint,
                                            "tests/.hidden/test_PRIVATE.py": hint})
        doc = self.focus(compare=True)
        self.assertGreater(doc["focused"]["omitted"]["definitions"], 0)
        self.assertGreater(doc["focused"]["visible"]["definitions"], 0)
        for key in ("imports", "possible_tests"):
            self.assertEqual((doc["observed"][key], doc["focused"]["visible"][key],
                              doc["focused"]["omitted"][key]), (2, 1, 1))
        brief = self.focus()
        self.assertIn('\\u0444', brief)
        self.assertNotIn("PRIVATE", brief)
        self.assertNotIn("PRIVATE", json.dumps(doc))
        self.assertNotIn("return 1", brief)
        self.assertEqual(doc["focused"]["crlf_bytes"], len(brief.replace("\n", "\r\n").encode()))

    def test_unavailable_tree_does_not_turn_into_empty_or_known_absence(self):
        self.setup_one(b"def parse(): return 1", b"def parse(): return 2")
        args = ["--repository", str(self.repo.root), "--base", self.base, "--result", self.result,
                *FLAGS, "--focus-file", SELECTED, "--compare-context-focus"]
        stream = StringIO()
        with redirect_stdout(stream), patch("project_controller.context_imports.LocalGit.python_files",
                                            side_effect=ValueError("temporary")):
            self.assertEqual(diff_coverage_command(args), 4)
        doc = json.loads(stream.getvalue())
        self.assertEqual((doc["scan"]["listing"], doc["scan"]["total"], doc["target"]),
                         ("unavailable", None, "unavailable_target"))
        self.assertEqual(doc["observed"]["definitions"], 1)

    def test_invalid_args_are_private_and_rejected_before_io_nonmember_before_blobs(self):
        self.crowd()
        args = ["--repository", str(self.repo.root), "--base", self.base, "--result", self.result]
        for extra in ((*FLAGS, "--focus-file", "secrets/PRIVATE.py"), (*FLAGS, "--focus-file", "../PRIVATE.py"),
                      (*FLAGS, "--compare-context-focus"), ("--focus-file", SELECTED),
                      (*FLAGS, "--focus-file", SELECTED, "--with-static-calls"),
                      (*FLAGS, "--focus-file", SELECTED, "--with-source-manifest"),
                      (*FLAGS, "--focus-file", SELECTED, "--direct-import-read-mode", "sequential"),
                      (*FLAGS, "--focus-file", SELECTED, "--focus-file", SELECTED)):
            error = StringIO()
            with (self.subTest(extra=extra), redirect_stderr(error),
                  patch("project_controller.diff_coverage.LocalGit") as git, self.assertRaises(SystemExit) as exc):
                diff_coverage_command([*args, *extra])
            self.assertEqual(exc.exception.code, 2)
            self.assertNotIn("PRIVATE", error.getvalue())
            git.assert_not_called()
        out = StringIO()
        with redirect_stdout(out), patch("project_controller.context_focus.observe_change_context") as observe:
            self.assertEqual(diff_coverage_command([*args, *FLAGS, "--focus-file", "other.py"]), 4)
        observe.assert_not_called()
        self.assertEqual(json.loads(out.getvalue())["state"], "not_in_change_inventory")

    def test_comparison_counts_visible_legacy_links_even_when_focus_omits_their_labels(self):
        target = b"from pkg.target import parse"
        self.setup_one(b"def parse(): return 1", b"def parse(): return 2",
                       {"tests/.fixtures/test_data.py": target, "use.py": target})
        general = self.call()
        brief = self.focus()
        doc = self.focus(compare=True)
        for category, prefix in (("possible_tests", "Possible test:"), ("imports", "Import:")):
            visible = [line for line in general.splitlines()
                       if line.startswith(prefix) and line.endswith('-> "pkg.target.parse".')]
            self.assertEqual(len(visible), 1)
            self.assertEqual(doc["general"]["visible"][category], len(visible))
            self.assertEqual(doc["general"]["omitted"][category], 0)
        self.assertEqual((doc["focused"]["visible"]["possible_tests"], doc["focused"]["omitted"]["possible_tests"]),
                         (0, 1))
        self.assertEqual(doc["focused"]["visible"]["imports"], 1)
        self.assertNotIn(".fixtures", brief)
        self.assertNotIn(".fixtures", json.dumps(doc))
