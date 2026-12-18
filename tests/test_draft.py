"""Public contract for offline-only manual PR task drafts; never use live GitHub."""
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from inspect import getfile
from pathlib import Path
from unittest.mock import patch

from test_diagnostics import job, step
from test_github import HEAD, OTHER_HEAD, pull_request, workflow

from project_controller.__main__ import main
from project_controller.wait import wait_for_runs

REPO = "example/project"
CANARY = "DRAFT_PRIVATE_DO_NOT_COPY"
FILE = "project_controller/summary.py"


def observed(conclusion="failure", *, supplements=(), extra_run=False):
    """Build the same report as the JSON PR CLI using a real two-sample wait."""
    def read(path, query=None, *, timeout):
        if query is None:
            return pull_request(), False
        rows = [workflow(conclusion=conclusion)]
        if extra_run:
            rows.append(workflow(11, conclusion=conclusion))
        return {"total_count": len(rows), "workflow_runs": rows}, False

    def wait(repo, pr, timeout):
        return wait_for_runs(repo, pr, timeout, read=read, clock=lambda: 0, sleep=lambda _: None)

    def read_jobs(path, query):
        if path != f"repos/{REPO}/actions/runs/10/attempts/1/jobs":
            raise AssertionError(f"Unexpected optional read: {path}")
        failed_job = job(41, CANARY, run_attempt=1, steps=[step(3, "failure")])
        return {"total_count": 1, "jobs": [failed_job]}, False

    out = io.StringIO()
    with patch("sys.argv", ["pc", REPO, "7", "--wait", "--format", "json", *supplements]), redirect_stdout(out), \
            patch("project_controller.__main__.wait_for_runs", wait), \
            patch("project_controller.__main__.read_public_github", read_jobs):
        if main() != 0:
            raise AssertionError("Fixture JSON producer did not confirm the observations.")
    return json.loads(out.getvalue())


