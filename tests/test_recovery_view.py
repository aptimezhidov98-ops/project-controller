"""One read-only recovery sheet; caller-supplied evidence is never execution authority."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli, task

from project_controller.task_plan import inspect_plan


def encoded(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def envelope(*tasks, project="demo"):
    return {"schema_version": 1, "project": project, "tasks": list(tasks)}


def row(document):
    return next(item for item in inspect_plan(document)["tasks"] if item["id"] == "A")


def event(target, kind, event_id=None):
    value = {**target, "event_id": event_id or kind, "kind": kind}
    if kind in ("result_received", "result_verified"):
        value["result_sha256"] = "b" * 64
    return value


class RecoveryViewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.paths = {name: self.root / ("private-" + name + ".json") for name in
                      ("plan", "checkpoint", "observation", "activity", "dispatch", "journal")}
        self.pins = {}
        selected = task("A")
        selected["assignment_id"] = "plan-job-A"
        self.plan = envelope(selected, task("B", "A"), task("D"))
        self.revision = row(self.plan)["input_revision"]
        self.attempt = "try-1"
        self.target = {"task_id": "A", "input_revision": self.revision, "attempt_id": self.attempt}
        ci = {"id": "A", "repository": "example/demo", "pull_request": 7, "head_sha": "a" * 40,
              "run_id": 10, "run_attempt": 2, "input_revision": self.revision}
        self.checkpoint = envelope({**ci, "completed": True, "depends_on": []})
        self.observation = envelope(ci)
        self.activity = envelope({"id": "A", "revision": self.revision,
                                  "observations": [{"kind": "active", "revision": self.revision, "at": 1000}]})
        self.dispatch = {"schema_version": 1, "target": self.target,
                         "observations": [event(self.target, "sent"), event(self.target, "accepted")]}
        simulation = [event(self.target, kind, "simulation-" + kind) for kind in ("sent", "accepted", "result_received")]
        simulation[-1]["result_sha256"] = sha(json.dumps(["local-journal-v1", self.target], sort_keys=True).encode("ascii"))
        self.journal = {"schema_version": 1, "evidence_source": "simulated",
                        "snapshot": {"schema_version": 1, "target": self.target, "observations": simulation}}
        for name in self.paths:
            self.write(name, getattr(self, name))

    def write(self, name, value):
        data = value if isinstance(value, bytes) else encoded(value)
        self.paths[name].write_bytes(data)
        self.pins[name] = sha(data)

    def flags(self, *, project="demo", name="A", revision=None, attempt=None, resume=True,
              activity=True, dispatch=True, journal=True, pins=None, as_of="1100"):
        pins = self.pins | (pins or {})
        args = ["recovery-view", "--plan", self.paths["plan"], pins["plan"], "--project", project,
                "--task", name, "--input-revision", revision or self.revision,
                "--execution-attempt", attempt or self.attempt]
        if resume:
            args += ["--resume", self.paths["checkpoint"], pins["checkpoint"], self.paths["observation"], pins["observation"]]
        if activity:
            args += ["--activity", self.paths["activity"], pins["activity"], "--as-of", as_of]
        for source, included in (("dispatch", dispatch), ("journal", journal)):
            if included:
                args += ["--" + source, self.paths[source], pins[source]]
        return args

    def report(self, *, code=0, flags=None, **options):
        rc, out, err = run_cli(*(flags if flags is not None else self.flags(**options)))
        self.assertEqual((rc, err), (code, ""), out)
        data = json.loads(out)
        self.assertEqual((data["schema_version"], data["kind"], data["status"]),
                         (1, "local_recovery_view_v1", "observed" if code == 0 else "recheck"))
        for field in ("execution", "authorization", "acceptance"):
            self.assertEqual(data[field], "not_evaluated")
        self.assertEqual(data["transmission"], "not_performed")
        self.assertEqual(set(data["sources"]), {"plan", "resume", "activity", "dispatch", "journal"})
        for value in (str(self.root), "private-plan", "PRIVATE imported goal", "example/demo"):
            self.assertNotIn(value, out)
        return data

    def test_exact_matched_sources_separate_plan_assignment_ci_attempt_and_execution_attempt(self):
        report = self.report()
        self.assertEqual(report["target"], {"project": "demo", "task": "A", "input_revision": self.revision,
                                            "execution_attempt": "try-1"})
        source = report["sources"]
        self.assertTrue(all(value["status"] == "observed" for value in source.values()))
        plan = source["plan"]
        self.assertEqual((plan["assignment_id"], plan["computed_input_revision"], plan["definition_revision"], plan["stage"]),
                         ("plan-job-A", self.revision, row(self.plan)["definition_revision"], "assigned"))
        for name in ("plan", "activity", "dispatch", "journal"):
            self.assertEqual((source[name]["expected_sha256"], source[name]["sha256"]), (self.pins[name], self.pins[name]))
        resume = source["resume"]
        self.assertEqual((resume["association"], resume["evidence"], resume["disposition"], resume["recorded_completion"],
                          resume["completion_scope"]), ("input_revision_only", "matched", "completed", True, "historical_checkpoint_only"))
        for name in ("checkpoint", "observation"):
            part = resume[name]
            self.assertEqual((part["status"], part["expected_sha256"], part["sha256"]), ("observed", self.pins[name], self.pins[name]))
            self.assertEqual((part["ci"]["run_id"], part["ci"]["run_attempt"], part["ci"]["head_sha"], part["ci"]["input_revision"]),
                             (10, 2, "a" * 40, self.revision))
        self.assertTrue(resume["checkpoint"]["ci"]["completed"])
        self.assertEqual((source["activity"]["association"], source["activity"]["reported_status"], source["activity"]["as_of"]),
                         ("input_revision_only", "active", 1100))
        self.assertNotIn("execution_attempt", source["activity"])
        for name, status, evidence in (("dispatch", "accepted", "caller_supplied"), ("journal", "result_received", "simulated")):
            self.assertEqual((source[name]["association"], source[name]["reported_status"], source[name]["evidence_source"]),
                             ("task_input_revision_execution_attempt_only", status, evidence))

    def test_plan_project_input_and_missing_assignment_do_not_confirm_current_evidence(self):
        changed = deepcopy(self.plan)
        changed["project"] = "other"
        self.write("plan", changed)
        source = self.report(code=4)["sources"]
        self.assertEqual((source["plan"]["status"], source["plan"]["reason"]), ("stale", "project_mismatch"))
        self.assertEqual(source["dispatch"]["reported_status"], "accepted")
        self.assertNotEqual(source["dispatch"]["status"], "observed")
        self.write("plan", self.plan)
        source = self.report(code=4, revision="f" * 64)["sources"]
        self.assertEqual((source["plan"]["status"], source["plan"]["reason"]), ("stale", "input_revision_mismatch"))
        self.assertEqual(source["plan"]["computed_input_revision"], self.revision)
        changed = deepcopy(self.plan)
        changed["tasks"][0].pop("assignment_id")
        self.write("plan", changed)
        source = self.report(code=4, revision=row(changed)["input_revision"])["sources"]
        self.assertEqual((source["plan"]["status"], source["plan"]["reason"], source["plan"]["assignment_id"]),
                         ("unconfirmed", "assignment_missing", None))

    def test_absent_or_old_dispatch_not_promoted_by_simulated_result(self):
        source = self.report(code=4, dispatch=False)["sources"]
        self.assertEqual(source["dispatch"]["status"], "not_supplied")
        self.assertEqual((source["journal"]["status"], source["journal"]["reported_status"], source["journal"]["evidence_source"]),
                         ("observed", "result_received", "simulated"))
        for changed, expected in (({"attempt_id": "try-0"}, "attempt_mismatch"),
                                  ({"input_revision": "0" * 64}, "input_revision_mismatch")):
            target = {**self.target, **changed}
            self.write("dispatch", {"schema_version": 1, "target": target, "observations": [event(target, "result_received")]})
            source = self.report(code=4)["sources"]
            self.assertEqual((source["dispatch"]["status"], source["dispatch"]["reason"], source["dispatch"]["reported_status"]),
                             ("stale", expected, "result_received"))
            self.assertEqual(source["journal"]["evidence_source"], "simulated")

    def test_all_reported_dispatch_states_remain_observations_and_unknown_requires_recheck(self):
        for status in ("not_sent", "sent", "accepted", "result_received", "result_verified", "unknown"):
            observations = [] if status == "unknown" else [event(self.target, status)]
            if status == "result_verified":
                observations.insert(0, event(self.target, "result_received"))
            self.write("dispatch", {"schema_version": 1, "target": self.target, "observations": observations})
            source = self.report(code=4 if status == "unknown" else 0, resume=False, activity=False, journal=False)["sources"]
            self.assertEqual(source["dispatch"]["reported_status"], status)
            self.assertEqual(source["dispatch"]["status"], "unconfirmed" if status == "unknown" else "observed")
            self.assertEqual(source["dispatch"]["reported_reason"], "no_current_evidence" if status == "unknown" else "reported_observation")

    def test_resume_preserves_previous_completion_as_historical_when_ci_attempt_changes(self):
        changed = deepcopy(self.observation)
        changed["tasks"][0]["run_attempt"] = 3
        self.write("observation", changed)
        resume = self.report(code=4)["sources"]["resume"]
        self.assertEqual((resume["status"], resume["evidence"], resume["disposition"], resume["recorded_completion"],
                          resume["completion_scope"]), ("stale", "stale", "completed", True, "historical_checkpoint_only"))
        self.assertEqual((resume["checkpoint"]["ci"]["run_attempt"], resume["observation"]["ci"]["run_attempt"]), (2, 3))
        self.assertTrue(resume["checkpoint"]["ci"]["completed"])
        self.assertEqual((resume["checkpoint"]["status"], resume["observation"]["status"]), ("observed", "observed"))

    def test_activity_is_input_only_and_other_project_or_revision_is_historical(self):
        other = deepcopy(self.activity)
        other["project"] = "other"
        self.write("activity", other)
        activity = self.report(code=4)["sources"]["activity"]
        self.assertEqual((activity["status"], activity["reason"], activity["reported_status"], activity["association"]),
                         ("stale", "project_mismatch", "active", "input_revision_only"))
        other = deepcopy(self.activity)
        other["tasks"][0]["revision"] = "1" * 64
        other["tasks"][0]["observations"][0]["revision"] = "1" * 64
        self.write("activity", other)
        activity = self.report(code=4)["sources"]["activity"]
        self.assertEqual((activity["status"], activity["reason"], activity["reported_status"]), ("stale", "input_revision_mismatch", "active"))
        old = deepcopy(self.activity)
        old["tasks"][0]["observations"][0]["at"] = 100
        self.write("activity", old)
        activity = self.report(code=4)["sources"]["activity"]
        self.assertEqual((activity["status"], activity["reported_status"], activity["reported_reason"]),
                         ("unconfirmed", "unknown", "stale_observation"))
        self.assertNotIn("execution_attempt", activity)

    def test_wrong_pins_unreadable_invalid_and_omitted_sources_are_distinct_and_args_precede_io(self):
        source = self.report(code=4, pins={"dispatch": "0" * 64})["sources"]["dispatch"]
        self.assertEqual((source["status"], source["expected_sha256"], source["sha256"]), ("pin_mismatch", "0" * 64, None))
        journal = self.report(code=4, pins={"journal": "0" * 64})["sources"]["journal"]
        self.assertEqual((journal["status"], journal["sha256"]), ("pin_mismatch", None))
        self.assertIsNone(journal["reported_status"])
        resume = self.report(code=4, pins={"checkpoint": "0" * 64})["sources"]["resume"]
        self.assertEqual(resume["checkpoint"]["status"], "pin_mismatch")
        self.assertIsNone(resume["recorded_completion"])
        self.paths["observation"].unlink()
        resume = self.report(code=4)["sources"]["resume"]
        self.assertEqual((resume["status"], resume["checkpoint"]["status"], resume["observation"]["status"],
                          resume["recorded_completion"], resume["completion_scope"]),
                         ("unconfirmed", "observed", "unreadable", True, "historical_checkpoint_only"))
        self.assertTrue(resume["checkpoint"]["ci"]["completed"])
        self.assertIsNone(resume["observation"]["sha256"])
        self.write("observation", self.observation)
        self.write("activity", b"[]")
        activity = self.report(code=4)["sources"]["activity"]
        self.assertEqual((activity["status"], activity["sha256"]), ("invalid", self.pins["activity"]))
        self.write("activity", self.activity)
        self.paths["journal"].unlink()
        journal = self.report(code=4)["sources"]["journal"]
        self.assertEqual((journal["status"], journal["sha256"]), ("unreadable", None))
        self.write("journal", self.journal)
        omitted = self.report(code=4, resume=False, activity=False, dispatch=False, journal=False)["sources"]
        self.assertEqual(omitted["plan"]["status"], "observed")
        self.assertTrue(all(omitted[name]["status"] == "not_supplied" for name in ("resume", "activity", "dispatch", "journal")))
        flags = self.flags()
        without_time = flags[:]
        at = without_time.index("--as-of")
        del without_time[at:at + 2]
        incomplete = flags[:]
        at = incomplete.index("--execution-attempt")
        del incomplete[at:at + 2]
        bad_pin = flags[:]
        bad_pin[bad_pin.index("--plan") + 2] = "bad-pin"
        for arguments in (without_time, incomplete, bad_pin, [*flags, "--project", "demo"],
                          [*flags, "--dispatch", self.paths["dispatch"], self.pins["dispatch"]],
                          [*flags, "--resume", self.paths["checkpoint"], self.pins["checkpoint"], self.paths["observation"], self.pins["observation"]],
                          [*self.flags(activity=False), "--as-of", "1100"],
                          [*flags, "--as-of", "1100"]):
            with (self.subTest(arguments=arguments), patch("project_controller.task_plan.read_local_bytes", side_effect=AssertionError("IO")),
                  patch("project_controller.journal._read_journal", side_effect=AssertionError("journal IO"))):
                self.assertEqual(run_cli(*arguments)[:2], (2, ""))
        with patch("project_controller.task_plan.read_local_bytes", side_effect=KeyboardInterrupt):
            self.assertEqual(run_cli(*flags)[:2], (130, ""))

    def test_real_cli_reopen_preserves_every_source_and_legacy_read_only_commands(self):
        flags = self.flags()
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.root.iterdir()}
        commands = (("plan", "--file", self.paths["plan"]),
                    ("resume", "--checkpoint", self.paths["checkpoint"], "--observation", self.paths["observation"]),
                    ("activity", "--file", self.paths["activity"], "--as-of", "1100"),
                    ("dispatch", "--file", self.paths["dispatch"]), ("journal", "--file", self.paths["journal"]))
        legacy = [run_cli(*command) for command in commands]
        self.assertTrue(all(item[0] == 0 and item[2] == "" for item in legacy))
        expected = self.report(flags=flags)
        actual = subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, flags)],
                                capture_output=True, timeout=15, check=False)
        self.assertEqual((actual.returncode, actual.stderr), (0, b""))
        self.assertEqual(json.loads(actual.stdout), expected)
        self.assertEqual([run_cli(*command) for command in commands], legacy)
        self.assertEqual(set(self.root.iterdir()), set(before))
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before}, before)
