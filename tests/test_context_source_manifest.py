"""Accounting and privacy of the optional local manifest, not runtime evidence."""

import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

import test_diff_coverage as inventory

from project_controller.context_manifest import ContextPins, render_source_manifest
from project_controller.diff_coverage import diff_coverage_command
from project_controller.git_change_inventory import (
    InventoryError,
    LocalGit,
    TreePythonFile,
)

_CONTEXT = ("--format", "context", "--with-source-manifest")
_IMPORTS = "--with-direct-imports"
_CHANGED = {"filtered_path", "deleted", "unsupported_type_or_mode", "read_unavailable_or_size_limit",
            "analysis_limited", "unparseable_or_unsupported_source", "analyzed"}
_SCAN = {"filtered_path", "no_applicable_target", "target_resolution_unavailable", "omitted_file_cap", "unsupported_tree_entry",
         "not_attempted_deadline", "read_unavailable_or_size_limit", "parse_limit",
         "unparseable_or_unsupported_source", "inspected_partial", "inspected"}


@unittest.skipUnless(inventory.GIT, "Git is required for pinned evidence")
class SourceManifestTests(unittest.TestCase):
    def setUp(self):
        self.repo = inventory.DiffCoverageTests()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)

    def report(self, base, result, *flags):
        run = self.repo.call(base, result, *_CONTEXT, *flags)
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        self.assertLessEqual(len(run.stdout.rstrip(b"\r\n")) + 2, 4096)
        self.assertTrue(run.stdout.isascii())
        value = json.loads(run.stdout)
        self.assertEqual((value["schema_version"], value["kind"]), (1, "context_source_manifest"))
        self.assertEqual([value["base_commit"], value["result_commit"]], [base, result])
        for field, commit in (("base_tree", base), ("result_tree", result)):
            self.assertEqual(value[field], self.repo.git("rev-parse", commit + "^{tree}"))
        self.assertEqual((value["authorization"], value["acceptance"]), ("not_evaluated", "not_evaluated"))
        self.assertEqual(set(value["changed"]["counts"]), _CHANGED)
        self.assertEqual(sum(value["changed"]["counts"].values()), value["changed"]["total"])
        scan = value["python_scan"]
        if scan["state"] == "enumerated":
            self.assertEqual(set(scan["counts"]), _SCAN)
            self.assertEqual(sum(scan["counts"].values()), scan["total"])
        else:
            self.assertIsNone(scan["total"])
            self.assertIsNone(scan["counts"])
            self.assertIsNone(scan["target_resolution"])
        details = value["detail_rows"]
        self.assertEqual(details["shown"], len(details["rows"]))
        self.assertEqual(details["eligible"], details["shown"] + details["omitted_byte_cap"])
        self.assertEqual(details["rows"], sorted(details["rows"], key=lambda row: (row["source"], row["path"])))
        self.assertTrue(all(set(row) == {"source", "path", "reason"} for row in details["rows"]))
        return value

    def test_exact_pins_unique_reasons_and_independent_populations(self):
        self.repo.put("pkg/api.py", b"def parse(x): return x\n")
        self.repo.put("gone.py", b"obsolete = 3\n")
        self.repo.put("bad_pair.py", b"def invalid(:\n")
        self.repo.put("stable_user.py", b"from pkg.api import parse\n")
        base = self.repo.commit()
        self.repo.put("pkg/api.py", b"def parse(x): return x.strip()\n")
        self.repo.put("bad_pair.py", b"pass\n" * 4100)
        self.repo.put("ignored.dat", b"\0unexamined")
        self.repo.put("bad.py", b"\0")
        self.repo.put("secrets/private.py", b"private_marker = 38473")
        self.repo.put("huge.py", b"#" * 65537)
        self.repo.put("no_defs.py", b"x = 1")
        self.repo.put("dynamic.py", b"from pkg.api import *\n")
        (self.repo.root / "gone.py").unlink()
        result = self.repo.commit()
        self.repo.put("pkg/api.py", b"def broken(:\n")
        value = self.report(base, result, _IMPORTS)
        self.assertEqual(value["changed"]["counts"], {"filtered_path": 1, "deleted": 1, "unsupported_type_or_mode": 1,
                         "read_unavailable_or_size_limit": 1, "analysis_limited": 1,
                         "unparseable_or_unsupported_source": 1, "analyzed": 3})
        self.assertEqual(value["python_scan"]["counts"], {**dict.fromkeys(_SCAN, 0), "inspected": 3,
                         "filtered_path": 1, "read_unavailable_or_size_limit": 1, "parse_limit": 1,
                         "unparseable_or_unsupported_source": 1, "inspected_partial": 1})
        self.assertEqual((value["changed"]["total"], value["python_scan"]["total"],
                          value["detail_rows"]["eligible"]), (9, 8, 15))
        self.assertNotIn("private", json.dumps(value))
        self.assertNotIn("def parse", json.dumps(value))
        self.assertEqual(value, self.report(base, result, _IMPORTS, "--direct-import-read-mode", "sequential"))
        self.assertEqual(self.report(base, result)["python_scan"]["state"], "not_requested")

    def test_no_targets_empty_and_failed_listing_are_distinct(self):
        self.repo.put("readme.txt", b"hello")
        first = self.repo.commit()
        self.assertEqual(self.report(first, first, _IMPORTS)["python_scan"], {
            "state": "enumerated", "total": 0, "counts": dict.fromkeys(_SCAN, 0),
            "target_resolution": {"state": "no_applicable_target", "resolved_modules": 0,
                                  "ambiguous_files": 0, "unavailable_files": 0}})
        self.repo.put("pkg/plain.py", b"pass")
        self.repo.put("secret/file.py", b"pass")
        result = self.repo.commit()
        value = self.report(first, result, _IMPORTS)
        self.assertEqual(value["python_scan"]["counts"], {
            **dict.fromkeys(_SCAN, 0), "filtered_path": 1, "no_applicable_target": 1})
        self.assertEqual([row["source"] for row in value["detail_rows"]["rows"]], ["changed"])
        args = ["--repository", str(self.repo.root), "--base", first, "--result", result, *_CONTEXT, _IMPORTS]
        out = StringIO()
        with patch.object(LocalGit, "python_files", side_effect=InventoryError("internal detail")), redirect_stdout(out):
            self.assertEqual(diff_coverage_command(args), 0)
        self.assertEqual(json.loads(out.getvalue())["python_scan"], {
            "state": "unavailable", "total": None, "counts": None, "target_resolution": None})
        out, err = StringIO(), StringIO()
        with (patch.object(LocalGit, "changes", side_effect=InventoryError("private path")),
              redirect_stdout(out), redirect_stderr(err)):
            self.assertEqual(diff_coverage_command(args), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn("private path", err.getvalue())

    def trace(self, base, result, *flags):
        args = ["--repository", str(self.repo.root), "--base", base, "--result", result, *flags]
        blobs, batches, listings = [], [], []
        read, batch, listing = LocalGit.blob, LocalGit.blobs, LocalGit.python_files

        def read_one(repository, oid, limit):
            blobs.append(oid)
            return read(repository, oid, limit)

        def read_batch(repository, oids, limit):
            batches.append(oids)
            return batch(repository, oids, limit)

        def list_files(repository, tree):
            listings.append(tree)
            return listing(repository, tree)

        stream = StringIO()
        with (patch.object(LocalGit, "blob", read_one), patch.object(LocalGit, "blobs", read_batch),
              patch.object(LocalGit, "python_files", list_files), redirect_stdout(stream)):
            self.assertEqual(diff_coverage_command(args), 0)
        return blobs, batches, listings, stream.getvalue()

    def test_filtered_paths_do_not_trigger_reads_or_an_extra_read_route(self):
        for i in range(8):
            self.repo.put(f"pkg/client_{i:02}.py", f"from api import f # {i}\n".encode())
        self.repo.put("api.py", b"def f(): return 1\n")
        self.repo.put("gone.py", b"private_marker = 72\n")
        base = self.repo.commit()
        self.repo.put("api.py", b"def f(): return 2\n")
        self.repo.put("secrets/config.py", b"private_marker = 73\n")
        (self.repo.root / "gone.py").unlink()
        result = self.repo.commit()
        protected = {self.repo.git("rev-parse", base + ":gone.py"),
                     self.repo.git("rev-parse", result + ":secrets/config.py")}
        plain_reads, plain_batches, old_lists, _ = self.trace(base, result, "--format", "context", _IMPORTS)
        reads, batches, lists, raw = self.trace(base, result, *_CONTEXT, _IMPORTS)
        self.assertEqual((len(plain_batches), len(batches)), (1, 1))
        self.assertLessEqual(len(reads), len(plain_reads))
        self.assertEqual(len(batches[0]), 9)
        self.assertTrue(protected.isdisjoint([*reads, *batches[0]]))
        self.assertEqual(lists, old_lists)
        self.assertEqual(len(lists), 1)
        self.assertNotIn("secrets/", raw)
        self.assertNotIn("private_marker", raw)
        self.assertTrue(all(oid not in raw for oid in protected))
        shared_blob = self.repo.git("rev-parse", result + ":pkg/client_00.py")
        self.assertIn(shared_blob, batches[0])
        plain, batchless, listings, _ = self.trace(base, result, *_CONTEXT)
        self.assertEqual((len(plain), batchless, listings), (2, [], []))

    def test_canonical_cap_no_refill_and_detail_counts_after_utf8_escaping(self):
        self.repo.put("01/secret/private.py", b"secret_marker = 1")
        self.repo.put("api.py", b"def f(): return 1\n")
        names = [f"clients/{i:02}_пример_состав_наблюдений.py" for i in range(55)]
        for idx, path in enumerate(names):
            self.repo.put(path, f"from api import f # {idx}".encode())
        base = self.repo.commit()
        self.repo.put("api.py", b"def f(): return 2\n")
        result = self.repo.commit()
        reads, batches, _, raw = self.trace(base, result, *_CONTEXT, _IMPORTS)
        report = self.report(base, result, _IMPORTS)
        self.assertEqual(json.loads(raw), report)
        self.assertEqual(len(reads), 2)
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]), 47)
        omitted = self.repo.git("rev-parse", result + ":" + names[46])
        self.assertNotIn(omitted, batches[0])
        self.assertEqual(report["python_scan"]["counts"], {
            **dict.fromkeys(_SCAN, 0), "inspected": 47, "omitted_file_cap": 9, "filtered_path": 1})
        details = report["detail_rows"]
        self.assertEqual(details["eligible"], 48)
        self.assertGreater(details["omitted_byte_cap"], 0)
        self.assertTrue(raw.isascii())
        self.assertNotIn("secret", raw)
        self.assertNotIn(omitted, raw)

        # The next canonical row really does not fit once BOTH counters change.
        next_path = names[details["shown"] - 2]  # changed api.py, scanned api.py, then clients
        details["rows"].append({"source": "python_scan", "path": next_path, "reason": "inspected"})
        details["shown"] += 1
        details["omitted_byte_cap"] -= 1
        self.assertGreater(len(json.dumps(report, ensure_ascii=True, separators=(",", ":"))) + 2, 4096)

    def test_invalid_combinations_never_open_repository(self):
        common = ["--repository", "unread", "--base", "a" * 40, "--result", "b" * 40]
        for flags in (["--with-source-manifest"], [*_CONTEXT, "--with-source-manifest"],
                      [*_CONTEXT, _IMPORTS, "--with-static-calls"],
                      [*_CONTEXT, _IMPORTS, "--compare-direct-import-reads"],
                      [*_CONTEXT, "--direct-import-read-mode", "sequential"]):
            with (self.subTest(flags=flags), patch("project_controller.diff_coverage.LocalGit") as local,
                  redirect_stderr(StringIO()), self.assertRaises(SystemExit) as result):
                try:
                    diff_coverage_command(common + flags)
                finally:
                    local.assert_not_called()
            self.assertEqual(result.exception.code, 2)

    def test_inventory_order_deadline_and_entry_modes(self):
        self.repo.put("api.py", b"def f(): return 1")
        self.repo.put("consumer.py", b"from api import f")
        self.repo.put("01/credentials.py", b"v = 1")
        base = self.repo.commit()
        self.repo.put("api.py", b"def f(): return 2")
        self.repo.put("plain.txt", b"not python")
        result = self.repo.commit()
        repository = LocalGit(str(self.repo.root))
        pins = ContextPins(base, repository.tree(base), result, repository.tree(result))
        changes = repository.changes(pins.base_tree, pins.result_tree)
        listing = repository.python_files(pins.result_tree) + [TreePythonFile("link.py", None)]
        with patch.object(LocalGit, "python_files", return_value=listing):
            direct = render_source_manifest(repository, pins, changes, imports=True)
        with patch.object(LocalGit, "python_files", return_value=list(reversed(listing))):
            reverse = render_source_manifest(repository, pins, list(reversed(changes)), imports=True)
        self.assertEqual(direct, reverse)
        self.assertEqual(json.loads(direct)["python_scan"]["counts"], {
            **dict.fromkeys(_SCAN, 0), "inspected": 2, "filtered_path": 1, "unsupported_tree_entry": 1})
        with (patch.object(LocalGit, "python_files", return_value=listing),
              patch("project_controller.context_imports.monotonic", return_value=repository.deadline),
              patch("project_controller.context_imports._selected_blob_reader") as reads):
            expired = json.loads(render_source_manifest(repository, pins, changes, imports=True))
        reads.assert_not_called()
        self.assertEqual(expired["python_scan"]["counts"], {**dict.fromkeys(_SCAN, 0), "filtered_path": 1,
                         "unsupported_tree_entry": 1, "not_attempted_deadline": 2})

    def test_coarse_read_failure_and_filtered_duplicate_oid_only_via_permitted_path(self):
        self.repo.put("api.py", b"def f(): return 1\n")
        self.repo.put("broken.py", b"x" * 65537)
        base = self.repo.commit()
        self.repo.put("api.py", b"def f(): return 2\n")
        self.repo.put("broken.py", b"\0")
        self.repo.put("ok.py", b"from api import f\n")
        self.repo.put(".env.production", b"sensitive marker")
        self.repo.put(".ssh/same.py", b"from api import f\n")
        result = self.repo.commit()
        shared = self.repo.git("rev-parse", result + ":.ssh/same.py")
        reads, batches, _, raw = self.trace(base, result, *_CONTEXT, _IMPORTS)
        self.assertEqual(batches, [])
        self.assertEqual(reads.count(shared), 2)  # allowed ok.py in changed and scan, not two paths in either
        self.assertNotIn(".ssh", raw)
        self.assertNotIn(".env", raw)
        report = json.loads(raw)
        self.assertEqual(report["changed"]["counts"]["filtered_path"], 2)
        self.assertEqual(report["changed"]["counts"]["read_unavailable_or_size_limit"], 1)
        self.assertEqual(report["python_scan"]["counts"]["unparseable_or_unsupported_source"], 1)

    def test_new_mode_parse_error_does_not_echo_user_value(self):
        run = self.repo.call("a" * 40, "b" * 40, "--with-source-manifest", "--format", "hidden-input-value")
        self.assertEqual((run.returncode, run.stdout), (2, b""))
        self.assertNotIn(b"hidden-input-value", run.stderr)

    def test_only_ambiguous_target_is_not_a_proven_absence(self):
        self.repo.put("pkg/api.py", b"def parse(): return 1\n")
        self.repo.put("pkg/api/__init__.py", b"pass\n")
        self.repo.put("client.py", b"from pkg.api import parse\n")
        base = self.repo.commit()
        self.repo.put("pkg/api.py", b"def parse(): return 2\n")
        result = self.repo.commit()
        direct = self.repo.call(base, result, "--format", "context", _IMPORTS)
        self.assertIn(b"ambiguous targets: 1", direct.stdout)
        value = json.loads(self.repo.call(base, result, *_CONTEXT, _IMPORTS).stdout)
        scan = value["python_scan"]
        self.assertEqual(scan.get("target_resolution"), {"state": "unresolved", "resolved_modules": 0,
                                                        "ambiguous_files": 1, "unavailable_files": 0})
        self.assertEqual((scan["total"], sum(scan["counts"].values())), (3, 3))
        self.assertEqual(scan["counts"]["target_resolution_unavailable"], 3)
        self.assertEqual(scan["counts"]["no_applicable_target"], 0)
        self.assertFalse(any(row["source"] == "python_scan" for row in value["detail_rows"]["rows"]))

    def test_resolved_module_does_not_hide_other_ambiguous_and_unavailable_targets(self):
        self.repo.put("pkg/api.py", b"def parse(): return 1\n")
        self.repo.put("pkg/api/__init__.py", b"pass\n")
        self.repo.put("other.py", b"def run(): return 1\n")
        self.repo.put("broken.py", b"pass\n")
        self.repo.put("client.py", b"from other import run\n")
        base = self.repo.commit()
        self.repo.put("pkg/api.py", b"def parse(): return 2\n")
        self.repo.put("other.py", b"def run(): return 2\n")
        self.repo.put("broken.py", b"invalid syntax (:\n")
        result = self.repo.commit()
        direct = self.repo.call(base, result, "--format", "context", _IMPORTS)
        self.assertIn(b"ambiguous targets: 1; unavailable targets: 1", direct.stdout)
        value = json.loads(self.repo.call(base, result, *_CONTEXT, _IMPORTS).stdout)
        scan = value["python_scan"]
        self.assertEqual(scan.get("target_resolution"), {"state": "partial", "resolved_modules": 1,
                                                        "ambiguous_files": 1, "unavailable_files": 1})
        self.assertEqual((scan["total"], sum(scan["counts"].values())), (5, 5))
        self.assertEqual(scan["counts"]["inspected"], 4)
        self.assertEqual(scan["counts"]["unparseable_or_unsupported_source"], 1)
        self.assertEqual(scan["counts"]["target_resolution_unavailable"], 0)
