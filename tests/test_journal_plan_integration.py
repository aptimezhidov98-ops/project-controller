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
    def test_combined_read_only_check_uses_applicable_independent_review_for_plan_readiness(self):
        a, b, c, d = task("A"), task("B", "A"), task("C", "B"), task("D")
        a["assignment_id"] = "assignment-1"
        document = {"schema_version": 1, "project": "demo", "tasks": [a, b, c, d]}

        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / "plan.json"
            journal = Path(directory) / "simulation.json"
            plan.write_text(json.dumps(document), encoding="utf-8")
            code, out, err = run_cli("plan", "--file", plan)
            self.assertEqual((code, err), (0, ""))
            original_a = next(row for row in json.loads(out)["tasks"] if row["id"] == "A")
            pins = {"assignment_id": a["assignment_id"], "input_revision": original_a["input_revision"],
                    "artifact_sha256": "a" * 64, "tree": "b" * 40}
            code, out, err = run_cli("journal", "--file", journal, "--task-id", "A",
                                     "--input-revision", pins["input_revision"],
                                     "--attempt-id", "local-1", "--through", "result_received")
            self.assertEqual((code, err), (0, ""))
            legacy = code, out, err
            simulated = json.loads(out)
            self.assertEqual(simulated.pop("next_action"), "review_result")
            self.assertEqual((simulated["status"], simulated["evidence_source"], simulated["authorization"]),
                             ("result_received", "simulated", "not_evaluated"))
            journal_content = journal.read_bytes(), journal.stat().st_mtime_ns
            files = set(Path(directory).iterdir())

            def check(a_stage, b_stage, c_stage="blocked", *, alignment="match", reason=None):
                plan.write_text(json.dumps(document), encoding="utf-8")
                original_plan = plan.read_bytes(), plan.stat().st_mtime_ns
                official_plan = run_cli("plan", "--file", plan)
                self.assertEqual((official_plan[0], official_plan[2]), (0, ""))
                code, out, err = run_cli("journal", "--file", journal, "--plan", plan,
                                         "--expect-attempt", "local-1")
                self.assertEqual((code, err), (0, ""))
                report = json.loads(out)
                self.assertEqual(report["journal"], simulated)
                self.assertEqual(report["alignment"], {"status": alignment, "reason": reason})
                self.assertEqual(report["plan"], json.loads(official_plan[1]))
                self.assertEqual([(row["id"], row["stage"]) for row in report["plan"]["tasks"]],
                                 [("A", a_stage), ("B", b_stage), ("C", c_stage), ("D", "ready")])
                self.assertEqual(report["preparation_candidates"], ["D"])
                self.assertEqual(run_cli("journal", "--file", journal), legacy)
                self.assertEqual(run_cli("plan", "--file", plan), official_plan)
                self.assertEqual((plan.read_bytes(), plan.stat().st_mtime_ns), original_plan)
                self.assertEqual((journal.read_bytes(), journal.stat().st_mtime_ns), journal_content)
                self.assertEqual(set(Path(directory).iterdir()), files)

            check("assigned", "blocked")
            a["result"] = {**pins, "definition_revision": original_a["definition_revision"],
                           "author": "builder"}
            a["review"] = {**pins, "reviewer": "builder", "decision": "accepted"}
            check("produced", "blocked")
            a["review"]["reviewer"] = "independent"
            check("accepted", "ready")
            b["assignment_id"] = "downstream-1"
            plan.write_text(json.dumps(document), encoding="utf-8")
            code, out, err = run_cli("plan", "--file", plan)
            self.assertEqual((code, err), (0, ""))
            fresh_b = next(row for row in json.loads(out)["tasks"] if row["id"] == "B")
            b_pins = {"assignment_id": b["assignment_id"], "input_revision": fresh_b["input_revision"],
                      "artifact_sha256": "c" * 64, "tree": "d" * 40}
            b["result"] = {**b_pins, "author": "builder", "definition_revision": fresh_b["definition_revision"]}
            b["review"] = {**b_pins, "reviewer": "independent", "decision": "accepted"}
            check("accepted", "accepted", "ready")

            # Old accepted records and the saved simulated receipt cannot carry
            # downstream readiness over to a different upstream assignment.
            a["assignment_id"] = "assignment-2"
            check("assigned", "blocked", alignment="stale", reason="input_revision_mismatch")

    def test_combined_check_rejects_malformed_either_file_without_partial_or_private_output(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / "private-plan.json"
            journal = Path(directory) / "private-simulation.json"
            raw_plan = b'{"schema_version":1,"project":"sample","tasks":[]}'
            plan.write_bytes(raw_plan)
            code, _, err = run_cli("journal", "--file", journal, "--task-id", "A",
                                   "--input-revision", "a" * 64, "--attempt-id", "local-1",
                                   "--through", "sent")
            self.assertEqual((code, err), (0, ""))
            contents = {journal: journal.read_bytes(), plan: raw_plan}
            files = set(Path(directory).iterdir())
            for broken in (journal, plan):
                with self.subTest(broken=broken.name):
                    broken.write_bytes(b'{"private-payload-marker":')
                    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in contents}
                    code, out, err = run_cli("journal", "--file", journal, "--plan", plan,
                                             "--expect-attempt", "local-1")
                    self.assertEqual((code, out), (1, ""))
                    self.assertTrue(err)
                    for private in (str(directory), plan.name, journal.name, "private-payload-marker", "Traceback"):
                        self.assertNotIn(private, err)
                    self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in contents}, before)
                    self.assertEqual(set(Path(directory).iterdir()), files)
                    broken.write_bytes(contents[broken])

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
