"""Changed-first is a different bounded sample, never a new evidence or coverage mode."""

import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

import test_diff_coverage as inventory

from project_controller.context_imports import _select_scan_files
from project_controller.diff_coverage import diff_coverage_command
from project_controller.git_change_inventory import LocalGit, TreePythonFile

_PREF = "--prefer-changed-importers"
_DIRECT = ("--format", "context", "--with-direct-imports")
_MARKER = "selection: changed-first"


class ChangedImporterOptionTests(unittest.TestCase):
    def test_only_the_plain_direct_import_context_accepts_the_flag_once_before_git(self):
        pins = ["--repository", "unused", "--base", "a" * 40, "--result", "b" * 40]
        bad = (("--with-source-manifest",), ("--with-source-manifest", "--manifest-page", "first"),
               ("--manifest-page", "first"), ("--focus-file", "api.py"), ("--compare-context-focus",),
               ("--with-static-calls",), ("--compare-direct-import-reads",), ("--context-parse-reuse", "off"),
               ("--compare-context-parse-reuse",), ("--direct-import-read-mode", "sequential"),
               ("--compare-complexity",), ("--assess-change",), ("--unknown-mode",), (_PREF,),
               ("--with-direct-imports",), ("--format", "context"))
        invalid = [(_PREF,), ("--format", "context", _PREF), ("--with-direct-imports", _PREF),
                   (*_DIRECT, _PREF + "=yes"), *[(*_DIRECT, _PREF, *extra) for extra in bad]]
        for flags in invalid:
            with self.subTest(flags=flags):
                with (redirect_stderr(StringIO()), redirect_stdout(StringIO()) as out,
                      patch("project_controller.git_change_inventory._run_git") as git, self.assertRaises(SystemExit) as exc):
                    diff_coverage_command([*pins, *flags])
                self.assertEqual((exc.exception.code, out.getvalue()), (2, ""))
                git.assert_not_called()

    def test_priority_does_not_change_limits_tie_breaks_or_presentation(self):
        tests = [TreePythonFile(f"tests/test_{n:02}.py", None) for n in range(60)]
        code = [TreePythonFile(f"src/m{n:02}.py", None) for n in range(60)]
        for files, changed, expected in (
                ([], [], []), (code[:10] + tests[:5], [code[9], tests[4]], tests[:5] + code[:10]),
                (tests, tests[9:], tests[9:57]), (code, code[9:], code[9:57]),
                (tests + code[:10], [tests[-1]], tests[:37] + tests[-1:] + code[:10]),
                (tests[:10] + code, [code[-1]], tests[:10] + code[:37] + code[-1:]),
                (tests + code, tests[30:] + code[30:], tests[30:54] + code[30:54])):
            with self.subTest(sizes=(len(files), len(changed))):
                paths = frozenset(f.path for f in changed)
                self.assertEqual(_select_scan_files(files, preferred_paths=paths), expected)
                self.assertEqual(_select_scan_files(files[::-1], preferred_paths=paths), expected)


