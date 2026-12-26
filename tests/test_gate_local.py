"""Public acceptance of the single-file offline gate and its evidence boundaries."""

import builtins
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, call, patch

from test_plan_local import task
from test_quality_python import FILE, POLICY, TASK, raw, run_cli, sha

TREE = "b" * 40
ORIGINAL = b"import pkg.domain\n"
FORBIDDEN = b"from pkg.ui import render\n"
CLEAR = b"from pkg.domain import render\n"


class GateLocalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.paths = {key: self.directory / f"PRIVATE-{key}" for key in
                      ("plan", "policy", "original", "candidate")}

    def write_plan(self):
        snapshot = raw(self.plan)
        self.paths["plan"].write_bytes(snapshot)
        return sha(snapshot)

    def fixture(self, candidate=CLEAR, *, scope=None, policy=None):
        policy = raw(POLICY) if policy is None else policy
        for name, value in (("original", ORIGINAL), ("policy", policy), ("candidate", candidate)):
            self.paths[name].write_bytes(value)
        self.task = {"id": TASK, "scope": [FILE] if scope is None else scope,
                     "role": "engineer", "assignment_id": "job", "goal": "PRIVATE task goal",
                     "criteria": ["PRIVATE criterion"], "constraints": [], "depends_on": [],
                     "inputs": {"quality_policy": sha(policy), "quality_original": sha(ORIGINAL),
                                "reported_tests": "passed"}}
        self.plan = {"schema_version": 1, "project": "demo", "tasks": [self.task]}
        self.write_plan()
        code, out, err = run_cli("plan", "--file", self.paths["plan"])
        self.assertEqual((code, err), (0, ""))
        row, = json.loads(out)["tasks"]
        bindings = {"assignment_id": "job", "tree": TREE, "input_revision": row["input_revision"],
                    "artifact_sha256": sha(candidate)}
        self.task["result"] = {**bindings, "definition_revision": row["definition_revision"],
                               "author": "PRIVATE-engineer", "reference": "PRIVATE reference"}
        self.task["review"] = {**bindings, "reviewer": "PRIVATE-reviewer", "decision": "accepted"}
        self.flags = {**{"--" + key: path for key, path in self.paths.items()},
                      "--label": FILE, "--task": TASK, "--input-revision": row["input_revision"],
                      "--candidate-sha256": sha(candidate), "--tree": TREE,
                      "--reviewed-plan-sha256": self.write_plan()}

    def invoke(self, *, extra=(), **override):
        flags = {**self.flags, **{"--" + k.replace("_", "-"): v for k, v in override.items()}}
        obs = run_cli("gate", *(v for pair in flags.items() for v in pair), *extra)
        return obs

    def invoke_quality(self):
        quality_flags = {k: v for k, v in self.flags.items() if k not in ("--reviewed-plan-sha256", "--tree")}
        return run_cli("quality", *(v for pair in quality_flags.items() for v in pair))

    def assert_report(self, obs, code, verdict, review, quality):
        actual, out, err = obs
        self.assertEqual(actual, code, err)
        self.assertEqual(err, "")
        self.assertNotIn("PRIVATE", out)
        report = json.loads(out)
        quality_report = report.pop("quality")
        self.assertEqual(report, {
            "schema_version": 1, "task": TASK, "input_revision": self.flags["--input-revision"],
            "file": self.flags["--label"], "tree": self.flags["--tree"],
            "reviewed_plan_sha256": self.flags["--reviewed-plan-sha256"],
            "review_status": review, "verdict": verdict, "acceptance": "not_evaluated",
        })
        self.assertEqual(quality_report["verdict"], quality)
        # Reuse the public quality contract as a compatibility check, not as the gate oracle.
        _, quality_out, quality_err = self.invoke_quality()
        self.assertEqual(quality_err, "")
        self.assertEqual(quality_report, json.loads(quality_out))

    def assert_invalid(self, obs, code=1):
        actual, out, err = obs
        self.assertEqual((actual, out), (code, ""))
        self.assertTrue(err)
        self.assertNotIn("PRIVATE", err)
        self.assertNotIn("Traceback", err)

    def test_shared_pinned_file_api_preserves_binding_and_read_order(self):
        from project_controller.gate import FileGateEvidence, evaluate_file_gate
        from project_controller.local_file import read_local_bytes
        from project_controller.quality import (
            MAX_POLICY_BYTES,
            MAX_SOURCE_BYTES,
            FileEvidence,
            QualityError,
            evaluate_pinned_file,
            select_file_task,
        )

        self.fixture(FORBIDDEN)
        args = self.flags
        evidence = FileGateEvidence(TASK, args["--input-revision"], FILE, str(self.paths["policy"]),
                                    str(self.paths["original"]), str(self.paths["candidate"]),
                                    args["--candidate-sha256"], TREE)
        self.assertIsInstance(evidence, FileEvidence)
        task, row, _ = select_file_task(self.plan, evidence)
        reader = Mock(wraps=read_local_bytes)
        expected_reads = [
            call(evidence.policy, MAX_POLICY_BYTES, expected_sha256=task["inputs"]["quality_policy"]),
            call(evidence.original, MAX_SOURCE_BYTES, expected_sha256=task["inputs"]["quality_original"]),
            call(evidence.candidate, MAX_SOURCE_BYTES, expected_sha256=evidence.candidate_sha256),
        ]
        quality = evaluate_pinned_file(task, row, evidence, reader=reader)
        self.assertEqual(reader.call_args_list, expected_reads)
        code, out, err = self.invoke_quality()
        self.assertEqual((code, err, json.loads(out)), (3, "", quality))
        reader.reset_mock()
        result, review, verdict = evaluate_file_gate(task, row, evidence, reader=reader)
        self.assertEqual(reader.call_args_list, expected_reads)
        code, out, err = self.invoke()
        self.assertEqual((code, err), (3, ""))
        self.assertEqual((result, review, verdict),
                         (json.loads(out)["quality"], json.loads(out)["review_status"], json.loads(out)["verdict"]))

        no_pin = copy.deepcopy(task)
        no_pin["inputs"]["quality_policy"] = "invalid"
        change_set = copy.deepcopy(task)
        change_set["inputs"]["quality_mode"] = "change_set"
        base_commit = copy.deepcopy(task)
        base_commit["inputs"]["quality_base_commit"] = "a" * 40
        for evaluator, source, supplied in (
            (evaluate_pinned_file, task, replace(evidence, task="different")),
            (evaluate_pinned_file, task, replace(evidence, input_revision="c" * 64)),
            (evaluate_pinned_file, task, replace(evidence, label="other.py")),
            (evaluate_file_gate, task, replace(evidence, tree="invalid")),
            (evaluate_file_gate, task, replace(evidence, candidate_sha256="invalid")),
            (evaluate_pinned_file, no_pin, evidence),
            (evaluate_pinned_file, change_set, evidence),
            (evaluate_pinned_file, base_commit, evidence),
        ):
            with self.subTest(evaluator=evaluator.__name__, evidence=supplied, inputs=source["inputs"]):
                reader.reset_mock()
                with self.assertRaises(QualityError):
                    evaluator(source, row, supplied, reader=reader)
                reader.assert_not_called()
        reader.reset_mock()
        wrong_digest = replace(evidence, candidate_sha256="b" * 64)
        with self.assertRaisesRegex(QualityError, "SHA-256 pin"):
            evaluate_pinned_file(task, row, wrong_digest, reader=reader)
        self.assertEqual(reader.call_args_list, expected_reads[:2] + [
            call(evidence.candidate, MAX_SOURCE_BYTES, expected_sha256=wrong_digest.candidate_sha256),
        ])

    def test_public_file_evidence_rejects_foreign_row_and_unavailable_revision(self):
        from project_controller.gate import FileGateEvidence, evaluate_file_gate
        from project_controller.local_file import read_local_bytes
        from project_controller.quality import (
            QualityError,
            evaluate_pinned_file,
            select_file_task,
        )
        from project_controller.task_plan import inspect_plan

        self.fixture(CLEAR)
        peer = copy.deepcopy(self.task)
        peer["id"] = "other"
        for key in ("assignment_id", "result", "review"):
            peer.pop(key)
        plan = {**self.plan, "tasks": [self.task, peer]}
        rows = {row["id"]: row for row in inspect_plan(plan)["tasks"]}
        self.assertNotEqual(rows[TASK]["input_revision"], rows["other"]["input_revision"])
        evidence = FileGateEvidence(TASK, rows["other"]["input_revision"], FILE, str(self.paths["policy"]),
                                    str(self.paths["original"]), str(self.paths["candidate"]),
                                    self.flags["--candidate-sha256"], TREE)
        with self.assertRaises(QualityError):
            select_file_task(plan, evidence)
        for evaluator in (evaluate_pinned_file, evaluate_file_gate):
            with self.subTest(evaluator=evaluator.__name__):
                reader = Mock(wraps=read_local_bytes)
                with self.assertRaises(QualityError):
                    evaluator(self.task, rows["other"], evidence, reader=reader)
                reader.assert_not_called()

        peer["inputs"]["unavailable"] = None
        row = next(item for item in inspect_plan(plan)["tasks"] if item["id"] == "other")
        self.assertIsNone(row["input_revision"])
        for revision in (None, "A" * 64, "invalid"):
            with self.subTest(revision=revision):
                unavailable = replace(evidence, task="other", input_revision=revision)
                with self.assertRaises(QualityError):
                    select_file_task(plan, unavailable)
                reader = Mock(wraps=read_local_bytes)
                with self.assertRaises(QualityError):
                    evaluate_pinned_file(peer, row, unavailable, reader=reader)
                reader.assert_not_called()

    def test_green_functional_test_and_exact_acceptance_do_not_override_forbidden_import(self):
        self.fixture(FORBIDDEN)
        # This QA-owned demonstration runs separately from the gate. The code
        # works; the architectural rule still forbids its dependency.
        package = self.directory / "pkg"
        package.mkdir()
        (package / "__init__.py").write_bytes(b"")
        (package / "ui.py").write_bytes(b"def render(): return 'ok'\n")
        (package / "logic.py").write_bytes(FORBIDDEN)
        (self.directory / "test_demo.py").write_bytes(
            b"import unittest\nfrom pkg.logic import render\n"
            b"class Demo(unittest.TestCase):\n"
            b"    def test_result(self): self.assertEqual(render(), 'ok')\n"
        )
        suite = subprocess.run([sys.executable, "-B", "-m", "unittest", "-q", "test_demo"],
                               cwd=self.directory, capture_output=True, timeout=10, check=False)
        self.assertEqual(suite.returncode, 0, suite.stderr)
        self.assertIn(b"Ran 1 test", suite.stderr)
        self.assert_report(self.invoke(), 3, "blocked", "accepted", "rejected")

    def test_correction_needs_new_bytes_pin_and_new_review_of_the_actual_bytes(self):
        self.fixture(FORBIDDEN)
        self.paths["candidate"].write_bytes(CLEAR)
        self.assert_invalid(self.invoke())
        self.flags["--candidate-sha256"] = sha(CLEAR)
        self.assert_report(self.invoke(), 4, "unverified", "unverified", "clear")
        self.task["result"]["artifact_sha256"] = sha(CLEAR)
        self.flags["--reviewed-plan-sha256"] = self.write_plan()
        self.assert_report(self.invoke(), 4, "unverified", "unverified", "clear")
        self.task["review"]["artifact_sha256"] = sha(CLEAR)
        fresh_pin = self.write_plan()
        self.assert_invalid(self.invoke())  # Caller still trusts the previous snapshot.
        self.flags["--reviewed-plan-sha256"] = fresh_pin
        before = {p: p.read_bytes() for p in self.directory.iterdir()}
        report = self.invoke()
        self.assert_report(report, 0, "verified_for_scope", "accepted", "clear")
        self.assertEqual(self.invoke(), report)
        self.assertEqual({p: p.read_bytes() for p in self.directory.iterdir()}, before)

    def test_opt_in_repair_draft_preserves_gate_rejection_and_excludes_private_source(self):
        candidate = b"# PRIVATE do not copy\n" + FORBIDDEN + FORBIDDEN
        self.fixture(candidate)
        baseline = self.invoke()
        code, out, err = self.invoke(extra=("--draft-fix",))
        self.assertEqual((code, err), (3, ""))
        self.assertNotIn("PRIVATE", out)
        self.assertNotIn("from pkg.ui import render", out)
        report = json.loads(out)
        draft = report.pop("repair_draft")
        self.assertEqual(report, json.loads(baseline[1]))
        self.assertEqual((draft["status"], draft["authorization"]), ("prepared", "not_evaluated"))
        content = draft["draft"]
        self.assertEqual((content["file"], content["lines"], content["rule"]), (FILE, [2, 3], POLICY["rule"]["id"]))
        self.assertEqual((content["tree"], content["candidate_sha256"]), (TREE, sha(candidate)))
        self.assertEqual(content["input_revision"], self.flags["--input-revision"])
        self.assertEqual(content["reviewed_plan_sha256"], self.flags["--reviewed-plan-sha256"])
        self.assertIn("independent review", content["recheck"])
        self.assertEqual(self.invoke(extra=("--draft-fix",)), (code, out, err))

    def previous(self, payload, *, pin=None):
        path = self.directory / "previous-repair.json"
        data = payload if isinstance(payload, bytes) else raw(payload)
        path.write_bytes(data)
        return ("--previous-repair", path, "--previous-repair-sha256", pin or sha(data))

    def compare_repair(self, previous, baseline, *, expected, code=3):
        actual, out, err = self.invoke(extra=("--draft-fix", *previous))
        self.assertEqual((actual, err), (code, ""))
        report = json.loads(out)
        progress = report.pop("repair_progress")
        self.assertEqual(progress["status"], expected)
        self.assertEqual(report, baseline)
        self.assertNotIn("PRIVATE", out)
        return progress

    def test_same_observed_repair_is_only_an_informational_warning_on_fresh_gate(self):
        for candidate in (FORBIDDEN, FORBIDDEN * 3, FORBIDDEN * 64):
            with self.subTest(candidate=candidate):
                self.fixture(candidate)
                legacy = self.invoke(extra=("--draft-fix",))
                baseline = json.loads(legacy[1])
                flags = self.previous(baseline["repair_draft"])
                before = {path: path.read_bytes() for path in self.directory.iterdir()}
                with (patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
                      patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))):
                    progress = self.compare_repair(flags, baseline, expected="same_observed_violation")
                self.assertEqual(progress["advice"], "review_cause_before_repeating")
                self.assertEqual(self.invoke(extra=("--draft-fix",)), legacy)
                self.assertEqual({path: path.read_bytes() for path in self.directory.iterdir()}, before)

    def test_each_changed_binding_is_not_comparable_not_proof_of_progress(self):
        self.fixture(FORBIDDEN)
        baseline = json.loads(self.invoke(extra=("--draft-fix",))[1])
        for key, value in (("file", "pkg/other.py"), ("lines", [2]), ("rule", "other-rule"),
                           ("input_revision", "e" * 64), ("tree", "c" * 40),
                           ("candidate_sha256", "d" * 64), ("reviewed_plan_sha256", "e" * 64),
                           ("policy_sha256", "f" * 64)):
            with self.subTest(key=key):
                prior = copy.deepcopy(baseline["repair_draft"])
                prior["draft"][key] = value
                self.compare_repair(self.previous(prior), baseline, expected="not_comparable")

    def test_actual_different_task_and_project_revisions_are_not_comparable(self):
        from project_controller.task_plan import inspect_plan
        for key in ("project", "task"):
            with self.subTest(binding=key):
                self.fixture(FORBIDDEN)
                prior = json.loads(self.invoke(extra=("--draft-fix",))[1])["repair_draft"]
                if key == "project":
                    self.plan["project"] = "another-project"
                else:
                    self.task["id"] = "another-task"
                    self.flags["--task"] = self.task["id"]
                row, = inspect_plan(self.plan)["tasks"]
                self.task["result"].update(input_revision=row["input_revision"], definition_revision=row["definition_revision"])
                self.task["review"]["input_revision"] = row["input_revision"]
                self.flags["--input-revision"] = row["input_revision"]
                self.flags["--reviewed-plan-sha256"] = self.write_plan()
                baseline = json.loads(self.invoke(extra=("--draft-fix",))[1])
                self.assertNotEqual(baseline["repair_draft"]["draft"]["input_revision"], prior["draft"]["input_revision"])
                self.compare_repair(self.previous(prior), baseline, expected="not_comparable")

    def test_unknown_prior_record_is_never_used_as_gate_or_repair_evidence(self):
        self.fixture(FORBIDDEN)
        baseline = json.loads(self.invoke(extra=("--draft-fix",))[1])
        prior = baseline["repair_draft"]
        invalid = [None, [], {}, {**prior, "status": "not_prepared"}, {**prior, "draft": None},
                   {**prior, "authorization": "accepted"}, {**prior, "extra": True},
                   b'{"status":"prepared",' + raw(prior)[1:], b'{"value":NaN}', b" " * (16 * 1024 + 1),
                   b"[" * 8 + b"0" + b"]" * 8]
        for key, value in (("lines", [True]), ("lines", [0]), ("lines", [2, 1]), ("lines", [1, 1]),
                           ("lines", list(range(1, 66))), ("lines", []), ("lines", [1.0]),
                           ("rule", "invalid rule"), ("file", "notes.txt"), ("tree", "C" * 40),
                           ("candidate_sha256", "B" * 64), ("input_revision", None),
                           ("change", "Different correction text"), ("reason", "different")):
            invalid.append({**prior, "draft": {**prior["draft"], key: value}})
        incomplete = copy.deepcopy(prior)
        incomplete["draft"].pop("reviewed_plan_sha256")
        invalid.append(incomplete)
        for payload in invalid:
            with self.subTest(payload=str(payload)[:80]):
                self.compare_repair(self.previous(payload), baseline, expected="unknown")
        self.compare_repair(self.previous(prior, pin="0" * 64), baseline, expected="unknown")
        flags = self.previous(prior)
        (self.directory / "previous-repair.json").unlink()
        self.compare_repair(flags, baseline, expected="unknown")

    def test_current_without_prepared_repair_never_reads_previous_or_alters_verdict(self):
        self.fixture(FORBIDDEN)
        flags = self.previous(json.loads(self.invoke(extra=("--draft-fix",))[1])["repair_draft"])
        for candidate, code in ((CLEAR, 0), (b"from pkg import *\n", 4), (FORBIDDEN * 65, 3)):
            with self.subTest(candidate=candidate[:40]):
                self.fixture(candidate)
                baseline = json.loads(self.invoke(extra=("--draft-fix",))[1])
                self.assertIsNone(baseline["repair_draft"]["draft"])
                with patch("project_controller.repair_draft.read_local_bytes", side_effect=AssertionError("no current repair")):
                    self.compare_repair(flags, baseline, expected="not_evaluated", code=code)

    def test_previous_record_byte_limit_is_inclusive_and_checked_on_exact_bytes(self):
        self.fixture(FORBIDDEN)
        baseline = json.loads(self.invoke(extra=("--draft-fix",))[1])
        prior = raw(baseline["repair_draft"])
        bounded = prior + b" " * (16 * 1024 - len(prior))
        self.compare_repair(self.previous(bounded), baseline, expected="same_observed_violation")
        self.compare_repair(self.previous(bounded + b" "), baseline, expected="unknown")

    def test_incomplete_current_binding_cannot_be_compared(self):
        from project_controller.repair_draft import compare_manual_repair
        self.fixture(FORBIDDEN)
        prior = json.loads(self.invoke(extra=("--draft-fix",))[1])["repair_draft"]
        current = copy.deepcopy(prior)
        current["draft"].pop("input_revision")
        self.assertEqual(compare_manual_repair(current, prior)["status"], "not_comparable")
        self.assertEqual(compare_manual_repair(None, prior)["status"], "not_evaluated")

    def test_previous_repair_options_require_exact_pair_and_draft_mode(self):
        self.fixture(FORBIDDEN)
        flags = self.previous(json.loads(self.invoke(extra=("--draft-fix",))[1])["repair_draft"])
        with patch("project_controller.gate.read_snapshot", side_effect=AssertionError("invalid options must not read")):
            for extra in (flags, ("--draft-fix", *flags[:2]), ("--draft-fix", *flags[2:]),
                          ("--draft-fix", *flags, *flags[:2]), ("--draft-fix", *flags[:3], "short")):
                with self.subTest(extra=extra):
                    self.assert_invalid(self.invoke(extra=extra), code=2)

    def test_repair_draft_is_withheld_without_proven_current_file_violation(self):
        for candidate, decision, tree, code, reason in (
            (CLEAR, "accepted", TREE, 0, "no_proven_file_violation"),
            (CLEAR, "changes_requested", TREE, 3, "no_proven_file_violation"),
            (b"from pkg import *\n", "accepted", TREE, 4, "no_proven_file_violation"),
            (FORBIDDEN, "accepted", "a" * 40, 3, "result_not_current_for_file"),
        ):
            with self.subTest(candidate=candidate, decision=decision, tree=tree):
                self.fixture(candidate)
                self.task["review"]["decision"] = decision
                self.flags["--reviewed-plan-sha256"] = self.write_plan()
                actual, out, err = self.invoke(extra=("--draft-fix",), tree=tree)
                self.assertEqual((actual, err), (code, ""))
                self.assertEqual(json.loads(out)["repair_draft"], {
                    "status": "not_prepared", "reason": reason, "authorization": "not_evaluated", "draft": None,
                })

    def test_repair_draft_bounds_and_pins_do_not_hide_gate_findings(self):
        self.fixture(FORBIDDEN * 64)
        code, out, err = self.invoke(extra=("--draft-fix",))
        self.assertEqual((code, err), (3, ""))
        draft = json.loads(out)["repair_draft"]["draft"]
        self.assertEqual(draft["lines"], list(range(1, 65)))

        self.fixture(FORBIDDEN * 65)
        code, out, err = self.invoke(extra=("--draft-fix",))
        self.assertEqual((code, err), (3, ""))
        report = json.loads(out)
        self.assertEqual(len(report["quality"]["findings"]), 65)
        self.assertEqual((report["repair_draft"]["reason"], report["repair_draft"]["draft"]),
                         ("too_many_findings", None))
        self.assert_invalid(self.invoke(extra=("--draft-fix",), candidate_sha256="0" * 64))
        self.assert_invalid(self.invoke(extra=("--draft-fix", "--with-coordination")), code=2)
        self.assert_invalid(self.invoke(extra=("--draft-fix", "--draft-fix")), code=2)

    def test_quality_and_review_evidence_have_independent_precedence(self):
        for candidate, quality in ((CLEAR, "clear"), (FORBIDDEN, "rejected"),
                                   (b"from pkg import *\n", "unverified")):
            for decision, expected in {
                "accepted": {"clear": (0, "verified_for_scope"), "unverified": (4, "unverified")},
                "changes_requested": {"clear": (3, "blocked"), "unverified": (3, "blocked")},
                "reviewed": {"clear": (4, "unverified"), "unverified": (4, "unverified")},
                None: {"clear": (4, "unverified"), "unverified": (4, "unverified")},
            }.items():
                with self.subTest(quality=quality, decision=decision):
                    self.fixture(candidate)
                    if decision is None:
                        del self.task["review"]
                    else:
                        self.task["review"]["decision"] = decision
                    self.flags["--reviewed-plan-sha256"] = self.write_plan()
                    code, verdict = (3, "blocked") if quality == "rejected" else expected[quality]
                    self.assert_report(self.invoke(), code, verdict, decision or "unverified", quality)

    def test_dependency_impact_follows_only_the_evaluated_gate_on_a_diamond(self):
        branches = [
            task("unrelated-child", "unrelated-root"),
            task("m-grandchild", "a-join"),
            task("z-direct", TASK),
            task("a-join", "z-direct", "b-direct"),
            task("unrelated-root"),
            task("b-direct", TASK),
        ]
        descendants = ["a-join", "b-direct", "m-grandchild", "z-direct"]
        for candidate, decision, code, verdict, quality, status, affected in (
            (FORBIDDEN, "accepted", 3, "blocked", "rejected", "stop", descendants),
            (b"from pkg import *\n", "accepted", 4, "unverified", "unverified", "recheck", descendants),
            (CLEAR, "reviewed", 4, "unverified", "clear", "recheck", descendants),
            (CLEAR, "accepted", 0, "verified_for_scope", "clear", "no_local_veto", []),
        ):
            with self.subTest(quality=quality, decision=decision):
                self.fixture(candidate)
                self.plan["tasks"].extend(branches)
                self.task["review"]["decision"] = decision
                self.flags["--reviewed-plan-sha256"] = self.write_plan()

                legacy = self.invoke()
                self.assert_report(legacy, code, verdict, decision, quality)
                actual, out, err = self.invoke(extra=("--with-dependents",))
                self.assertEqual((actual, err), (code, ""))
                report = json.loads(out)
                self.assertEqual(report.pop("dependency_impact"), {
                    "scope": "evaluated_task_only", "status": status, "affected_task_ids": affected,
                })
                self.assertEqual(report, json.loads(legacy[1]))
                self.assertEqual(self.invoke(), legacy)

    def test_mismatched_review_does_not_authorize_or_block_clear_bytes(self):
        cases = (
            ("review", "reviewer", "PRIVATE-engineer"),
            ("review", "artifact_sha256", "d" * 64), ("review", "input_revision", "e" * 64),
            ("review", "tree", "f" * 40), ("review", "assignment_id", "other"),
            ("result", "definition_revision", "e" * 64), ("result", "input_revision", "e" * 64),
            ("result", "assignment_id", "other"),
        )
        for record, field, altered in cases:
            for decision in ("accepted", "changes_requested"):
                with self.subTest(record=record, field=field, decision=decision):
                    self.fixture()
                    self.task["review"]["decision"] = decision
                    self.task[record][field] = altered
                    self.flags["--reviewed-plan-sha256"] = self.write_plan()
                    self.assert_report(self.invoke(), 4, "unverified", "unverified", "clear")
        for field, altered in (("tree", "d" * 40), ("artifact_sha256", "e" * 64)):
            with self.subTest(both_records_agree_but_caller_differs=field):
                self.fixture()
                self.task["result"][field] = self.task["review"][field] = altered
                self.flags["--reviewed-plan-sha256"] = self.write_plan()
                self.assert_report(self.invoke(), 4, "unverified", "unverified", "clear")
        self.fixture()
        del self.task["result"], self.task["review"]
        self.flags["--reviewed-plan-sha256"] = self.write_plan()
        self.assert_report(self.invoke(), 4, "unverified", "unverified", "clear")

    def test_same_bytes_have_no_path_binding_in_a_multi_label_review(self):
        other = "other/logic.py"
        self.fixture(b"from . import ui\n", scope=[FILE, other])
        self.assert_report(self.invoke(), 3, "blocked", "unverified", "rejected")
        self.flags["--label"] = other
        self.assert_report(self.invoke(), 4, "unverified", "unverified", "clear")

    def guarded(self, expected, **override):
        # Observe both high- and low-level opens without replacing their reads.
        # A wrapper plus a descriptor opener can emit both for one logical read.
        permitted = [str(self.paths[key]) for key in expected]
        high, low = [], []

        def checked_reader(original):
            def read(path, mode="r", *args, **kwargs):
                self.assertIn(os.fsdecode(path), permitted)
                self.assertIn(mode, ("r", "rt", "rb"))
                high.append(os.fsdecode(path))
                return original(path, mode, *args, **kwargs)
            return read

        os_open = os.open

        def checked_open(path, flags, *args, **kwargs):
            self.assertIn(os.fsdecode(path), permitted)
            self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC))
            low.append(os.fsdecode(path))
            return os_open(path, flags, *args, **kwargs)

        with ExitStack() as stack:
            for name in ("socket.socket", "socket.getaddrinfo", "urllib.request.urlopen",
                         "project_controller.github.urlopen", "subprocess.Popen", "os.system",
                         "os.mkdir", "os.unlink", "os.rename", "os.replace"):
                stack.enter_context(patch(name, side_effect=AssertionError("unexpected side effect")))
            for name, reader in (("builtins.open", checked_reader(builtins.open)),
                                 ("io.open", checked_reader(io.open)), ("os.open", checked_open)):
                stack.enter_context(patch(name, reader))
            result = self.invoke(**override)
        self.assertIn(permitted, (high, low))
        for layer in (high, low):
            self.assertEqual(layer, [p for p in permitted if p in layer], "reopened or reordered input")
        return result

    def test_read_only_trust_chain_stops_at_first_failed_binding(self):
        paths = ["plan", "policy", "original", "candidate"]
        self.fixture(b"raise RuntimeError('PRIVATE unexecuted source')\n")
        self.assert_report(self.guarded(paths), 0, "verified_for_scope", "accepted", "clear")
        for override in ({"tree": "short"}, {"reviewed_plan_sha256": "A" * 64}):
            with self.subTest(override=list(override)):
                self.assert_invalid(self.guarded([], **override))
        for override in ({"task": "missing"}, {"input_revision": "a" * 64}, {"label": "elsewhere.py"}):
            with self.subTest(override=list(override)):
                self.assert_invalid(self.guarded(["plan"], **override))
        for i, key in enumerate(paths):
            with self.subTest(untrusted=key):
                data = self.paths[key].read_bytes()
                self.paths[key].write_bytes(data + b"\n")
                self.assert_invalid(self.guarded(paths[:i + 1]))
                self.paths[key].write_bytes(data)

    def test_even_an_independently_pinned_plan_must_be_valid_bounded_data(self):
        self.fixture()
        plan = self.paths["plan"].read_bytes()
        for value in (plan.replace(b'"schema_version": 1', b'"schema_version": 1,"schema_version": 1'),
                      b'{"PRIVATE":broken}', b"[" * 65 + b"0" + b"]" * 65,
                      plan.ljust(256 * 1024 + 1, b" ")):
            with self.subTest(size=len(value)):
                self.paths["plan"].write_bytes(value)
                self.assert_invalid(self.guarded(["plan"] if len(value) <= 256 * 1024 else [],
                                                 reviewed_plan_sha256=sha(value)))
        limit = plan.ljust(256 * 1024, b" ")
        self.paths["plan"].write_bytes(limit)
        self.flags["--reviewed-plan-sha256"] = sha(limit)
        self.assert_report(self.invoke(), 0, "verified_for_scope", "accepted", "clear")
        value = b"#" * (64 * 1024 + 1)
        self.fixture(value)
        self.assert_invalid(self.invoke())

    def test_pinned_policy_depth_boundary_keeps_each_commands_error(self):
        # A quoted bracket, escaped quote and backslash must not count as JSON structure.
        leaf = raw('quote" backslash\\ ' + "[{" * 70)
        for depth, quality, gate in (
            (64, "Invalid v1 quality policy.", "Invalid v1 quality policy."),
            (65, "Invalid or unreadable local quality input.", "Plan JSON nesting exceeds the limit."),
        ):
            with self.subTest(depth=depth):
                self.fixture(policy=b"[" * depth + leaf + b"]" * depth)
                self.assertEqual(self.invoke_quality(), (1, "", f"project-controller: {quality}\n"))
                self.assertEqual(self.guarded(["plan", "policy"]), (1, "", f"project-controller: {gate}\n"))

    def test_wrong_pins_are_reported_before_malformed_or_overdeep_json(self):
        for invalid in (b'{"unfinished":', b"[" * 65 + b"null" + b"]" * 65):
            with self.subTest(size=len(invalid)):
                self.fixture()
                self.paths["policy"].write_bytes(invalid)
                mismatch = (1, "", "project-controller: Evidence file does not match its SHA-256 pin.\n")
                self.assertEqual(self.invoke_quality(), mismatch)
                self.assertEqual(self.guarded(["plan", "policy"]), mismatch)
                self.paths["plan"].write_bytes(invalid)
                self.assertEqual(self.guarded(["plan"]),
                                 (1, "", "project-controller: Plan file does not match its SHA-256 pin.\n"))

    def test_missing_evidence_and_unavailable_current_input_are_not_scoped_reports(self):
        self.fixture()
        for key in self.paths:
            with self.subTest(missing=key):
                self.assert_invalid(self.invoke(**{key: self.directory / "PRIVATE-absent"}))
        self.task["inputs"]["unavailable"] = None
        self.flags["--reviewed-plan-sha256"] = self.write_plan()
        self.assert_invalid(self.guarded(["plan"]))

    def test_duplicate_missing_or_unknown_arguments_never_supply_authority(self):
        self.fixture()
        for key, value in tuple(self.flags.items()):
            with self.subTest(duplicate=key):
                self.assert_invalid(self.invoke(extra=(key, value)), code=2)
            with self.subTest(missing=key):
                self.flags.pop(key)
                self.assert_invalid(self.invoke(), code=2)
                self.flags[key] = value
        for spelling in ("--reviewed-plan", "--quality-report", "--execute"):
            with self.subTest(unknown=spelling):
                self.assert_invalid(self.invoke(extra=(spelling, "PRIVATE")), code=2)

    def test_untrusted_raw_plan_is_not_decoded_and_remote_names_never_reach_disk(self):
        self.fixture()
        self.paths["plan"].write_bytes(b'{"PRIVATE":broken}')
        with patch("json.loads", side_effect=AssertionError("decoded before authenticating the bytes")):
            self.assert_invalid(self.guarded(["plan"]))
        for remote in ("https://example.invalid/PRIVATE", "//server/PRIVATE"):
            with self.subTest(remote=remote), patch("os.lstat", side_effect=AssertionError("non-local path")):
                self.assert_invalid(self.guarded([], plan=remote))

    def test_interrupt_returns_130_with_no_partial_report(self):
        self.fixture()
        with patch("os.lstat", side_effect=KeyboardInterrupt):
            self.assert_invalid(self.invoke(), code=130)
