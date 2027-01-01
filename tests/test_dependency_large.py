"""Large-file decisions are opt-in, bound to real whole Git blobs, and observable."""

import json
import subprocess
import sys
import unittest
from concurrent.futures import CancelledError
from io import BytesIO
from threading import Event
from time import monotonic
from unittest.mock import Mock, patch

import test_dependency_map as maps
from test_plan_local import run_cli

from project_controller import dependency_large, dependency_map
from project_controller.dependency_checkpoint import analysis_steps
from project_controller.dependency_inventory import save_inventory
from project_controller.dependency_join import build_graph
from project_controller.dependency_metadata import canonical, empty_file, sha
from project_controller.dependency_snapshot import open_graph
from project_controller.git_change_inventory import LocalGit, git_blob_digest


def module_bytes(size):
    body = b"from pkg.core import calculate\ndef probe():\n    return calculate()\n"
    return b"#" + b"p" * (size-len(body)-2) + b"\n" + body


class LargeModuleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = maps.DependencyMapTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.repo = self.fixture.repo

    def files(self, report):
        return {row["path"]: row for row in json.loads(self.fixture.index(report)[0].read_bytes())["files"]}

    def test_exact_byte_boundaries_and_whole_module_late_calls(self):
        for size in (65535, 65536, 65537, 524288, 524289):
            self.repo.put(f"pkg/s{size}.py", module_bytes(size))
        late = b"\n" * 65537 + b"from pkg.core import calculate\ndef wrapper():\n    return calculate()\n"
        self.repo.put("pkg/zlate.py", late)
        commit = self.repo.commit()
        for profile in ("compact", "broad"):
            old = self.files(self.fixture.call(commit, "--profile", profile, code=4))
            self.assertEqual([old[f"pkg/s{n}.py"]["status"] for n in (65535, 65536, 65537)],
                             ["parsed", "parsed", "unreadable"])
        report = self.fixture.call(commit, "--profile", "large", code=4)
        rows = self.files(report)
        for size in (65535, 65536, 65537, 524288):
            row = rows[f"pkg/s{size}.py"]
            self.assertEqual(row["functions"], [["probe", 3, 4, False]])
            self.assertEqual(row["calls"], [["probe", "pkg.core", "calculate", [4, 4]]])
        self.assertEqual(rows["pkg/s524289.py"]["issues"], ["source_size_limit"])
        self.assertEqual(rows["pkg/zlate.py"]["calls"][0][-1], [65540, 65540])
        self.assertEqual(report["coverage"]["source_limit_bytes"], 524288)
        incremental = self.fixture.call(commit, "--profile", "large", "--previous", *self.fixture.index(report), code=4)
        self.assertEqual(report["graph_sha256"], incremental["graph_sha256"])
        self.assertGreater(incremental["metrics"]["reused"], 4)
        self.assertNotIn(b"p"*100, canonical(report))
        report_pin = sha(canonical(report))
        report_path = self.fixture.state / f"dependency-report-{report_pin}.json"
        rc, output, error = run_cli("dependency-links", "--repository", self.repo.root, "--state-dir", self.fixture.state,
                                    "--tree", report["tree"], "--report", report_path, report_pin,
                                    "--path", "pkg/zlate.py", "--symbol", "wrapper")
        self.assertEqual((rc, error), (4, ""), output)
        self.assertEqual(json.loads(output)["definition"]["span"], [65539, 65540])
        self.assertGreaterEqual(json.loads(output)["counts"]["lexical"]["total"], 1)

    def test_skip_before_reading_too_large_and_do_not_parse_small_files_twice(self):
        self.repo.put("pkg/z.py", module_bytes(524289))
        self.repo.put("pkg/dense.py", b"0\n" * 6145)
        commit = self.repo.commit()
        with (patch.object(LocalGit, "blob", side_effect=AssertionError("oversized content fetched")),
              patch.object(dependency_large, "_isolated", side_effect=AssertionError("unexpected child"))):
            rows = self.files(self.fixture.call(commit, "--profile", "large", code=4))
        self.assertEqual(rows["pkg/z.py"]["issues"], ["source_size_limit"])
        self.assertEqual(rows["pkg/dense.py"]["issues"], ["source_too_complex"])
        self.assertEqual(rows["pkg/use.py"]["status"], "parsed")

    def test_resumed_graph_persists_sparse_late_calls_to_exact_target(self):
        self.repo.put("pkg/zlate.py", b"\n"*65537 + b"from pkg.core import calculate\ndef wrapper():\n    return calculate()\n")
        commit = self.repo.commit()
        repo, state = str(self.repo.root), str(self.fixture.state)
        pin = save_inventory(repo, state, commit)
        steps = analysis_steps(repo, state, pin, profile="large", files_per_step=2)
        first = next(steps)
        steps.close()
        resumed = list(analysis_steps(repo, state, pin, profile="large", previous=first.digest, files_per_step=2))[-1]
        complete = list(analysis_steps(repo, state, pin, profile="large", files_per_step=2))[-1]
        self.assertEqual(resumed, complete)
        graph = build_graph(repo, state, pin, checkpoint=resumed.digest, profile="large", byte_budget=1<<22)
        pages = open_graph(repo, state, graph).pages()
        hits = [row for batch, _ in pages for row in batch if row.get("kind") == "call"
                and row["source"]["path"] == "pkg/zlate.py"]
        self.assertEqual([(h["target"]["name"], h["span"]) for h in hits], [("calculate", [65540, 65540])])
        with self.assertRaises(ValueError):
            list(analysis_steps(repo, state, pin, profile="broad", previous=first.digest, files_per_step=2))

    def test_worker_failure_is_file_specific_and_cannot_supply_trusted_facts(self):
        source = b"def value():\n    return 17\n"
        self.repo.put("pkg/a.py", b"#" + b"x"*65535 + b"\n" + source)
        commit = self.repo.commit()
        expected = [("parser_unavailable", b""), ("parser_memory_limit", b""), ("parser_timeout", b""),
                    ("parser_result_limit", b""), (None, b"not-json"), (None, b'{"status":"parsed"}')]
        for failure, payload in expected:
            with self.subTest(failure=failure, payload=payload):
                # Inject the worker reply, not the collector which owns the
                # real child and reader cleanup.
                with patch.object(dependency_large, "_receive", return_value=(failure, payload)) as received:
                    report = self.fixture.call(commit, "--profile", "large", code=4)
                received.assert_called_once()
                self.assertIsNotNone(received.call_args.args[0].poll(), "test parser worker was not reaped")
                rows = self.files(report)
                self.assertEqual(rows["pkg/a.py"]["issues"], [failure or "parser_failed"])
                self.assertEqual(rows["pkg/a.py"]["functions"], [])
                self.assertEqual(rows["pkg/use.py"]["status"], "parsed")

    def test_stopped_git_preflight_never_starts_another_git_read(self):
        cancel = Event()
        for cause in ("cancelled_before", "cancelled_during", "step_during"):
            with self.subTest(cause=cause):
                cancel.clear()
                repository = Mock(deadline=100.)
                clock = [0.]
                if cause == "cancelled_before":
                    cancel.set()
                def preflight(oid, *, end_step=cause == "step_during", tick=clock):
                    if end_step:
                        tick[0] = 100.
                    else:
                        cancel.set()
                    return 65537
                repository.pinned_blob_size.side_effect = preflight
                expected = dependency_map.StepExpired if cause == "step_during" else CancelledError
                with patch.object(dependency_large, "monotonic", lambda now=clock: now[0]), self.assertRaises(expected):
                    dependency_large.read_large_file(repository, "pkg/a.py", "a"*40, cancel=cancel, require_present=True)
                self.assertEqual(repository.pinned_blob_size.call_count, int(cause != "cancelled_before"))
                repository.blob.assert_not_called()

    def test_exact_blob_lines_and_worker_status_limit_accepted_evidence(self):
        data = b"#" + b"k"*65535 + b"\n"
        path, oid = "pkg/s.py", git_blob_digest(data).hex()
        base = empty_file(path, oid, "parsed", "conditional_import")
        for field, value in (("functions", [["invented", 500000, 500000, False]]),
                             ("imports", [["pkg.a", [], [22, 23]]]),
                             ("calls", [["<module>", "pkg.a", "b", [4, 5]]]),
                             ("issues", ["parser_unavailable"])):
            with self.subTest(field=field), patch.object(dependency_large, "_collect",
                    return_value=(None, canonical({**base, field: value}))):
                row = dependency_large._isolated(path, oid, data, None, monotonic()+8)
            self.assertEqual(row["issues"], ["parser_failed"])
            self.assertEqual(row["status"], "unparsed")

    def test_failed_input_spool_skips_one_file_and_retains_later_facts(self):
        self.repo.put("pkg/a.py", module_bytes(65537))
        commit = self.repo.commit()
        with patch.object(dependency_large, "TemporaryFile", side_effect=OSError("test: no space")):
            rows = self.files(self.fixture.call(commit, "--profile", "large", code=4))
        self.assertEqual(rows["pkg/a.py"]["issues"], ["parser_io_unavailable"])
        self.assertEqual(rows["pkg/use.py"]["status"], "parsed")

    def test_unavailable_reader_reaps_live_worker(self):
        with subprocess.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(20)"],
                              stdout=subprocess.PIPE) as proc:
            try:
                with patch.object(dependency_large.ThreadPoolExecutor, "submit",
                                  side_effect=RuntimeError("test: cannot start reader")):
                    now = monotonic()
                    result = dependency_large._collect(proc, None, now + 8, now + 4)
                self.assertEqual(result, ("parser_unavailable", b""))
                self.assertIsNotNone(proc.poll())
            finally:
                # The regression must not leave the baseline child running.
                if proc.poll() is None:
                    proc.kill()
                proc.wait()

    def test_no_late_success_after_output_or_process_exit(self):
        def verify(cause):
            cancel = Event()
            proc = Mock(stdout=BytesIO(b"ok"))
            clock = [0.]
            def exit_process(timeout=None):
                clock[0] = 3.
                if cause == "cancel":
                    cancel.set()
                return 0
            proc.wait.side_effect = exit_process
            with self.subTest(cause=cause), patch.object(dependency_large, "monotonic", lambda: clock[0]):
                if cause == "timeout":
                    self.assertEqual(dependency_large._collect(proc, cancel, 4., 2.), ("parser_timeout", b""))
                else:
                    with self.assertRaises(CancelledError if cause == "cancel" else dependency_map.StepExpired):
                        dependency_large._collect(proc, cancel, 2., 4.)

        for cause in ("cancel", "step", "timeout"):
            verify(cause)

    def test_timer_cancel_and_excess_output_reap_real_children(self):
        def launch(script):
            return subprocess.Popen([sys.executable, "-I", "-B", "-c", script],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        for cause in ("timer", "cancel", "step", "output"):
            cancel = Event()
            if cause == "cancel":
                cancel.set()
            script = ("import sys; sys.stdout.buffer.write(b'x'*2097152)" if cause == "output"
                      else "import time; time.sleep(30)")
            with self.subTest(cause=cause), launch(script) as proc:
                start = monotonic()
                if cause in ("cancel", "step"):
                    with self.assertRaises(CancelledError if cause == "cancel" else dependency_map.StepExpired):
                        dependency_large._collect(proc, cancel, start if cause == "step" else start+8, start+4)
                else:
                    issue, result = dependency_large._collect(proc, cancel, start+10,
                        start+(.15 if cause == "timer" else 8))
                    self.assertEqual((issue, result), ("parser_timeout" if cause == "timer" else "parser_result_limit", b""))
                self.assertIsNotNone(proc.poll())
