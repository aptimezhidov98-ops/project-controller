"""Public CLI checks for the local Git change inventory and scoped evidence."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from functools import cached_property
from pathlib import Path

import test_gate_local as gate_fixture
from test_quality_python import FILE, TASK, raw, sha

from project_controller.git_change_inventory import ChangedPath

ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which("git")


def call_diff_coverage(root, base, result, *extra):
    return subprocess.run((sys.executable, "-B", "-m", "project_controller", "diff-coverage",
                           "--repository", str(root), "--base", base, "--result", result,
                           *map(str, extra)), cwd=ROOT, capture_output=True, timeout=15, check=False)


def new_diff_repository(owner):
    repo = DiffCoverageTests()
    owner.addCleanup(repo.doCleanups)
    repo.setUp()
    return repo


class ChangedPathTests(unittest.TestCase):
    def test_regular_modification_is_independent_of_python_review(self):
        for path, status, old, new, regular, review in (
            ("x.py", "modified", "100644", "100644", True, True),
            ("my-app.py", "modified", "100755", "100755", True, True),
            ("x.ts", "modified", "100644", "100644", True, False),
            ("x.PY", "modified", "100755", "100755", True, False),
            ("x.py", "modified", "100644", "100755", False, False),
            ("x.py", "modified", "120000", "120000", False, False),
            ("x.py", "modified", "160000", "160000", False, False),
            ("x.py", "added", "000000", "100644", False, False),
            ("x.py", "deleted", "100644", "000000", False, False),
            ("x.py", "type_changed", "100644", "120000", False, False),
        ):
            with self.subTest(path=path, status=status, old=old, new=new):
                result = "a" if (old, new) == ("100644", "100755") else "b"
                change = ChangedPath(path, status, old, new, "a" * 40, result * 40)
                self.assertEqual(change.is_regular_modification, regular)
                self.assertEqual(change.supports_file_review, review)


class LazyDiffRepository:
    """Each test gets its own real repository only if it reads or writes one."""

    @cached_property
    def repo(self):
        repo = new_diff_repository(self)
        self.addCleanup(self.__dict__.pop, "repo", None)
        return repo


@unittest.skipUnless(GIT, "Git is required for local change coverage")
class DiffCoverageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.test")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args):
        return subprocess.check_output((GIT, "-C", str(self.root), *args), timeout=10).decode().strip()

    def put(self, path, data):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "--no-gpg-sign", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def call(self, base, result, *extra):
        return call_diff_coverage(self.root, base, result, *extra)

    def report(self, base, result, *extra):
        run = self.call(base, result, *extra)
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        report = json.loads(run.stdout)
        self.assertEqual((report["base_commit"], report["result_commit"]), (base, result))
        self.assertEqual((report["acceptance"], report["authorization"]),
                         ("not_evaluated", "not_evaluated"))
        return report

    def test_exact_pins_list_all_paths_without_using_the_working_tree(self):
        self.put("changed.txt", b"before")
        self.put("delete.txt", b"removed")
        self.put("rename.txt", b"same bytes")
        base = self.commit()
        self.put("changed.txt", b"after")
        self.put("new file.txt", b"new")
        (self.root / "delete.txt").unlink()
        (self.root / "rename.txt").rename(self.root / "renamed.txt")
        result = self.commit()
        self.put("uncommitted.txt", b"ignore")
        before = self.git("status", "--porcelain")
        report = self.report(base, result)
        self.assertEqual(report, self.report(base, result))
        self.assertEqual(before, self.git("status", "--porcelain"))
        self.assertEqual((report["base_tree"], report["result_tree"]),
                         (self.git("rev-parse", base + "^{tree}"), self.git("rev-parse", result + "^{tree}")))
        self.assertEqual([(row["path"], row["status"]) for row in report["changes"]], [
            ("changed.txt", "modified"), ("delete.txt", "deleted"), ("new file.txt", "added"),
            ("rename.txt", "deleted"), ("renamed.txt", "added"),
        ])
        self.assertTrue(all(row["coverage"] == "unverified" for row in report["changes"]))
        self.assertEqual(self.report(base, base)["changes"], [])

    def test_mixed_regular_changes_keep_distinct_evidence_requirements(self):
        paths = ("app.py", "app.ts", "config.json")
        for path in paths:
            self.put(path, b"1")
        base = self.commit()
        for path in paths:
            self.put(path, b"2")
        rows = self.report(base, self.commit())["changes"]
        self.assertEqual([(r["path"], r["coverage"], r["reason"]) for r in rows], [
            ("app.py", "unverified", "missing_file_evidence"),
            ("app.ts", "unverified", "change_outside_single_file_gate"),
            ("config.json", "unverified", "change_outside_single_file_gate"),
        ])

    def test_non_commit_or_abbreviated_pins_do_not_produce_an_inventory(self):
        self.put("file.txt", b"example")
        revision = self.commit()
        tree = self.git("rev-parse", revision + "^{tree}")
        for pin in (revision[:10], tree, "0" * 40, "HEAD"):
            with self.subTest(pin=pin):
                run = self.call(pin, revision)
                self.assertIn(run.returncode, (1, 2))
                self.assertEqual(run.stdout, b"")

    def test_replacement_refs_do_not_substitute_a_different_committed_tree(self):
        self.put("file.txt", b"before")
        base = self.commit()
        self.put("file.txt", b"after")
        result = self.commit()
        expected = self.report(base, result)
        self.git("replace", result, base)
        self.assertEqual(self.report(base, result), expected)

    def test_excess_paths_fail_closed_instead_of_printing_a_partial_result(self):
        self.put("initial.txt", b"initial")
        base = self.commit()
        for i in range(256):
            self.put(f"item-{i:03}.txt", b"new")
        result = self.commit()
        self.assertEqual(len(self.report(base, result)["changes"]), 256)
        self.put("one-more.txt", b"new")
        too_many = self.call(base, self.commit())
        self.assertEqual((too_many.returncode, too_many.stdout), (1, b""))

    def test_only_exact_blob_pair_and_current_tree_can_reuse_scoped_review(self):
        self.put(FILE, gate_fixture.ORIGINAL)
        self.put("deleted.txt", b"not in scope")
        base = self.commit()
        self.put(FILE, gate_fixture.CLEAR)
        (self.root / "deleted.txt").unlink()
        result = self.commit()
        tree = self.git("rev-parse", result + "^{tree}")
        gate = gate_fixture.GateLocalTests()
        gate.setUp()
        self.addCleanup(gate.doCleanups)
        gate.fixture()
        gate.task["result"]["tree"] = tree
        gate.task["review"]["tree"] = tree
        plan_pin = gate.write_plan()
        manifest = gate.directory / "manifest.json"
        files = {key: str(gate.paths[key]) for key in ("policy", "original", "candidate")}
        data = raw({"schema_version": 1, "project": "demo", "tasks": {TASK: {"label": FILE, **files}}})
        manifest.write_bytes(data)
        flags = ("--reviewed-plan", gate.paths["plan"], "--reviewed-plan-sha256", plan_pin,
                 "--required-quality", manifest, "--required-quality-sha256", sha(data))
        rows = {row["path"]: row["coverage"] for row in self.report(base, result, *flags)["changes"]}
        self.assertEqual(rows, {FILE: "verified_for_scope", "deleted.txt": "unverified"})
        forged = raw({"schema_version": 1, "project": "demo", "tasks": {TASK: {"verdict": "passed"}}})
        manifest.write_bytes(forged)
        invalid = self.call(base, result, *flags[:-1], sha(forged))
        self.assertEqual((invalid.returncode, invalid.stdout), (1, b""))
        manifest.write_bytes(data)

        gate.paths["candidate"].write_bytes(b"import other\n")
        rows = self.report(base, result, *flags)["changes"]
        self.assertTrue(all(row["coverage"] == "unverified" for row in rows))
        gate.paths["candidate"].write_bytes(gate_fixture.CLEAR)
        self.put("new.txt", b"new result tree")
        newer = self.commit()
        self.assertTrue(all(row["coverage"] == "unverified"
                            for row in self.report(base, newer, *flags)["changes"]))
        self.put(FILE, b"import different_base\n")
        alternate = self.commit()
        wrong_base = {row["path"]: row["reason"] for row in self.report(alternate, result, *flags)["changes"]}
        self.assertEqual(wrong_base[FILE], "git_blob_mismatch")

    def test_mode_and_link_type_changes_are_unverified_without_following_targets(self):
        for file in ("mode.py", "link.py"):
            self.put(file, b"missing-target")
        base = self.commit()
        # Insert mode bits directly so this fixture works without Windows symlink permission.
        oid = self.git("rev-parse", base + ":link.py")
        self.git("update-index", "--cacheinfo", f"120000,{oid},link.py")
        self.git("update-index", "--cacheinfo", f"100755,{oid},mode.py")
        self.git("commit", "--no-gpg-sign", "-qm", "change Git modes")
        rows = self.report(base, self.git("rev-parse", "HEAD"))["changes"]
        self.assertEqual([(row["path"], row["status"], row["coverage"]) for row in rows], [
            ("link.py", "type_changed", "unverified"), ("mode.py", "modified", "unverified"),
        ])
