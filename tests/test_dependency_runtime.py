"""Public opt-in observation against a disposable, explicitly committed test."""

import json
import unittest
from unittest.mock import patch

import test_diff_coverage as fixtures
from test_plan_local import run_cli

from project_controller.git_change_inventory import LocalGit, git_blob_digest

TEST = "tests/test_sample.py"
SOURCE = "pkg/core.py"
CODE = b"def target(value):\n    return value\n\ndef untouched():\n    pass\n"
BODY = b"""from pkg.core import target as alias
import os

def test_one():
    value = 'private_fixture'
    print(value)
    os.write(2, value.encode())
    for i in range(3):
        assert alias(value) == value

def test_other():
    assert False
"""


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.repo = fixtures.new_diff_repository(self)
        self.repo.put(SOURCE, CODE)
        self.repo.put(TEST, BODY)
        self.commit = self.repo.commit()

    def observe(self, name="test_one", *extra):
        return run_cli("dependency-observe", "--repository", self.repo.root, "--commit", self.commit,
                       "--trusted-test", TEST, name, "--source", SOURCE, *extra)

    def test_exact_pins_count_alias_without_reading_worktree_or_disclosing_values(self):
        self.repo.put(TEST, b"assert False")
        self.repo.put(SOURCE, b"assert False")
        calls = []
        read = LocalGit._read

        def track(repo, args, *rest, **kwargs):
            calls.append(args[0])
            return read(repo, args, *rest, **kwargs)

        with patch.object(LocalGit, "_read", track):
            status, out, err = self.observe()
        self.assertEqual((status, err), (0, ""))
        self.assertNotIn("private_fixture", out)
        self.assertNotIn(str(self.repo.root), out)
        report = json.loads(out)
        self.assertEqual(report["commit"], self.commit)
        self.assertEqual(report["loaded"], {p: git_blob_digest(b).hex() for p, b in ((SOURCE, CODE), (TEST, BODY))})
        self.assertEqual(calls.count("ls-tree"), 1)
        self.assertEqual(report["coverage"]["other_threads"], "unobserved")
        self.assertFalse(report["absence_refutes"])
        edge, = report["calls"]
        self.assertEqual((edge["caller"], edge["line"], edge["count"]), (TEST, 9, 3))
        self.assertEqual((edge["target"], edge["definition"], edge["name"]), (SOURCE, 1, "target"))

    def test_failures_and_ambiguous_requests_never_emit_facts(self):
        for name, flags in (("test_other", []), ("test_unknown", []), ("test_one", ["--source", SOURCE]),
                            ("test_one", ["--trusted-test", TEST, "test_other"]),
                            ("test_one", ["--source", "../missing.py"]), ("test_one", ["--source", "absent.py"])):
            with self.subTest(name=name, flags=flags):
                status, out, err = self.observe(name, *flags)
                self.assertNotEqual(status, 0)
                self.assertEqual(out, "")
                self.assertNotIn("private_fixture", err)

    def replace_test(self, body):
        self.repo.put(TEST, body)
        self.commit = self.repo.commit()

    def test_only_selected_body_and_real_code_objects_on_current_thread(self):
        self.replace_test(b"""from pkg.core import target
import unittest, threading, os
target(1)

class Case(unittest.TestCase):
    def setUp(self):
        target(2)
    def test_one(self):
        self.assertNotIn('PC_PRIVATE_FIXTURE', os.environ)
        t = threading.Thread(target=lambda: target(3))
        t.start()
        t.join()
        fake = {}
        exec(compile('def target(value):\\n    return value\\n', 'pkg/core.py', 'exec'), fake)
        fake['target'](4)
    def tearDown(self):
        target(5)
""")
        with patch.dict("os.environ", {"PC_PRIVATE_FIXTURE": "private_fixture"}):
            status, out, err = self.observe("Case.test_one")
        self.assertEqual((status, err), (0, ""))
        self.assertEqual(json.loads(out)["calls"], [])

    def test_reject_stale_selection_before_execution_and_changed_head_afterwards(self):
        for heads in (["1" * 40], [self.commit, "1" * 40], [self.commit, self.commit, "1" * 40]):
            with (patch.object(LocalGit, "head_commit", side_effect=heads),
                  patch("project_controller.dependency_runtime._worker", return_value=json.dumps([[TEST], []])) as worker):
                self.assertEqual(self.observe()[:2], (2, ""))
                self.assertEqual(worker.call_count, int(len(heads) == 3))

    def test_whole_request_fails_on_oversize_or_incomplete_protocol(self):
        for result in (b"", b"[]", b'[["tests/test_sample.py"],[["unknown",1,1,"unknown",1,"fn",1]]]',
                       b'[["unselected.py"],[]]'):
            with patch("project_controller.dependency_runtime._worker", return_value=result):
                self.assertEqual(self.observe()[:2], (2, ""))
        self.repo.put(SOURCE, b" " * 65537)
        self.commit = self.repo.commit()
        with patch("project_controller.dependency_runtime._worker") as worker:
            self.assertEqual(self.observe()[:2], (2, ""))
            worker.assert_not_called()

    def test_reject_coroutine_skip_profile_loss_and_excess_edges(self):
        self.replace_test(b"""import sys, unittest
from pkg.core import target

async def test_async():
    pass

def test_loss():
    sys.setprofile(None)

class Case(unittest.TestCase):
    def test_skipped(self):
        self.skipTest('private_fixture')

def test_limit():
""" + b"    target(0)\n" * 129)
        for name in ("test_async", "test_loss", "Case.test_skipped", "test_limit"):
            with self.subTest(name=name):
                self.assertEqual(self.observe(name)[:2], (2, ""))

    def test_one_literal_lookup_requires_exact_regular_membership(self):
        git = LocalGit(str(self.repo.root))
        row = b"100644 blob " + b"a" * 40 + b"\t"
        first, second = row + b"a.py\0", row + b"b.py\0"
        for raw in (first, first * 2, first + second[:-1], first + second.replace(b"b.py", b"c.py"),
                    first + second.replace(b"100644", b"120000")):
            with patch.object(git, "_read", return_value=raw), self.assertRaises(ValueError):
                git.regular_blobs_at("a" * 40, ("a.py", "b.py"))

    def test_native_callback_is_python_frame_evidence_only(self):
        self.replace_test(b"from pkg.core import target\ndef test_one():\n    sorted([2, 1], key=target)\n")
        status, out, _ = self.observe()
        self.assertEqual(status, 0)
        report = json.loads(out)
        self.assertEqual(report["relation"], "adjacent_python_frames")
        self.assertEqual(report["calls"][0]["count"], 2)

    def test_partial_import_and_unsupported_group_fixtures_are_not_success(self):
        self.repo.put("pkg/bad.py", b"raise ImportError\n")
        self.replace_test(b"""def test_one():
    try:
        import pkg.bad
    except ImportError:
        pass
""")
        self.assertEqual(self.observe("test_one", "--source", "pkg/bad.py")[:2], (2, ""))
        for fixture in ("def setUpModule(): raise unittest.SkipTest('skip')",
                        "    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('skip')"):
            self.replace_test(("import unittest\nclass Case(unittest.TestCase):\n"
                               "    def test_one(self): pass\n" + fixture + "\n").encode())
            self.assertEqual(self.observe("Case.test_one")[:2], (2, ""))
