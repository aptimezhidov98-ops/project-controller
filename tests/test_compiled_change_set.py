"""Opt-in bounded compilation of already pinned regular candidate Python, never execution."""

import ast
import json
import sys
import unittest
from copy import deepcopy
from unittest.mock import patch

import test_change_set_result as changes
import test_gate_local as gate
from test_quality_python import raw, run_cli, sha

COMPILED_MODE = "python_regular_compiled_change_set_v1"
TARGET = f"cpython-{sys.version_info.major}.{sys.version_info.minor}"
OTHER_TARGET = "cpython-3.10" if TARGET != "cpython-3.10" else "cpython-3.12"


@unittest.skipUnless(changes.git_fixture.GIT and sys.implementation.name == "cpython",
                     "Exact local Git and CPython are required")
class CompiledChangeSetTests(unittest.TestCase):
    def setUp(self):
        fixture = changes.ChangeSetResultTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        fixture.a["inputs"].update(quality_mode=COMPILED_MODE, quality_python=TARGET)
        # Reuse the existing regular v2 manifest transport, not a second file format.
        self.assertEqual(fixture.entry["kind"], changes.MODE)

    def bind(self, source):
        f = self.fixture
        f.change((gate.CLEAR, source, gate.CLEAR))
        return f.bind()

    def assess(self, *, code):
        f = self.fixture
        report = f.report(code=code)
        self.assertIn("quality_mode", report)
        self.assertEqual(report["quality_mode"], COMPILED_MODE)
        self.assertEqual(report["quality_python"], f.a["inputs"]["quality_python"])
        return report

    def acceptance(self, *, code):
        f = self.fixture
        output = f.evidence_dir / "accepted.json"
        rc, out, err = run_cli(*f.args(), "--acceptance-preview", "--output-plan", output)
        self.assertEqual((rc, err), (code, ""))
        self.assertFalse(output.exists())
        report = json.loads(out)
        self.assertEqual(report["authorization"], "not_evaluated")
        self.assertEqual(report["acceptance"], "not_evaluated")
        return report["manual_acceptance"]

    def test_strict_compiler_blocks_ast_valid_but_uncompilable_candidate_and_acceptance(self):
        f = self.fixture
        source = b"return 1\n"  # ast.parse accepts it, CPython compile(Module, ...) rejects it.
        digest = self.bind(source)
        report = self.assess(code=3)
        self.assertEqual(report["artifact_sha256"], digest)
        self.assertEqual(report["verdict"], "blocked")
        self.assertEqual(report["review_status"], "accepted")
        self.assertEqual(report["ci"]["status"], "no_local_veto")
        row = report["files"][1]
        self.assertEqual(row["file"], changes.FILES[1])
        self.assertEqual((row["verdict"], row["import_verdict"], row["lines"]),
                         ("rejected", "clear", []))
        self.assertEqual(row["compilation"], {"status": "failed", "reason": "compile_syntax_error"})
        self.assertNotIn("outside function", json.dumps(report))
        self.assertNotIn("return 1", json.dumps(report))
        self.assertEqual([r["compilation"]["status"] for r in report["files"]], ["compiled", "failed", "compiled"])
        f.a["review"]["decision"] = "reviewed"
        accepted = self.acceptance(code=3)
        self.assertEqual(accepted["status"], "blocked")
        self.assertIsNone(accepted["confirmation_sha256"])

    def test_valid_compilation_never_executes_candidate_or_replaces_import_review_ci(self):
        f = self.fixture
        # A legal module whose execution would throw; compilation alone succeeds.
        self.bind(b'raise RuntimeError("fixture not executed")\n')
        report = self.assess(code=0)
        self.assertEqual(report["verdict"], "verified_for_scope")
        self.assertEqual([r["import_verdict"] for r in report["files"]], ["clear"]*3)
        self.assertEqual([r["compilation"]["status"] for r in report["files"]], ["compiled"]*3)
        self.assertNotIn("fixture not executed", json.dumps(report))
        f.a["review"]["decision"] = "reviewed"
        self.assertEqual(self.acceptance(code=0)["status"], "eligible")
        review = f.a.pop("review")
        self.assertIsNone(self.acceptance(code=4)["confirmation_sha256"])
        f.a["review"] = review
        f.ci = None
        self.assertIsNone(self.acceptance(code=4)["confirmation_sha256"])

    def test_valid_compilation_does_not_clear_forbidden_import(self):
        self.bind(gate.FORBIDDEN)
        report = self.assess(code=3)
        row = report["files"][1]
        self.assertEqual((row["verdict"], row["import_verdict"], row["lines"]),
                         ("rejected", "rejected", [1]))
        self.assertEqual(row["compilation"]["status"], "compiled")
        self.fixture.a["review"]["decision"] = "reviewed"
        self.assertEqual(self.acceptance(code=3)["status"], "blocked")

    def test_wrong_compiler_target_is_unconfirmed_no_handoff_and_keeps_known_negative(self):
        f = self.fixture
        f.a["inputs"]["quality_python"] = OTHER_TARGET
        f.a.pop("assignment_id")
        before = f.report("draft", code=4)
        self.assertIsNone(before["draft"])
        self.assertEqual(before["admission"]["status"], "recheck")
        self.assertNotIn("original_issues", before["admission"])
        f.a["assignment_id"] = "job-A"
        self.bind(gate.CLEAR)
        result = self.assess(code=4)
        self.assertEqual(result["verdict"], "recheck")
        self.assertTrue(all(row["import_verdict"] == "clear" for row in result["files"]))
        self.assertTrue(all(row["compilation"] == {"status": "unverified", "reason": "python_version_mismatch"}
                            for row in result["files"]))
        f.a["review"]["decision"] = "reviewed"
        self.assertIsNone(self.acceptance(code=4)["confirmation_sha256"])
        # A known import violation is still negative even without compiler assurance.
        self.bind(gate.FORBIDDEN)
        result = self.assess(code=3)
        self.assertEqual(result["files"][1]["import_verdict"], "rejected")
        self.assertEqual(result["files"][1]["compilation"]["status"], "unverified")

    def test_wrong_runtime_not_a_manual_original_applicability_exception(self):
        f = self.fixture
        f.a["inputs"]["quality_python"] = OTHER_TARGET
        f.pin_originals({changes.FILES[1]: b"x=1\n" * 341 + b"pass\npass\n"})
        f.a.pop("assignment_id")
        flags = list(f.args())
        flags[flags.index("--assess-result")] = "--declare-assignment"
        output = f.evidence_dir / "assigned.json"
        flags += ["--assignment-id", "declared-A", "--output-plan", output, "--assignment-preview"]
        rc, out, err = run_cli(*flags)
        self.assertEqual((rc, err), (4, ""))
        report = json.loads(out)
        self.assertEqual(report["preparation"]["admission"]["status"], "recheck")
        self.assertEqual(report["preparation"]["admission"]["findings"][0]["reason"], "compiler_runtime_unconfirmed")
        self.assertIn("original_issues", report["preparation"]["admission"])
        self.assertNotIn("original_exception_offer", report)
        self.assertIsNone(report["handoff"])
        self.assertFalse(output.exists())

    def test_prework_does_not_compile_original_and_assignment_pins_new_exact_target(self):
        f = self.fixture
        # An original compiler failure is fixable by the candidate, not an original AST issue.
        f.pin_originals({changes.FILES[1]: b"return 1\n"})
        f.a.pop("assignment_id")
        before = f.report("draft", code=0)
        deferred = before["draft"]["quality_after_result"]
        self.assertEqual((deferred["kind"], deferred["quality_python"]), (COMPILED_MODE, TARGET))
        self.assertEqual(deferred["base_commit"], f.base)
        self.assertNotIn("original_issues", before["admission"])
        old_revision = before["draft"]["input_revision"]
        source = f.evidence_dir / "plan.json"
        output = f.evidence_dir / "assigned.json"
        flags = list(f.args())
        flags[flags.index("--assess-result")] = "--declare-assignment"
        flags += ["--assignment-id", "declared-A", "--output-plan", output]
        rc, out, err = run_cli(*flags, "--assignment-preview")
        self.assertEqual((rc, err), (0, ""))
        proposal = json.loads(out)
        self.assertIsNone(proposal["handoff"])
        self.assertFalse(output.exists())
        token = proposal["manual_assignment"]["confirmation_sha256"]
        self.assertIsNotNone(token)
        original = source.read_bytes()
        rc, out, err = run_cli(*flags, "--confirm-assignment", token)
        self.assertEqual((rc, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(source.read_bytes(), original)
        assigned = deepcopy(f.plan)
        assigned["tasks"][0]["assignment_id"] = "declared-A"
        self.assertEqual(json.loads(output.read_bytes()), assigned)
        packet = report["handoff"]["draft"]
        self.assertEqual(packet["quality_after_result"], deferred)
        self.assertNotEqual(packet["input_revision"], old_revision)
        f.plan, f.a = assigned, assigned["tasks"][0]
        self.bind(gate.CLEAR)
        self.assertEqual(self.assess(code=0)["files"][1]["compilation"]["status"], "compiled")

    def test_unavailable_candidate_ast_and_unselected_file_are_not_compiled(self):
        f = self.fixture
        self.bind(b"x =\n")
        report = self.assess(code=4)
        row = report["files"][1]
        self.assertEqual(row["import_verdict"], "unverified")
        self.assertIn("candidate:unparseable_source", row["issues"])
        self.assertEqual(row["compilation"]["status"], "unverified")
        f.entry["selected_files"] = [changes.FILES[0], changes.FILES[2]]
        report = self.assess(code=4)
        row = report["files"][1]
        self.assertEqual(row["reason"], "not_selected")
        self.assertEqual(row["compilation"]["status"], "unverified")

    def test_compiler_only_receives_bounded_candidate_asts_and_discards_code_objects(self):
        from project_controller import python_compilation

        f = self.fixture
        self.bind(gate.CLEAR)
        with patch.object(python_compilation, "compile", wraps=compile, create=True) as compiler:
            self.assess(code=0)
        self.assertEqual(compiler.call_count, 3)
        for call in compiler.call_args_list:
            tree, filename, mode = call.args
            self.assertIsInstance(tree, ast.Module)
            self.assertEqual((filename, mode), ("<candidate>", "exec"))
            self.assertEqual(call.kwargs, {"dont_inherit": True, "optimize": 0})
        f.a["inputs"]["quality_python"] = OTHER_TARGET
        f.bind()
        with patch.object(python_compilation, "compile", side_effect=AssertionError("wrong runtime"), create=True):
            self.assess(code=4)
        f.a["inputs"]["quality_python"] = TARGET
        f.bind()
        with patch.object(python_compilation, "compile", side_effect=MemoryError, create=True):
            report = self.assess(code=4)
        self.assertTrue(all(row["compilation"] == {"status": "unverified", "reason": "compiler_unconfirmed"}
                            for row in report["files"]))

    def test_strict_receipt_review_criteria_repair_and_reopened_packet(self):
        f = self.fixture
        f.a["inputs"].update(manual_criteria_review_v1="all", manual_repair_limit_v1="1")
        self.bind(b"return 1\n")
        expected = f.a.pop("result")
        f.a.pop("review")
        f.ci = None
        received = f.evidence_dir / "received.json"
        flags = list(f.args())
        flags[flags.index("--assess-result")] = "--record-result"
        flags += ["--result-author", "builder", "--output-plan", received]
        rc, out, err = run_cli(*flags, "--result-preview")
        self.assertEqual((rc, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(report["verdict"], "blocked")
        self.assertEqual(report["files"][1]["compilation"]["status"], "failed")
        rc, out, err = run_cli(*flags, "--confirm-result", report["manual_result"]["confirmation_sha256"])
        self.assertEqual((rc, err), (0, ""))
        f.plan = json.loads(received.read_bytes())
        f.a = f.plan["tasks"][0]
        self.assertEqual(f.a["result"], expected)

        flags = list(f.args())
        flags[flags.index("--assess-result")] = "--review-card"
        rc, out, err = run_cli(*flags)
        self.assertEqual((rc, err), (0, ""))
        card = json.loads(out)["review_card"]
        self.assertEqual((card["requirements"]["quality_mode"], card["requirements"]["quality_python"]),
                         (COMPILED_MODE, TARGET))
        response = card["response_template"]
        response.update(reviewer="independent", decision="changes_requested")
        for mark in response["criteria_checks"]:
            mark.update(status="not_met", evidence_note="Compilation failed in selected result.")
        path = f.evidence_dir / "review-response.json"
        path.write_bytes(raw(response))
        reviewed = f.evidence_dir / "reviewed.json"
        flags[flags.index("--review-card")] = "--record-review"
        flags += ["--review-response", path, "--output-plan", reviewed]
        rc, out, err = run_cli(*flags, "--review-preview")
        self.assertEqual((rc, err), (0, ""))
        token = json.loads(out)["manual_review"]["confirmation_sha256"]
        rc, out, err = run_cli(*flags, "--confirm-review", token, "--attest-review-source")
        self.assertEqual((rc, err), (0, ""))
        f.plan = json.loads(reviewed.read_bytes())
        f.a = f.plan["tasks"][0]
        assessed = self.assess(code=3)
        self.assertEqual(assessed["review_status"], "changes_requested")
        self.assertEqual(assessed["criteria_review"]["status"], "declared")
        self.assertEqual(assessed["repair_budget"]["remaining"], 1)

        repair = f.evidence_dir / "repair.json"
        flags = list(f.args())
        flags[flags.index("--assess-result")] = "--declare-repair"
        rc, out, err = run_cli(*flags, "--repair-preview", "--output-plan", repair)
        self.assertEqual((rc, err), (0, ""))
        preview = json.loads(out)
        self.assertIsNone(preview["handoff"])
        rc, out, err = run_cli(*flags, "--confirm-repair", preview["manual_repair"]["confirmation_sha256"],
                               "--output-plan", repair)
        self.assertEqual((rc, err), (0, ""))
        packet = json.loads(out)["handoff"]
        draft = packet["draft"]
        self.assertEqual(draft["quality_after_result"]["quality_python"], TARGET)
        file = draft["repair_context"]["files"][0]
        self.assertEqual(file["compilation"], {"status": "failed", "reason": "compile_syntax_error"})
        self.assertEqual(file["import_verdict"], "clear")
        self.assertEqual(draft["repair_context"]["criteria_remaining"]["not_met"], [1])
        new = json.loads(repair.read_bytes())
        self.assertEqual(new["tasks"][0]["inputs"], f.a["inputs"])
        flags[flags.index("--declare-repair")] = "--repair-handoff"
        flags[flags.index("--file") + 1] = repair
        flags[flags.index("--reviewed-plan-sha256") + 1] = sha(repair.read_bytes())
        flags[flags.index("--input-revision") + 1] = draft["input_revision"]
        rc, out, err = run_cli(*flags)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(json.loads(out)["handoff"], packet)

    def test_compiler_pin_is_mandatory_canonical_and_legacy_extra_input_stays_import_only(self):
        f = self.fixture
        f.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        for target in (None, "3.12", "cpython-03.12", "not-a-target"):
            with self.subTest(target=target):
                if target is None:
                    f.a["inputs"].pop("quality_python", None)
                else:
                    f.a["inputs"]["quality_python"] = target
                f.bind()
                f.report(code=4)
        # Generic legacy input names are intentionally unchanged: the new mode,
        # not a formerly permitted extra input, selects the compiler.
        f.a["inputs"].update(quality_mode=changes.MODE, quality_python=TARGET)
        for extra in (True, False):
            with self.subTest(legacy_extra_input=extra):
                if not extra:
                    f.a["inputs"].pop("quality_python")
                f.bind()
                report = f.report(code=0)
                self.assertNotIn("quality_mode", report)
                self.assertNotIn("quality_python", report)
                self.assertTrue(all("compilation" not in row and "import_verdict" not in row for row in report["files"]))
