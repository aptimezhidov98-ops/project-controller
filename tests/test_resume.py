"""Public contract for offline checkpoint reconciliation."""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli, task


def seen(task_id, **changes):
    return {"id": task_id, "repository": "example/demo", "pull_request": 7,
            "head_sha": "a" * 40, "run_id": 11, "run_attempt": 1,
            "input_revision": "b" * 64, **changes}


def saved(task_id, *deps, completed=False):
    return dict(seen(task_id), depends_on=list(deps), completed=completed)


def envelope(*tasks):
    return {"schema_version": 1, "project": "demo", "tasks": list(tasks)}


def row(task_id, evidence, reason, disposition):
    return {"id": task_id, "evidence": evidence, "reason": reason, "disposition": disposition}


def encoded(data):
    return data if isinstance(data, bytes) else json.dumps(data).encode()


class ResumeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.checkpoint = self.directory / "checkpoint.json"
        self.observation = self.directory / "observation.json"

    def run_resume(self, checkpoint, observation):
        self.checkpoint.write_bytes(encoded(checkpoint))
        self.observation.write_bytes(encoded(observation))
        with patch("socket.socket.connect", side_effect=AssertionError("network")), \
                patch("subprocess.Popen", side_effect=AssertionError("dispatch")):
            result = run_cli("resume", "--checkpoint", self.checkpoint, "--observation", self.observation)
        self.assertEqual(self.checkpoint.read_bytes(), encoded(checkpoint))
        self.assertEqual(self.observation.read_bytes(), encoded(observation))
        self.assertEqual(set(self.directory.iterdir()), {self.checkpoint, self.observation})
        return result

    def report(self, checkpoint, observation):
        code, out, err = self.run_resume(checkpoint, observation)
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)

    def test_same_sha_new_attempt_requires_recheck(self):
        actual = self.report(envelope(saved("A")), envelope(seen("A", run_attempt=2)))
        self.assertEqual(actual, envelope(row("A", "stale", "evidence_changed", "recheck")))

    def test_plan_changed_accepted_output_invalidates_only_dependent_resume_evidence(self):
        a, b, d = task("A"), task("B", "A"), task("D")
        a["assignment_id"] = "run-A"
        plan = envelope(a, b, d)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"

            def plan_rows(document):
                path.write_bytes(encoded(document))
                code, out, err = run_cli("plan", "--file", path)
                self.assertEqual((code, err), (0, ""))
                return {item["id"]: item for item in json.loads(out)["tasks"]}

            def observations(rows):
                return envelope(*(seen(key, input_revision=rows[key]["input_revision"])
                                  for key in ("A", "B", "D")))

            original_a = plan_rows(plan)["A"]
            pins = {"assignment_id": a["assignment_id"], "input_revision": original_a["input_revision"],
                    "artifact_sha256": "a" * 64, "tree": "b" * 40}
            a["result"] = {**pins, "definition_revision": original_a["definition_revision"],
                           "author": "builder"}
            a["review"] = {**pins, "reviewer": "reviewer", "decision": "accepted"}
            before = plan_rows(plan)
            self.assertEqual(before["A"]["stage"], "accepted")
            checkpoint = envelope(*(dict(item, completed=item["id"] == "A", depends_on=source["depends_on"])
                                    for item, source in zip(observations(before)["tasks"], plan["tasks"])))
            completed = row("A", "matched", None, "completed")
            independent = row("D", "matched", None, "ready")
            self.assertEqual(self.report(checkpoint, observations(before)),
                             envelope(completed, row("B", "matched", None, "ready"), independent))

            for field, value in (("artifact_sha256", "d" * 64), ("tree", "e" * 40)):
                with self.subTest(field=field):
                    changed = deepcopy(plan)
                    for part in ("result", "review"):
                        changed["tasks"][0][part][field] = value
                    after = plan_rows(changed)
                    self.assertEqual(self.report(checkpoint, observations(after)),
                                     envelope(completed, row("B", "stale", "evidence_changed", "recheck"),
                                              independent))
                    self.assertEqual(after["A"], before["A"])
                    self.assertEqual(after["B"]["definition_revision"], before["B"]["definition_revision"])
                    self.assertNotEqual(after["B"]["input_revision"], before["B"]["input_revision"])
                    self.assertEqual(after["D"], before["D"])

    def test_completed_history_survives_stale_missing_or_wrong_target(self):
        for observation, evidence, reason in (
            (envelope(), "unverified", "missing_observation"),
            (envelope(seen("A", pull_request=8, run_attempt=2)), "unverified", "target_mismatch"),
            (envelope(seen("A", repository="other/demo")), "unverified", "target_mismatch"),
            (envelope(seen("A", head_sha="c" * 40)), "stale", "evidence_changed"),
            (envelope(seen("A", run_id=12)), "stale", "evidence_changed"),
            (envelope(seen("A", input_revision="d" * 64)), "stale", "evidence_changed"),
            (envelope(seen("A")), "matched", None),
        ):
            for completed in (False, True):
                with self.subTest(evidence=evidence, observation=observation, completed=completed):
                    expected = "completed" if completed else ("ready" if evidence == "matched" else "recheck")
                    self.assertEqual(self.report(envelope(saved("A", completed=completed)), observation),
                                     envelope(row("A", evidence, reason, expected)))

    def test_stale_grandparent_blocks_descendant_through_matched_completed_parent(self):
        checkpoint = envelope(saved("D"), saved("C", "B"), saved("B", "A", completed=True),
                              dict(saved("A", completed=True), run_id=99), saved("E", "C"))
        before = envelope(seen("A", run_id=99), seen("B"), seen("C"), seen("D"), seen("E"))
        after = envelope(seen("E"), seen("A", run_id=99, run_attempt=2), seen("D"), seen("B"), seen("C"))
        common = [row("B", "matched", None, "completed"), row("C", "matched", None, "ready"),
                  row("D", "matched", None, "ready"), row("E", "matched", None, "blocked")]
        self.assertEqual(self.report(checkpoint, before),
                         envelope(row("A", "matched", None, "completed"), *common))
        self.assertEqual(self.report(checkpoint, after),
                         envelope(row("A", "stale", "evidence_changed", "completed"),
                                  common[0], row("C", "matched", None, "blocked"), *common[2:]))
        self.assertEqual(self.report(checkpoint, envelope(seen("A", run_id=99), seen("B"), seen("D"), seen("E"))),
                         envelope(row("A", "matched", None, "completed"), common[0],
                                  row("C", "unverified", "missing_observation", "recheck"), *common[2:]))
        # Repetition of the initial observation is a replay, not a remembered high-water mark.
        self.assertEqual(self.report(checkpoint, before),
                         envelope(row("A", "matched", None, "completed"), *common))

    def test_replay_is_byte_stable_despite_order_and_irrelevant_observations(self):
        first = self.run_resume(envelope(saved("B"), saved("A")), envelope(seen("A"), seen("B")))
        replay = self.run_resume(envelope(saved("A"), saved("B")),
                                 envelope(seen("extra"), seen("B"), seen("A")))
        self.assertEqual((first[0], first[2]), (0, ""))
        self.assertEqual(replay, first)
        self.assertEqual(json.loads(replay[1]), envelope(row("A", "matched", None, "ready"),
                                                         row("B", "matched", None, "ready")))

    def rejected(self, checkpoint, observation):
        code, stdout, stderr = self.run_resume(checkpoint, observation)
        self.assertEqual((code, stdout), (1, ""))
        self.assertTrue(stderr)
        self.assertNotIn(str(self.directory), stderr)
        self.assertNotIn("Traceback", stderr)

    def test_invalid_graph_or_identity_rejects_complete_report(self):
        for invalid in (
            envelope(saved("A"), saved("A")), envelope(saved("A", "missing")),
            envelope(saved("A", "A")), envelope(saved("A", "B"), saved("B", "A")),
            envelope(saved("A"), saved("B", "A", "A")), envelope(saved("A", completed=1)),
            envelope(dict(saved("A"), depends_on="B")), envelope(dict(saved("A"), id="../A")),
        ):
            with self.subTest(invalid=invalid):
                self.rejected(invalid, envelope(seen("A")))
        for invalid in (
            dict(envelope(seen("A")), project="other"), envelope(seen("A"), seen("A")),
            envelope(seen("extra", run_attempt=False)), envelope(seen("A", run_id=1.0)),
            envelope(seen("A", pull_request=0)), envelope(seen("A", input_revision="b" * 63)),
            envelope(seen("A", head_sha="z" * 40)), envelope(dict(seen("A"), unknown=1)),
            dict(envelope(seen("A")), schema_version=True), dict(envelope(seen("A")), schema_version=1.0),
        ):
            with self.subTest(invalid=invalid):
                self.rejected(envelope(saved("A")), invalid)

    def test_task_and_dependency_bounds(self):
        task_ids = [f"t{i:03}" for i in range(128)]
        checkpoint = envelope(*(saved(t, completed=True) for t in task_ids))
        observation = envelope(*(seen(t) for t in task_ids))
        checkpoint["tasks"][-1] = saved(task_ids[-1], *task_ids[:32])
        actual = self.report(checkpoint, observation)["tasks"]
        self.assertEqual(len(actual), 128)
        self.assertEqual(actual[-1], row(task_ids[-1], "matched", None, "ready"))
        self.rejected(checkpoint, envelope(*observation["tasks"], seen("extra")))
        self.rejected(envelope(*checkpoint["tasks"], saved("extra")), observation)
        checkpoint["tasks"][-1] = saved(task_ids[-1], *task_ids[:33])
        self.rejected(checkpoint, observation)

    def test_both_local_inputs_reject_duplicate_members_invalid_encoding_and_oversize(self):
        for document in (b'{"schema_version":1,"schema_version":1,"project":"demo","tasks":[]}',
                         b'{"schema_version":1,"project":"demo","tasks":[]}\xff',
                         encoded(envelope()) + b" " * (1024 * 1024)):
            for bad_first in (True, False):
                with self.subTest(length=len(document), bad_first=bad_first):
                    self.rejected(document, envelope()) if bad_first else self.rejected(envelope(), document)

    def test_missing_directory_and_url_input_do_not_emit_partial_reports(self):
        self.checkpoint.write_bytes(encoded(envelope(saved("A"))))
        for bad in (self.directory, self.observation, "https://example.invalid/observation"):
            with self.subTest(path=bad), patch("socket.socket.connect", side_effect=AssertionError("network")):
                code, out, err = run_cli("resume", "--checkpoint", self.checkpoint, "--observation", bad)
                self.assertEqual((code, out), (1, ""))
                self.assertNotIn(str(self.directory), err)
                self.assertNotIn(str(bad), err)
                self.assertNotIn("Traceback", err)

    def test_invalid_arguments_never_begin_reading_and_interrupt_is_not_a_bad_file(self):
        for flags in ([], ["--checkpoint", "c"], ["--check", "c", "--observation", "o"],
                      ["--checkpoint", "c", "--obs", "o"], ["--checkpoint", "c", "--checkpoint=c", "--observation", "o"],
                      ["--checkpoint", "c", "--observation=o", "--observation", "o"]):
            with self.subTest(flags=flags), patch("os.lstat", side_effect=AssertionError("unexpected read")):
                code, out, _ = run_cli("resume", *flags)
                self.assertEqual((code, out), (2, ""))
        with patch("os.lstat", side_effect=KeyboardInterrupt):
            code, out, err = run_cli("resume", "--checkpoint", self.checkpoint, "--observation", self.observation)
            self.assertEqual((code, out), (130, ""))
            self.assertNotIn("Traceback", err)

    def test_conflicting_head_for_same_logical_target_cannot_make_tasks_ready(self):
        checkpoint = envelope(saved("A"), dict(saved("B", completed=True), repository="Example/Demo",
                                                head_sha="c" * 40, run_id=12),
                              dict(saved("C"), pull_request=8))
        observation = envelope(seen("C", pull_request=8),
                               seen("B", repository="Example/Demo", head_sha="c" * 40, run_id=12),
                               seen("A"))
        self.assertEqual(self.report(checkpoint, observation),
                         envelope(row("A", "unverified", "conflicting_observation", "recheck"),
                                  row("B", "unverified", "conflicting_observation", "completed"),
                                  row("C", "matched", None, "ready")))

    def test_conflicting_attempts_only_affect_the_same_run_and_block_dependents(self):
        checkpoint = envelope(saved("A", completed=True), dict(saved("B"), run_attempt=2),
                              dict(saved("C", "A"), run_id=12),
                              dict(saved("D"), run_id=12, input_revision="c" * 64))
        observation = envelope(seen("D", run_id=12, input_revision="c" * 64), seen("C", run_id=12),
                               seen("B", run_attempt=2), seen("A"))
        self.assertEqual(self.report(checkpoint, observation),
                         envelope(row("A", "unverified", "conflicting_observation", "completed"),
                                  row("B", "unverified", "conflicting_observation", "recheck"),
                                  row("C", "matched", None, "blocked"), row("D", "matched", None, "ready")))

    def test_distinct_inputs_and_distinct_runs_are_not_conflicting_observations(self):
        checkpoint = envelope(saved("A"), dict(saved("B"), input_revision="c" * 64),
                              dict(saved("C"), run_id=12, run_attempt=2))
        observation = envelope(seen("A"), seen("B", input_revision="c" * 64),
                               seen("C", run_id=12, run_attempt=2))
        self.assertEqual(self.report(checkpoint, observation), envelope(
            row("A", "matched", None, "ready"), row("B", "matched", None, "ready"),
            row("C", "matched", None, "ready")))

    def test_extra_current_row_can_indicate_conflict_without_becoming_a_task(self):
        checkpoint = envelope(saved("A"), saved("B"), saved("C"))
        observation = envelope(seen("A", run_attempt=2), seen("C", repository="other/demo"),
                               seen("extra", repository="Example/Demo", run_attempt=3))
        self.assertEqual(self.report(checkpoint, observation),
                         envelope(row("A", "unverified", "conflicting_observation", "recheck"),
                                  row("B", "unverified", "missing_observation", "recheck"),
                                  row("C", "unverified", "target_mismatch", "recheck")))

    def test_run_conflict_across_prs_blocks_only_matching_run_and_dependencies(self):
        checkpoint = envelope(saved("A", completed=True), dict(saved("B", "A"), pull_request=8, run_id=12),
                              dict(saved("C"), repository="other/demo", head_sha="c" * 40, run_attempt=3),
                              dict(saved("D"), pull_request=9, run_id=13, head_sha="d" * 40, run_attempt=4),
                              dict(saved("E"), pull_request=11, repository="Example/Demo"))
        original = [seen("A"), seen("B", pull_request=8, run_id=12),
                    seen("C", repository="other/demo", head_sha="c" * 40, run_attempt=3),
                    seen("D", pull_request=9, run_id=13, head_sha="d" * 40, run_attempt=4),
                    seen("E", pull_request=11, repository="Example/Demo")]
        unrelated = [row("C", "matched", None, "ready"), row("D", "matched", None, "ready")]
        expected = envelope(row("A", "unverified", "conflicting_observation", "completed"),
                            row("B", "matched", None, "blocked"), *unrelated,
                            row("E", "unverified", "conflicting_observation", "recheck"))
        for contradictory in ({"head_sha": "f" * 40}, {"run_attempt": 2}):
            extra = seen("extra", repository="EXAMPLE/demo", pull_request=10, **contradictory)
            for items in ([*original, extra], [extra, *reversed(original)]):
                with self.subTest(contradictory=contradictory, first=items[0]["id"]):
                    self.assertEqual(self.report(checkpoint, envelope(*items)), expected)

    def test_consistent_run_evidence_across_prs_allows_replay_without_changing_target_matching(self):
        checkpoint = envelope(saved("A", completed=True), dict(saved("B", "A"), pull_request=8),
                              dict(saved("C"), pull_request=9, repository="Example/Demo"))
        initial = [seen("A"), seen("B", pull_request=8), seen("C", pull_request=9)]
        repeat = [*reversed(initial), seen("extra1", repository="Example/Demo", pull_request=10),
                  seen("extra2", repository="Example/Demo", pull_request=10)]
        before = self.run_resume(checkpoint, envelope(*initial))
        self.assertEqual((before[0], before[2]), (0, ""))
        self.assertEqual(json.loads(before[1]),
                         envelope(row("A", "matched", None, "completed"), row("B", "matched", None, "ready"),
                                  row("C", "unverified", "target_mismatch", "recheck")))
        self.assertEqual(self.run_resume(checkpoint, envelope(*repeat)), before)