@unittest.skipUnless(inventory.GIT, "Git is required for pinned changed-importer context")
class ChangedImporterBriefTests(inventory.LazyDiffRepository, unittest.TestCase):
    def brief(self, base, result, *extra):
        run = self.repo.call(base, result, *_DIRECT, *extra)
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        return run.stdout.decode().replace("\r\n", "\n")

    def test_pinned_late_changes_displace_early_unchanged_files_only_in_their_groups(self):
        imp = b"from api import f\n"
        late, decoy, test = "zz/z/use.py", "zz/a/use.py", "tests/test_zz.py"
        for n in range(24):
            self.repo.put(f"pkg/m{n:02}.py", imp if n == 22 else b"pass")
            self.repo.put(f"tests/test_{n:02}.py", imp if n == 23 else b"pass")
        self.repo.put(decoy, imp)
        self.repo.put("api.py", b"def f(): return 1")
        base = self.repo.commit()
        self.repo.put(late, imp)
        self.repo.put(test, imp)
        self.repo.put("api.py", b"def f(): return 2")
        result = self.repo.commit()
        self.repo.put(late, b"# dirty")
        self.repo.put(test, b"# dirty")
        self.repo.put(decoy, b"# dirty")
        old = self.brief(base, result)
        new = self.brief(base, result, _PREF)
        for text, paths in ((old, ("tests/test_23.py", "pkg/m22.py")), (new, (test, late))):
            self.assertEqual([line for line in text.splitlines() if ' -> ' in line], [
                f'Possible test: "{paths[0]}":1 -> "api.f".', f'Import: "{paths[1]}":1 -> "api.f".'])
            self.assertIn("48 of 52 Python files inspected", text)
            self.assertIn("incomplete", text)
        self.assertNotIn(_MARKER, old)
        self.assertIn(_MARKER, new)

    def test_redacted_changed_importer_and_truncated_details_stay_bounded(self):
        self.repo.put("api.py", b"def f(): pass")
        base = self.repo.commit()
        self.repo.put("api.py", "".join(f"def long_definition_{i:02}(): pass\n" for i in range(50)).encode())
        sensitive = "00_token_fixture.py"
        self.repo.put(sensitive, b"from api import long_definition_00\n# private_value_123")
        result = self.repo.commit()
        text = self.brief(base, result, _PREF)
        self.assertIn(_MARKER, text)
        self.assertIn("Omitted detail lines:", text)
        self.assertIn("- [name omitted] (added)", text)
        self.assertLessEqual(len(text.replace("\n", "\r\n").encode()), 4096)
        for redacted in (sensitive, "private_value_123", self.repo.git("rev-parse", f"{result}:{sensitive}")):
            self.assertNotIn(redacted, text)

    def test_filtered_change_does_not_add_its_oid_to_the_importer_read_batch(self):
        for n in range(50):
            self.repo.put(f"c{n:02}.py", f"# {n}".encode())
        self.repo.put("api.py", b"def f(): pass")
        base = self.repo.commit()
        self.repo.put("api.py", b"def f(): return 1")
        self.repo.put("z/private_keys/hidden.py", b"from api import f # hidden")
        self.repo.put("z/ok.py", b"from api import f # allowed")
        result = self.repo.commit()
        forbidden, allowed = (self.repo.git("rev-parse", result + ":" + path) for path in
                              ("z/private_keys/hidden.py", "z/ok.py"))
        argv = ["--repository", str(self.repo.root), "--base", base, "--result", result, *_DIRECT]
        for extra in ([], [_PREF]):
            with (self.subTest(extra=extra), redirect_stdout(StringIO()) as out,
                  patch.object(LocalGit, "blobs", autospec=True, side_effect=LocalGit.blobs) as reads):
                self.assertEqual(diff_coverage_command(argv + extra), 0)
                reads.assert_called_once()
                oids = reads.call_args.args[1]
                self.assertEqual(len(oids), 48)
                self.assertEqual(allowed in oids, bool(extra))
                self.assertNotIn(forbidden, oids)
                self.assertNotIn(forbidden, out.getvalue())

    def _commit_index(self):
        self.repo.git("commit", "--no-gpg-sign", "-qm", "fixture")
        return self.repo.git("rev-parse", "HEAD")

    def _trace_content_requests(self, base, result, *extra):
        calls = []
        read = LocalGit._read

        def record(repo, args, limit, *, input_data=None):
            if args[:1] == ("cat-file",):
                calls.append((args, (input_data or b"").decode("ascii").splitlines()))
            return read(repo, args, limit, input_data=input_data)

        argv = ["--repository", str(self.repo.root), "--base", base, "--result", result, *_DIRECT, *extra]
        with redirect_stdout(StringIO()) as out, patch.object(LocalGit, "_read", record):
            self.assertEqual(diff_coverage_command(argv), 0)
        return out.getvalue(), calls

    def test_filtered_slots_never_send_oid_when_batch_selection_switches_to_sequential(self):
        protected_paths = ("00/private_keys/demo.py", "00/private_keys/small.py")
        self.repo.put(protected_paths[0], b"#" * 70000)
        self.repo.put(protected_paths[1], b"from api import f # synthetic filtered")
        self.repo.put("api.py", b"def f(): return 1")
        for n in range(32):
            self.repo.put(f"h{n:02}.py", f"# ordinary {n}".encode())
        self.repo.git("add", "-A")
        symbolic_oid = self.repo.git("rev-parse", ":h00.py")
        # Store unsupported entries in the real Git tree without requiring OS symlink privileges.
        for n in range(32):
            self.repo.git("update-index", "--add", "--cacheinfo", f"120000,{symbolic_oid},tests/test_{n:02}.py")
        base = self._commit_index()
        self.repo.put("api.py", b"def f(): return 2")
        self.repo.put("z/far/consumer.py", b"from api import f # allowed")
        self.repo.git("add", "--", "api.py", "z/far/consumer.py")
        batch_result = self._commit_index()
        for n in range(20):
            self.repo.git("update-index", "--add", "--cacheinfo", f"120000,{symbolic_oid},z/link_{n:02}.py")
        sequential_result = self._commit_index()
        protected = {self.repo.git("rev-parse", base + ":" + path) for path in protected_paths}
        for result, total, unverified, batch_size in ((batch_result, 68, 26, 22), (sequential_result, 88, 46, 0)):
            with self.subTest(total=total):
                before, old_requests = self._trace_content_requests(base, result)
                old_batch_checks = [oids for args, oids in old_requests if args == ("cat-file", "--batch-check")]
                self.assertEqual(len(old_batch_checks), 1)
                self.assertTrue(protected <= set(old_batch_checks[0]))
                self.assertIn(f"48 of {total} Python files inspected", before)
                new, requests = self._trace_content_requests(base, result, _PREF)
                for args, oids in requests:
                    self.assertTrue(protected.isdisjoint([*args, *oids]), args[:2])
                new_batch_checks = [oids for args, oids in requests if args == ("cat-file", "--batch-check")]
                self.assertEqual([len(oids) for oids in new_batch_checks], [batch_size] if batch_size else [])
                self.assertEqual(sum(args == ("cat-file", "--batch") for args, _ in requests), bool(batch_size))
                # Both filtered positions consume slots instead of pulling more ordinary files into the sample.
                if not batch_size:
                    self.assertFalse(any(symbolic_oid in args for args, _ in requests))
                self.assertIn(f"48 of {total} Python files inspected", new)
                self.assertIn(f"unverified files: {unverified};", new)
                self.assertIn("Direct import hints: 1; incomplete", new)
                self.assertIn('Import: "z/far/consumer.py":1 -> "api.f".', new)
                for value in (*protected_paths, *protected):
                    self.assertNotIn(value, new)

    def test_unresolved_targets_and_empty_change_list_do_not_trigger_a_scan(self):
        self.repo.put("api.py", b"def f(): pass")
        base = self.repo.commit()
        self.repo.put("api.py", b"def invalid(:")
        result = self.repo.commit()
        for pin, unavailable in ((base, 0), (result, 1)):
            with self.subTest(result=pin):
                text = self.brief(base, pin, _PREF)
                self.assertIn(_MARKER, text)
                self.assertIn("0; incomplete; 0 of 1 Python files inspected", text)
                self.assertIn(f"unavailable targets: {unavailable}", text)
                self.assertNotIn(" -> ", text)