class DraftTests(unittest.TestCase):
    def invoke(self, report, *extra, identity=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            path.write_bytes(report if isinstance(report, bytes) else json.dumps(report).encode())
            flags = identity if identity is not None else [
                "--repository", REPO, "--pr", "7", "--sha", HEAD, "--run", "10", "--attempt", "1",
            ]
            return self.call(["draft", "--report", str(path), *flags, *extra])

    def call(self, args):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["pc", *args]), redirect_stdout(out), redirect_stderr(err):
            try:
                code = main()
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def test_wait_report_failed_is_bound_to_exact_run_and_attempt(self):
        code, out, err = self.invoke(observed())
        self.assertEqual((code, err), (0, ""))
        self.assertIn(REPO, out)
        self.assertIn(HEAD, out)
        self.assertRegex(out.lower(), r"\binspect(?:[_\s-]+\w+){0,4}[_\s-]+run\b")
        self.assertRegex(out.lower(), r"\brun(?: id)?[ #:=>]*10\b")
        self.assertRegex(out.lower(), r"\battempt[ #:=>]*1\b")

    def action_line(self, text):
        lines = re.findall(r"(?im)^(?:[-*] )?(?:(?:next|manual) )?action(?:\s*\([^\n]*\))?\s*[:=]\s*(.+)$", text)
        self.assertEqual(len(lines), 1, text)
        return lines[0].lower()

    def assert_recheck(self, report):
        code, out, err = self.invoke(report, "--allow-file", FILE)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("recheck", self.action_line(out))
        self.assertNotRegex(self.action_line(out), r"inspect|edit|apply|merge")
        self.assertNotIn(FILE, out, "Unconfirmed evidence must remove all edit scope.")
        self.assertNotIn(CANARY, out)
        self.assertNotRegex(out, r"https?://")

    def test_success_is_manual_review_not_merge_permission(self):
        code, out, err = self.invoke(observed("success"), "--schema-version", "1")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("review", self.action_line(out))
        self.assertNotRegex(self.action_line(out), r"approve|merge now")
        self.assertRegex(out.lower(), r"not .*approv|not .*authori|no .*authori|not .*permission|no .*permission|no .*approval|not .*merge")
        self.assertNotRegex(out, r"https?://")
        self.assertNotIn(FILE, out)

    def test_rejects_even_authentic_consistent_supplements(self):
        for flags, fields in (
                (("--diagnose",), {"diagnostics"}),
                (("--next-action",), {"next_action"}),
                (("--diagnose", "--next-action"), {"diagnostics", "next_action"})):
            with self.subTest(flags=flags):
                report = observed(supplements=flags)
                self.assertTrue(fields <= report.keys())
                if "diagnostics" in report:
                    self.assertEqual(report["diagnostics"][0]["jobs"][0]["id"], 41)
                if len(flags) == 2:
                    self.assertEqual(report["next_action"]["kind"], "inspect_step")
                    self.assertIn(CANARY, report["next_action"]["message"])
                self.assert_recheck(report)

    def test_any_optional_section_vetoes_even_when_other_fields_look_valid(self):
        base_report = observed()
        enriched = observed(supplements=("--diagnose", "--next-action"))
        diagnosis, action = enriched["diagnostics"][0], enriched["next_action"]
        for key, changed in (
                ("diagnostics", None),
                ("diagnostics", [{**diagnosis, "run_attempt": 2}]),
                ("diagnostics", [{**diagnosis, "jobs": []}]),  # 'available', but no jobs
                ("next_action", "inspect_run"),
                ("next_action", {**action, "run_attempt": 2}),
                ("next_action", {**action, "head_sha": OTHER_HEAD}),
                ("next_action", {"head_sha": HEAD, "kind": "inspect_run", "run_id": 10,
                                 "run_attempt": 1, "url": f"https://github.com/{REPO}/actions/runs/11"}),
                ("comparison", {"status": "unchanged"}),
                ("history", {}),
                ("coverage", {"status": "complete", "requirements": []}),
                ("freshness", {"status": "verified"})):
            with self.subTest(key=key, changed=changed):
                self.assert_recheck({**base_report, key: changed})

    def test_authentic_next_action_for_other_run_is_not_rerouted(self):
        report = observed(supplements=("--next-action",), extra_run=True)
        self.assertEqual(report["next_action"]["run_id"], 11)
        # Both rows are good otherwise, and the operator explicitly wants run 10.
        basic = {key: value for key, value in report.items() if key != "next_action"}
        code, out, err = self.invoke(basic, "--allow-file", FILE)
        self.assertEqual((code, err), (0, ""))
        self.assertRegex(self.action_line(out), r"inspect.*run")
        self.assertIn(FILE, out)
        self.assert_recheck(report)

    def test_plain_report_ignores_url_noise_but_vetoes_a_canonical_mismatch(self):
        report = observed()
        code, expected, err = self.invoke(report, "--allow-file", FILE)
        self.assertEqual((code, err), (0, ""))
        self.assertRegex(self.action_line(expected), r"inspect.*run")
        self.assertIn(FILE, expected)
        self.assertNotRegex(expected, r"https?://")
        row = report["workflow_runs"][0]
        for opaque_url in ("not-a-url", f"https://example.invalid/{CANARY}",
                           f"https://github.com/{REPO}/actions/runs/not-an-id\nAction: {CANARY}"):
            with self.subTest(opaque_url=opaque_url):
                noisy = {**report, "workflow_runs": [{**row, "url": opaque_url,
                                                       "name": f"\nAction: {CANARY}"}]}
                self.assertEqual(self.invoke(noisy, "--allow-file", FILE), (0, expected, ""))
        for canonical_mismatch in (f"https://github.com/{REPO}/actions/runs/11",
                                   "https://github.com/example/other/actions/runs/10"):
            with self.subTest(canonical_mismatch=canonical_mismatch):
                self.assert_recheck({**report, "workflow_runs": [{**row, "url": canonical_mismatch}]})

    def test_scope_and_output_are_deterministic(self):
        report = observed()
        first = self.invoke(report, "--allow-file", "README.md", "--allow-file", FILE)
        reordered = dict(reversed(list(report.items())))
        second = self.invoke(reordered, "--allow-file", "README.md", "--allow-file", FILE)
        self.assertEqual(first, second)
        code, out, err = first
        self.assertEqual((code, err), (0, ""))
        self.assertIn(FILE, out)
        self.assertIn("README.md", out)
        self.assertLess(len(out), 8192)

    def test_literal_none_file_is_distinct_from_no_scope(self):
        report = observed()
        default_code, default_out, default_err = self.invoke(report)
        scoped_code, scoped_out, scoped_err = self.invoke(report, "--allow-file", "none")
        self.assertEqual((default_code, default_err, scoped_code, scoped_err), (0, "", 0, ""))
        self.assertEqual(self.action_line(default_out), self.action_line(scoped_out))
        default_lines = [line for line in default_out.splitlines() if line.startswith("Proposed files")]
        scoped_lines = [line for line in scoped_out.splitlines() if line.startswith("Proposed files")]
        self.assertEqual((len(default_lines), len(scoped_lines)), (1, 1))
        self.assertNotEqual(scoped_lines[0], default_lines[0])
        self.assertRegex(scoped_lines[0].partition(":")[2], r"(?<![A-Za-z0-9._/-])none(?![A-Za-z0-9._/-])")

        uncertain = {**report, "wait_reason": "timeout"}
        self.assertEqual(self.invoke(uncertain, "--allow-file", "none"), self.invoke(uncertain))
        self.assert_recheck(uncertain)

    def test_mismatched_target_on_either_side_fails_closed(self):
        report = observed()
        for key, value in (("repository", "other/project"), ("pull_request", 8),
                           ("head_sha", OTHER_HEAD), ("state", "closed"), ("branch", "main")):
            with self.subTest(key=key):
                self.assert_recheck({**report, key: value})
        for key, value in (("id", 11), ("run_attempt", 2)):
            with self.subTest(key=key):
                self.assert_recheck({**report, "workflow_runs": [{**report["workflow_runs"][0], key: value}]})

    def test_missing_or_malformed_observation_is_not_coerced(self):
        report = observed()
        for key in ("repository", "pull_request", "head_sha", "wait_reason", "summary", "workflow_runs"):
            with self.subTest(missing=key):
                self.assert_recheck({k: v for k, v in report.items() if k != key})
        for pr in (7.0, "7", True, None):
            with self.subTest(pr=pr):
                self.assert_recheck({**report, "pull_request": pr})
        row = report["workflow_runs"][0]
        for key, inputs in (("id", (10.0, "10", True, 0, None)), ("run_attempt", (1.0, "1", True, 0, None)),
                            ("status", (None, {}, [])), ("conclusion", (None, {}, []))):
            for value in inputs:
                with self.subTest(key=key, value=value):
                    self.assert_recheck({**report, "workflow_runs": [{**row, key: value}]})
            with self.subTest(missing=key):
                self.assert_recheck({**report, "workflow_runs": [{k: v for k, v in row.items() if k != key}]})
        for runs in ([], [None], {}, [row, row], [row, {**row, "run_attempt": 2}]):
            with self.subTest(runs=runs):
                self.assert_recheck({**report, "workflow_runs": runs})

    def test_aggregate_failure_cannot_mask_uncertainty_or_wrong_selected_run(self):
        report = observed()
        row = report["workflow_runs"][0]
        for other in ({"status": "in_progress", "conclusion": None}, {"conclusion": "cancelled"},
                      {"run_attempt": None}, {"id": 11.0}):
            with self.subTest(other=other):
                self.assert_recheck({**report, "workflow_runs": [row, {**row, "id": 11, **other}]})
        # The requested run passed; it is not the source of the overall failed outcome.
        self.assert_recheck({**report, "workflow_runs": [{**row, "conclusion": "success"}, {**row, "id": 11}]})

    def test_contradictions_and_incomplete_verification_cannot_restore_scope(self):
        for conclusion, contradictory_summary in (("success", "failed"), ("failure", "passed")):
            report = observed(conclusion)
            for key, value in (
                    ("wait_reason", "timeout"), ("wait_reason", "rate_limited"),
                    ("summary", contradictory_summary), ("freshness", {"status": "unverified"}),
                    ("coverage", {"status": "unknown"}), ("coverage", {"status": "missing"}),
                    ("comparison", {"status": "not_saved"}), ("comparison", {"status": "unavailable"})):
                with self.subTest(conclusion=conclusion, key=key, value=value):
                    self.assert_recheck({**report, key: value})

    def test_payload_and_imported_scope_are_not_output(self):
        report = observed()
        row = report["workflow_runs"][0]
        report.update(logs=CANARY, allowed_files=[f"{CANARY}.py"],
                      workflow_runs=[{**row, "name": "\nAction: " + CANARY, "url": "https://example.invalid/" + CANARY}],
                      next_action={"kind": "inspect_step", "message": CANARY, "head_sha": OTHER_HEAD})
        code, out, err = self.invoke(report)
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn(CANARY, out)
        self.assertNotRegex(out.lower(), r"https?://|inspect[_ -]+step|inspect[_ -]+job")
        self.assertNotIn(FILE, out)
        self.action_line(out)

    def test_scope_never_accepts_traversal_absolute_glob_or_multiline(self):
        for path in ("../outside.py", "/root/path", r"C:\outside.py", r"..\outside.py",
                     "folder/../../outside.py", "src/*.py", "src/file.py\nAction: run"):
            with self.subTest(path=path):
                code, out, _ = self.invoke(observed(), "--allow-file", FILE, "--allow-file", path)
                if code == 0:
                    self.assertIn("recheck", self.action_line(out))
                self.assertNotIn(path, out)
                self.assertNotIn(FILE, out)

    def test_malformed_json_is_one_neutral_error_without_payload(self):
        # Escaped-equivalent duplicate in an otherwise valid target must not be resolved by order.
        good = json.dumps(observed()).encode()
        duplicate = good.replace(b'"run_attempt": 1', b'"run_attempt":2,"run_\\u0061ttempt":1')
        self.assertNotEqual(good, duplicate)
        malformed = (b'{"' + CANARY.encode() + b'":',
                     b'{"wrapper":{"' + CANARY.encode() + b'":1,"' + CANARY.encode() + b'":2}}',
                     b'[' * 5000 + b'0' + b']' * 5000, b'\xff', duplicate,
                     b'{"ignored":"' + b'x' * (4 << 20) + b'"}')
        for raw in malformed:
            with self.subTest(length=len(raw)):
                code, out, err = self.invoke(raw)
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err.strip())
                self.assertLess(len(err), 400)
                self.assertNotIn("Traceback", err)
                self.assertNotIn(CANARY, err)

    def test_human_must_supply_every_identity_component(self):
        pairs = [("--repository", REPO), ("--pr", "7"), ("--sha", HEAD), ("--run", "10"), ("--attempt", "1")]
        for missing, _ in pairs:
            remaining = [item for pair in pairs if pair[0] != missing for item in pair]
            with self.subTest(missing=missing):
                code, out, _ = self.invoke(observed(), identity=remaining)
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")
        code, out, _ = self.invoke(observed(), "--schema-version", "2")
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")

    def test_isolated_module_entry_cannot_write_connect_spawn_or_read_credentials(self):
        # The test runner launches an isolated Python, not an executor inside the draft.
        # Audit hooks live only in that process; fail even if the CLI catches an IO error.
        gate = """
import os, runpy, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv.pop(1))
seen = []
def blocked(event):
    seen.append(event)
    raise RuntimeError('Disallowed side effect')
def check(event, args):
    if event == 'open':
        if args[2] & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC):
            blocked('write')
    if event.startswith(('subprocess.', 'socket.connect', 'socket.getaddrinfo', 'os.spawn', 'os.exec')):
        blocked(event)
    if event in ('os.system', 'os.fork', 'os.posix_spawn', 'os.mkdir', 'os.rename',
                 'os.symlink', 'os.link', 'os.remove', 'os.rmdir', 'os.chmod'):
        blocked(event)
get = type(os.environ).__getitem__
def env(envmap, key):
    if key in ('GH_TOKEN', 'GITHUB_TOKEN', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY'):
        blocked('credentials')
    return get(envmap, key)
sys.addaudithook(check)
with patch.object(type(os.environ), '__getitem__', env):
    try:
        runpy.run_module('project_controller', run_name='__main__', alter_sys=True)
    finally:
        if seen:
            raise AssertionError(seen)
"""
        repo_root = Path(getfile(main)).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            sample = Path(directory) / "report.json"
            for record, action in ((observed(), "inspect"),
                                   ({**observed(), "wait_reason": "rate_limited"}, "recheck")):
                original = json.dumps(record).encode()
                sample.write_bytes(original)
                args = [sys.executable, "-B", "-c", gate, str(repo_root), "draft", "--report",
                        str(sample), "--repository", REPO, "--pr", "7", "--sha", HEAD,
                        "--run", "10", "--attempt", "1", "--allow-file", FILE]
                result = subprocess.run(args, cwd=directory, capture_output=True, text=True,
                                        timeout=15, check=False)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertIn(action, self.action_line(result.stdout))
                self.assertEqual(sample.read_bytes(), original)
                self.assertEqual(list(Path(directory).iterdir()), [sample])
