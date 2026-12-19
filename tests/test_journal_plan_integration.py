"""Simulated coordination is evidence for rehearsal, never plan acceptance."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli, task


class JournalPlanIntegrationTests(unittest.TestCase):
    def test_reopened_simulation_cannot_change_plan_or_authorize_an_executor(self):
        a, b, d = task("A"), task("B", "A"), task("D")
        a["assignment_id"] = "assignment-1"
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / "plan.json"
            journal = Path(directory) / "simulation.json"
            document = {"schema_version": 1, "project": "demo", "tasks": [a, b, d]}
            plan.write_text(json.dumps(document), encoding="utf-8")
            original = (plan.read_bytes(), plan.stat().st_mtime_ns)
            before = run_cli("plan", "--file", plan)
            self.assertEqual((before[0], before[2]), (0, ""))
            tasks = {row["id"]: row for row in json.loads(before[1])["tasks"]}
            self.assertEqual([tasks[name]["stage"] for name in ("A", "B", "D")],
                             ["assigned", "blocked", "ready"])

            forbidden = AssertionError("a local journal must not start an executor or contact a service")
            with (patch("socket.getaddrinfo", side_effect=forbidden),
                  patch("socket.socket.connect", side_effect=forbidden),
                  patch("subprocess.Popen", side_effect=forbidden),
                  patch("os.system", side_effect=forbidden)):
                code, out, err = run_cli(
                    "journal", "--file", journal, "--task-id", "A",
                    "--input-revision", tasks["A"]["input_revision"],
                    "--attempt-id", "local-1", "--through", "result_received",
                )
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(run_cli("journal", "--file", journal), (code, out, err))

            report = json.loads(out)
            self.assertEqual((report["status"], report["evidence_source"], report["authorization"]),
                             ("result_received", "simulated", "not_evaluated"))
            self.assertEqual(report["next_action"], "review_result")
            self.assertEqual(run_cli("plan", "--file", plan), before)
            self.assertEqual((plan.read_bytes(), plan.stat().st_mtime_ns), original)

    def test_interrupted_writer_reopens_last_committed_snapshot_without_duplicate_events(self):
        # Exercise hard process exit rather than Python's exception cleanup.
        worker = """
import os
import sys
from pathlib import Path
from project_controller.__main__ import main

edge = sys.argv.pop(1)
target = Path(sys.argv[3]).resolve()
replace = os.replace

def replace_and_exit(source, destination, *args, **kwargs):
    if Path(destination).resolve() != target:
        return replace(source, destination, *args, **kwargs)
    if edge == "after":
        replace(source, destination, *args, **kwargs)
    os._exit(79)

os.replace = replace_and_exit
raise SystemExit(main())
"""
        with tempfile.TemporaryDirectory() as directory:
            for edge, expected in (("before", "sent"), ("after", "result_received")):
                with self.subTest(edge=edge):
                    path = Path(directory) / f"{edge}.json"
                    read = ("journal", "--file", path)
                    write = (*read, "--task-id", "build", "--input-revision", "a" * 64,
                             "--attempt-id", "one", "--through")
                    self.assertEqual(run_cli(*write, "sent")[0], 0)
                    interrupted = subprocess.run(
                        [sys.executable, "-B", "-c", worker, edge, *map(str, write), "result_received"],
                        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=15,
                        check=False,
                    )
                    self.assertEqual((interrupted.returncode, interrupted.stdout, interrupted.stderr),
                                     (79, b"", b""))
                    if edge == "before":
                        orphan, = Path(directory).glob(".journal-v1-*")
                        orphan_bytes = orphan.read_bytes()
                        code, out, _ = run_cli("journal", "--file", orphan)
                        self.assertEqual((code, out), (1, ""))
                        self.assertEqual(orphan.read_bytes(), orphan_bytes)
                    code, out, err = run_cli(*read)
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(json.loads(out)["status"], expected)
                    self.assertEqual(run_cli(*write, "result_received")[0], 0)
                    latest = path.read_bytes()
                    self.assertEqual(run_cli(*write, "result_received")[0], 0)
                    self.assertEqual(path.read_bytes(), latest)
                    snapshot = json.loads(latest)["snapshot"]
                    self.assertEqual([row["kind"] for row in snapshot["observations"]],
                                     ["sent", "accepted", "result_received"])
