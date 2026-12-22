"""Public offline import-rule acceptance against independently pinned input files."""

import builtins
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from project_controller.__main__ import main

RULE_ID = "no-ui"
TASK = "inspect-imports"
FILE = "pkg/logic.py"
PLAN_PATHS = ("plan", "policy", "original", "candidate")
POLICY = {"schema_version": 1,
          "rule": {"id": RULE_ID, "kind": "python_forbidden_import", "module": "pkg.ui"}}
ORIGINAL = b"import pkg.domain\n"
CANDIDATE = b"import pkg.domain\n"
REPORT_KEYS = {"schema_version", "task", "input_revision", "policy_sha256", "original_sha256",
               "candidate_sha256", "file", "rule", "verdict", "findings", "issues", "acceptance"}


def raw(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


def run_cli(*flags):
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.argv", ["pc", *map(str, flags)]), redirect_stdout(out), redirect_stderr(err):
        try:
            code = main()
        except SystemExit as error:
            code = error.code
    return code, out.getvalue(), err.getvalue()


class QualityPythonTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.paths = {key: self.directory / f"private-{key}" for key in PLAN_PATHS}

    def fixture(self, *, original=ORIGINAL, candidate=CANDIDATE, policy=None, label=FILE):
        policy = raw(POLICY) if policy is None else policy
        for key, value in (("policy", policy), ("original", original), ("candidate", candidate)):
            self.paths[key].write_bytes(value)
        self.plan = {"schema_version": 1, "project": "demo", "tasks": [{
            "id": TASK, "goal": "PRIVATE imported task goal", "role": "qa",
            "criteria": ["PRIVATE imported task criterion"],
            "scope": [label, "other/unselected.py"], "constraints": ["PRIVATE task constraint"],
            "assignment_id": "read-only-assignment", "depends_on": [],
            "inputs": {"quality_policy": sha(policy), "quality_original": sha(original)},
        }]}
        self.write_plan()
        self.input_revision = self.observe_input_revision()
        self.flags = {
            "--plan": self.paths["plan"], "--task": TASK, "--input-revision": self.input_revision,
            "--policy": self.paths["policy"], "--label": label, "--original": self.paths["original"],
            "--candidate": self.paths["candidate"], "--candidate-sha256": sha(candidate),
        }
        self.payloads = {"policy": policy, "original": original, "candidate": candidate}
        return self.flags

    def write_plan(self):
        self.paths["plan"].write_bytes(raw(self.plan))

    def observe_input_revision(self):
        code, out, err = run_cli("plan", "--file", self.paths["plan"])
        self.assertEqual((code, err), (0, ""))
        row, = json.loads(out)["tasks"]
        self.assertEqual(row["id"], TASK)
        self.assertRegex(row["input_revision"], r"^[0-9a-f]{64}$")
        return row["input_revision"]

    def invoke(self, *, extra=(), **override):
        flags = {**self.flags, **{"--" + key.replace("_", "-"): value
                                 for key, value in override.items()}}
        result = run_cli("quality", *(part for pair in flags.items() for part in pair), *extra)
        self.assertNotIn(str(self.directory), result[1] + result[2])
        self.assertNotIn("PRIVATE", result[1] + result[2])
        return result

    def assert_report(self, result, code, verdict, *, findings=(), issues=()):
        exit_code, out, err = result
        self.assertEqual((exit_code, err), (code, ""))
        report = json.loads(out)
        self.assertEqual(set(report), REPORT_KEYS)
        self.assertEqual(report, {
            "schema_version": 1, "task": TASK, "input_revision": self.input_revision,
            "policy_sha256": sha(self.payloads["policy"]), "original_sha256": sha(self.payloads["original"]),
            "candidate_sha256": sha(self.payloads["candidate"]), "file": self.flags["--label"],
            "rule": RULE_ID, "verdict": verdict, "acceptance": "not_evaluated",
            "findings": [{"rule": RULE_ID, "file": self.flags["--label"], "line": line,
                          "seen_in_original": seen} for line, seen in findings],
            "issues": [{"side": side, "code": reason} for side, reason in issues],
        })
        return report

    def assert_error(self, result, *, code=1):
        actual, out, err = result
        self.assertEqual((actual, out), (code, ""))
        self.assertTrue(err)

    def test_pure_static_statement_is_rejected_with_exact_line_even_if_tests_say_green(self):
        self.fixture(candidate=b'# tests green; PRIVATE source text\nfrom pkg import domain\n'
                               b'\ndef action():\n    from pkg.ui import render\n')
        self.assert_report(self.invoke(), 3, "rejected", findings=[(5, False)])

    def test_public_bytes_evaluation_matches_cli_on_the_same_pinned_inputs(self):
        from project_controller.quality import evaluate_quality_file

        for candidate in (b"import pkg.ui\n", b"import pkg.domain\n", b"def (\n"):
            self.fixture(candidate=candidate)
            code, out, err = self.invoke()
            self.assertIn(code, (0, 3, 4))
            self.assertEqual(err, "")
            result = evaluate_quality_file(self.plan, task_id=TASK, input_revision=self.input_revision,
                                           label=FILE, policy=self.payloads["policy"],
                                           original=self.payloads["original"], candidate=candidate)
            self.assertEqual(result, json.loads(out))

    def test_corrected_source_requires_new_digest_and_does_not_grant_acceptance(self):
        self.fixture(candidate=b"from pkg.ui import render\n")
        changed = b"from pkg.domain import render\n"
        self.paths["candidate"].write_bytes(changed)
        self.assert_error(self.invoke())
        self.payloads["candidate"] = changed
        self.assert_report(self.invoke(candidate_sha256=sha(changed)), 0, "clear")

    def test_seen_original_is_not_approval_and_multiple_targets_group_by_statement_line(self):
        original = b"import pkg.ui\n"
        candidate = b"from pkg import ui\nimport pkg.ui as u, pkg.ui.widgets as w\n"
        self.fixture(original=original, candidate=candidate)
        self.assert_report(self.invoke(), 3, "rejected", findings=[(1, True), (2, False)])

    def test_undetermined_baseline_does_not_hide_proven_candidate_violation(self):
        self.fixture(original=b"def (\n", candidate=b"import pkg.ui\n")
        self.assert_report(self.invoke(), 3, "rejected", findings=[(1, None)],
                           issues=[("original", "unparseable_source")])
        self.fixture(candidate=b"def (\n")
        self.assert_report(self.invoke(), 4, "unverified", issues=[("candidate", "unparseable_source")])

    def test_absent_or_mismatched_pin_has_no_partial_report(self):
        self.fixture()
        for override in ({"task": "missing"}, {"input_revision": "a" * 64},
                         {"candidate_sha256": "b" * 64}, {"label": "unselected.py"},
                         {"candidate": self.directory / "absent"}):
            with self.subTest(override=list(override)):
                self.assert_error(self.invoke(**override))
        for source in ("policy", "original"):
            with self.subTest(source=source):
                payload = self.paths[source].read_bytes()
                self.paths[source].write_bytes(payload + b"\n")
                self.assert_error(self.invoke())
                self.paths[source].write_bytes(payload)

    def test_parser_warnings_do_not_change_evidence_or_escape_to_stderr(self):
        needs_warning = b'text = "\\q PRIVATE parser canary"\n'
        broken = b"def broken(\n"
        for name, original, candidate, status, verdict, findings, issues in (
            ("warning in candidate", ORIGINAL, needs_warning + CANDIDATE, 0, "clear", [], []),
            ("warning in original", needs_warning + ORIGINAL, b"import pkg.ui\n", 3, "rejected",
             [(1, False)], []),
            ("genuinely invalid candidate", ORIGINAL, broken, 4, "unverified", [],
             [("candidate", "unparseable_source")]),
        ):
            with self.subTest(case=name):
                self.fixture(original=original, candidate=candidate)
                flags = [str(part) for pair in self.flags.items() for part in pair]
                env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
                env.pop("PYTHONWARNINGS", None)
                observations = []
                for mode in ("default", "always", "error"):
                    warning_flags = [] if mode == "default" else ["-W", mode]
                    completed = subprocess.run(
                        [sys.executable, *warning_flags, "-m", "project_controller", "quality", *flags],
                        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True,
                        check=False, timeout=10,
                    )
                    observations.append((completed.returncode, completed.stdout, completed.stderr))
                    with self.subTest(mode=mode):
                        self.assert_report(
                            (completed.returncode, completed.stdout.decode(), completed.stderr.decode()),
                            status, verdict, findings=findings, issues=issues,
                        )
                self.assertEqual(observations[0], observations[1])
                self.assertEqual(observations[0], observations[2])

    def test_module_segment_boundaries_comments_literals_aliases_and_crlf(self):
        benign = (b"# import pkg.ui\nlabel = 'import pkg.ui'\n"
                  b"from pkg.uikit import render\n"
                  b"import pkg.uix as other\n")
        self.fixture(candidate=benign)
        self.assert_report(self.invoke(), 0, "clear")
        for label in (FILE, "pkg/__init__.py"):
            with self.subTest(label=label):
                source = ("# снежный комментарий\r\n"
                          "from . import (\r\n    ui as u,\r\n)\r\n"
                          "import other, pkg.ui.widgets as w\r\n").encode()
                self.fixture(candidate=b"\xef\xbb\xbf" + source, label=label)
                self.assert_report(self.invoke(), 3, "rejected", findings=[(2, False), (5, False)])

    def test_unresolved_syntax_cannot_be_used_as_clear_evidence(self):
        for source, reason in (
            (b"from .. import ui\n", "relative_import_unresolved"),
            (b"from pkg import *\n", "wildcard_import_unresolved"),
            (b"__import__('pkg.ui')\n", "dynamic_import_unresolved"),
            (b"import importlib\nimportlib.import_module('pkg.ui')\n", "dynamic_import_unresolved"),
            (b"type Alias = int\n", "unparseable_source"),
            (b"# coding: latin-1\nimport pkg.ui\n", "unsupported_source"),
            (b"# \xff\nimport pkg.ui\n", "unsupported_source"),
            (b"x = " + b"(" * 65 + b"1" + b")" * 65, "source_too_complex"),
            (b"x=1\n" * 1025, "source_too_complex"),
        ):
            with self.subTest(reason=reason, source=source[:60]):
                self.fixture(candidate=source)
                self.assert_report(self.invoke(), 4, "unverified", issues=[("candidate", reason)])

    def test_complete_fstring_span_has_a_unicode_character_limit(self):
        for size in (1023, 1024, 1025):
            with self.subTest(span=size):
                literal = 'f"' + "é" * (size - 3) + '"'
                self.assertEqual(len(literal), size)
                self.fixture(candidate=(literal + "\n").encode())
                if size <= 1024:
                    self.assert_report(self.invoke(), 0, "clear")
                else:
                    self.assert_report(self.invoke(), 4, "unverified",
                                       issues=[("candidate", "source_too_complex")])

    def test_proven_violation_takes_priority_over_unresolved_candidate(self):
        self.fixture(candidate=b"__import__('unknown')\nimport pkg.ui\n")
        self.assert_report(self.invoke(), 3, "rejected", findings=[(2, False)],
                           issues=[("candidate", "dynamic_import_unresolved")])

    def test_policy_schema_and_logical_scope_fail_closed(self):
        bad_policies = (
            {**POLICY, "schema_version": True}, {**POLICY, "schema_version": 2},
            {**POLICY, "accepted": True},
            {**POLICY, "rule": {**POLICY["rule"], "mandatory": False}},
            {**POLICY, "rule": {**POLICY["rule"], "module": "pkg..ui"}},
            {**POLICY, "rule": {**POLICY["rule"], "kind": "other"}},
            (b'{"schema_version":1,"schema_versi\\u006fn":1,'
             b'"rule":{"id":"no-ui","kind":"python_forbidden_import","module":"pkg.ui"}}'),
        )
        for policy in bad_policies:
            with self.subTest(policy=policy):
                self.fixture(policy=policy if isinstance(policy, bytes) else raw(policy))
                self.assert_error(self.invoke())
        for label in ("../pkg/logic.py", "pkg/../logic.py", "pkg\\logic.py",
                      "/pkg/logic.py", "pkg/class.py", "pkg/logic.txt", "pkg/β.py"):
            with self.subTest(label=label):
                self.fixture(label=label)
                self.assert_error(self.invoke())
        self.fixture()
        self.assert_error(self.invoke(label="pkg/Logic.py"))

    def test_raw_limits_use_bytes_not_code_points(self):
        for field, raw_limit in (("policy", 16 * 1024), ("original", 64 * 1024),
                                 ("candidate", 64 * 1024)):
            for extra in (-1, 0, 1):
                with self.subTest(field=field, offset=extra):
                    count = raw_limit + extra
                    if field == "policy":
                        start = raw(POLICY)
                        payload = start + b" " * (count - len(start))
                    else:
                        start = b"\xef\xbb\xbf# " + "語".encode() * 7
                        payload = start + b" " * (count - len(start))
                    self.assertEqual(len(payload), count)
                    self.fixture(**{field: payload})
                    if extra <= 0:
                        self.assert_report(self.invoke(), 0, "clear")
                    else:
                        self.assert_error(self.invoke())

    def test_quality_respects_the_plan_byte_limit_even_with_a_current_binding(self):
        self.fixture()
        payload = self.paths["plan"].read_bytes()
        for size in (256 * 1024, 256 * 1024 + 1):
            with self.subTest(bytes=size):
                self.paths["plan"].write_bytes(payload + b" " * (size - len(payload)))
                if size == 256 * 1024:
                    self.assert_report(self.invoke(), 0, "clear")
                else:
                    self.assert_error(self.invoke())

    def guarded(self, *expected, **override):
        expected_paths = {os.fspath(self.paths[key]) for key in expected}
        visited = []
        allowed_fds = set()
        py_open, io_open, sys_open = builtins.open, io.open, os.open

        def record(file):
            if isinstance(file, int):
                self.assertIn(file, allowed_fds)
                return
            name = os.fsdecode(file)
            self.assertIn(name, expected_paths, f"unexpected read: {file!r}")
            if not visited or visited[-1] != name:
                visited.append(name)

        def guard_open(real):
            def checked(file, mode="r", *args, **kwargs):
                record(file)
                self.assertIn(mode, ("r", "rt", "rb"))
                return real(file, mode, *args, **kwargs)
            return checked

        def guard_sys_open(file, flags, *args, **kwargs):
            record(file)
            writes = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
            self.assertFalse(flags & writes)
            fd = sys_open(file, flags, *args, **kwargs)
            allowed_fds.add(fd)
            return fd

        def forbidden(*args, **kwargs):
            raise AssertionError("quality inspection attempted forbidden side effects")

        before = {path: path.read_bytes() for path in self.directory.iterdir()}
        with ExitStack() as stack:
            for name, substitute in (
                ("builtins.open", guard_open(py_open)), ("io.open", guard_open(io_open)),
                ("os.open", guard_sys_open), ("os.mkdir", forbidden), ("os.rename", forbidden),
                ("os.replace", forbidden), ("os.unlink", forbidden), ("socket.socket", forbidden),
                ("socket.create_connection", forbidden), ("socket.getaddrinfo", forbidden),
                ("urllib.request.urlopen", forbidden), ("project_controller.github.urlopen", forbidden),
                ("subprocess.Popen", forbidden), ("os.system", forbidden),
            ):
                stack.enter_context(patch(name, substitute))
            result = self.invoke(**override)
        self.assertEqual(visited, [os.fspath(self.paths[key]) for key in expected])
        self.assertEqual({path: path.read_bytes() for path in self.directory.iterdir()}, before)
        return result

    def test_only_explicit_files_are_read_in_order_and_source_is_not_executed(self):
        self.fixture(candidate=b"open('unexpected', 'w').write('PRIVATE')\n"
                               b"raise AssertionError('PRIVATE source must remain data')\n"
                               b"from pkg.domain import render\n")
        self.assert_report(self.guarded(*PLAN_PATHS), 0, "clear")
        self.assert_error(self.guarded("plan", label="outside.py"))
        self.plan["tasks"][0]["assignment_id"] = "changed-assignment"
        self.write_plan()
        self.assert_error(self.guarded("plan"))

    def test_early_hash_failures_stop_before_reading_other_sources(self):
        self.fixture()
        for key in ("policy", "original", "candidate"):
            with self.subTest(key=key):
                original = self.paths[key].read_bytes()
                self.paths[key].write_bytes(original + b"\n")
                touched = PLAN_PATHS[:PLAN_PATHS.index(key) + 1]
                self.assert_error(self.guarded(*touched))
                self.paths[key].write_bytes(original)

    def test_argument_errors_are_separate_from_invalid_input(self):
        self.fixture()
        for key, value in self.flags.items():
            with self.subTest(duplicate=key):
                self.assert_error(self.invoke(extra=(key, value)), code=2)
        del self.flags["--plan"]
        self.assert_error(self.invoke(), code=2)
