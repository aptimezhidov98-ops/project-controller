"""A copied independent review card exposes known observations and unverified contract checks."""

import ast
import json
import sys
import unittest
from copy import deepcopy
from unittest.mock import patch

import test_change_set_result as changes
import test_gate_local as gate
import test_project_workspace as workspace
from test_manual_review import received_response
from test_plan_local import run_cli

from project_controller import manual_review
from project_controller.git_change_inventory import LocalChangeSet, LocalGit
from project_controller.manual_draft import compact_json
from project_controller.manual_review import render_review_card
from project_controller.quality_manifest import COMPILED_CHANGE_SET_MODE

CHECKS = {"imports_consumers_compatibility", "structure_documentation", "error_paths", "test_behavior"}


@unittest.skipUnless(changes.git_fixture.GIT, "Git is required for exact local contract review")
class ContractReviewCardTests(unittest.TestCase):
    def fixture(self, *, files=None, clear=False, selected=None, ci="failure", compiled=False):
        paths = sorted(files or changes.FILES)
        f = changes.ChangeSetResultTests()
        with patch.object(changes, "FILES", paths):
            f.setUp()
            self.addCleanup(f.doCleanups)
            if compiled:
                f.a["inputs"].update(quality_mode=COMPILED_CHANGE_SET_MODE,
                                     quality_python=f"cpython-{sys.version_info.major}.{sys.version_info.minor}")
            contents = [gate.CLEAR] * len(paths)
            if not clear:
                contents[1] = b"return 1\n" if compiled else gate.FORBIDDEN
            f.change(contents)
            f.bind(verdict=ci)
        f.a.pop("review")
        f.entry["selected_files"] = paths if selected is None else selected
        return f

    def card_flags(self, fixture):
        flags = list(fixture.args())
        flags[flags.index("--assess-result")] = "--review-card"
        return flags

    def call(self, flags, *, code=0):
        rc, output, error = run_cli(*flags)
        self.assertEqual((rc, error), (code, ""), output)
        return json.loads(output)

    def card(self, fixture, *, code=0):
        report = self.call(self.card_flags(fixture), code=code)
        self.assertNotIn(str(fixture.repo.root), json.dumps(report))
        self.assertNotIn(str(fixture.evidence_dir), json.dumps(report))
        self.assertEqual((report["acceptance"], report["authorization"]), ("not_evaluated", "not_evaluated"))
        return report

    def assert_full_contract(self, report, fixture):
        card = report["review_card"]
        self.assertIn("contract_review", card, "The copied review card lacks the scoped advisory observations")
        contract = card["contract_review"]
        self.assertEqual(card["response_template"], {**received_response(fixture, fixture.evidence_dir / "plan.json"),
                                                     "reviewer": None, "decision": None})
        self.assertEqual(card["review"], "not_received")
        self.assertEqual(card["authority"], "not_evaluated")
        self.assertEqual(report["contract_review_status"], "included")
        self.assertEqual((contract["kind"], contract["status"], contract["snapshot"], contract["authority"]),
                         ("manual_contract_review_v1", "advisory_only", "response_template", "not_evaluated"))
        mandatory = contract["mandatory"]
        for field in ("verdict", "reason", "rule", "findings", "ci", "review_status"):
            self.assertEqual(mandatory[field], report[field])
        self.assertEqual(mandatory["repair_draft_available"], report["repair_draft"] is not None)
        self.assertEqual([row["file"] for row in contract["files"]], sorted(fixture.a["scope"]))
        for row, original in zip(contract["files"], report["files"]):
            expected = {key: value for key, value in original.items() if key not in ("original_sha256", "candidate_sha256")}
            self.assertEqual(row, expected)
        self.assertEqual(set(contract["checks"]), CHECKS)
        self.assertTrue(all(item["status"] == "unverified" and item["scope"] == "requirements.scope"
                            for item in contract["checks"].values()))
        self.assertIn("lexical", contract["checks"]["test_behavior"]["instruction"].lower())
        self.assertIn("coverage", contract["checks"]["test_behavior"]["instruction"].lower())
        self.assertNotIn("artifact_sha256", contract)
        self.assertNotIn("base_commit", contract)
        self.assertNotIn("tree", contract)
        self.assertLessEqual(len((render_review_card(card, cli=True) + "\r\n").encode("utf-8")), 16*1024)
        self.assertLessEqual(len(render_review_card(card).encode("utf-8")), 16*1024)
        return contract

    def test_blocked_partial_card_reuses_mandatory_observations_without_additional_git_or_ast(self):
        f = self.fixture(selected=changes.FILES[:2])
        flags = f.args()
        card_flags = self.card_flags(f)
        before = {p.name: p.read_bytes() for p in f.evidence_dir.iterdir()}
        repo_status = f.repo.git("status", "--porcelain")
        queries = [f"{rev}:{label}" for label in changes.FILES[:2] for rev in (f.base, f.result)]
        expected_ids = set(f.repo.git("rev-parse", *queries).splitlines())
        observations = []
        for args, code in ((flags, 3), (card_flags, 0)):
            with (patch.object(LocalChangeSet, "read", wraps=LocalChangeSet.read) as inventory,
                  patch.object(LocalGit, "blob", side_effect=AssertionError("extra single read")),
                  patch.object(LocalGit, "blobs", autospec=True, side_effect=LocalGit.blobs) as batch,
                  patch.object(ast, "parse", wraps=ast.parse) as parse,
                  patch("project_controller.diff_advisories.advisory_blocks", side_effect=AssertionError("new advisory scan"))):
                observed = self.call(args, code=code)
                batch.assert_called_once()
                self.assertCountEqual(batch.call_args.args[1], expected_ids)
                observations.append((observed, inventory.call_count, batch.call_count, parse.call_count))
        plain, *counts = observations[0]
        card_report, *card_counts = observations[1]
        self.assertEqual(counts, card_counts)
        self.assertEqual(counts[:2], [1, 1])
        self.assertGreater(counts[2], 0)
        self.assertEqual({k: v for k, v in card_report.items() if k not in
                          ("review_card", "review_card_reason", "contract_review_status")}, plain)
        contract = self.assert_full_contract(card_report, f)
        self.assertEqual(contract["mandatory"]["verdict"], "blocked")
        self.assertEqual([row["verdict"] for row in contract["files"]], ["clear", "rejected", "unverified"])
        self.assertEqual(contract["files"][1]["lines"], [1])
        self.assertEqual(contract["files"][2]["reason"], "not_selected")
        self.assertEqual(contract["mandatory"]["ci"]["status"], "stop")
        self.assertEqual(before, {p.name: p.read_bytes() for p in f.evidence_dir.iterdir()})
        self.assertEqual(repo_status, f.repo.git("status", "--porcelain"))

    def test_clear_files_do_not_change_unreviewed_aggregate_and_every_helper_remains_in_scope(self):
        for paths in (["pkg/test_api.py", "tests/conftest.py"],
                      ["pkg/test_api.py", "tests/conftest.py", *[f"pkg/part{i}.py" for i in range(6)]]):
            with self.subTest(paths=paths):
                f = self.fixture(files=paths, clear=True, ci="success")
                report = self.card(f)
                contract = self.assert_full_contract(report, f)
                self.assertEqual(contract["mandatory"]["verdict"], "recheck")
                self.assertEqual({row["verdict"] for row in contract["files"]}, {"clear"})
                self.assertIn("mandatory_check_unconfirmed", {row["reason"] for row in contract["mandatory"]["findings"]})
                self.assertEqual(contract["checks"]["imports_consumers_compatibility"]["scope"], "requirements.scope")

    def test_known_location_limit_and_unverified_parser_reason_are_preserved(self):
        f = self.fixture(clear=True, ci="success")
        f.change((gate.FORBIDDEN * 35, b"x=1\n" * 341 + b"pass\npass\n", gate.CLEAR))
        f.bind()
        f.a.pop("review")
        report = self.card(f)
        contract = self.assert_full_contract(report, f)
        self.assertEqual(contract["files"][0]["lines"], list(range(1, 33)))
        self.assertEqual(contract["files"][0]["omitted"], 3)
        self.assertEqual(contract["files"][1]["verdict"], "unverified")
        self.assertEqual(contract["files"][1]["issues"], ["candidate:source_too_complex"])

    def test_strict_compilation_observation_is_separate_from_imports_and_not_execution(self):
        f = self.fixture(compiled=True, ci="success")
        report = self.card(f)
        contract = self.assert_full_contract(report, f)
        row = contract["files"][1]
        self.assertEqual((row["verdict"], row["import_verdict"], row["lines"]), ("rejected", "clear", []))
        self.assertEqual(row["compilation"], {"status": "failed", "reason": "compile_syntax_error"})
        self.assertEqual(contract["checks"]["test_behavior"]["status"], "unverified")

    def test_unconfirmed_pins_scope_or_substituted_result_never_produce_a_contract_card(self):
        f = self.fixture()
        flags = self.card_flags(f)
        wrong_flags = list(flags)
        wrong_flags[wrong_flags.index("--reviewed-plan-sha256") + 1] = "a" * 64
        self.assertIsNone(self.call(wrong_flags, code=4)["review_card"])
        other = changes.git_fixture.new_diff_repository(self)
        other.put(changes.FILES[0], b"# another project\n")
        other.commit()
        substituted = list(flags)
        substituted[substituted.index("--change-repository") + 1] = other.root
        self.assertIsNone(self.call(substituted, code=4)["review_card"])
        original = f.result
        alternate = f.repo.git("commit-tree", f.a["result"]["tree"], "-p", f.result, "-m", "different")
        f.entry["result_commit"] = alternate
        self.assertIsNone(self.card(f, code=4)["review_card"])
        f.entry["result_commit"] = original
        f.repo.put("config.json", b"{}")
        f.result = f.repo.commit()
        f.entry["result_commit"] = f.result
        f.bind()
        f.a.pop("review")
        report = self.card(f, code=4)
        self.assertIsNone(report["review_card"])
        self.assertNotIn("contract_review", report)

    def constrain_base_card(self, fixture, target_bytes):
        baseline = deepcopy(self.card(fixture)["review_card"])
        baseline.pop("contract_review", None)
        baseline["requirements"]["constraints"] = ["x"] * 32
        remaining = target_bytes - len(compact_json(baseline))
        self.assertGreater(remaining, 0)
        for index in range(32):
            added = min(511, remaining)
            baseline["requirements"]["constraints"][index] += "x" * added
            remaining -= added
        self.assertEqual(remaining, 0)
        fixture.a["constraints"] = baseline["requirements"]["constraints"]
        fixture.bind(verdict="failure")
        fixture.a.pop("review")

    def test_real_card_size_limit_preserves_legacy_card_and_mandatory_report(self):
        for slack in (600, 4):
            with self.subTest(slack=slack):
                f = self.fixture()
                self.constrain_base_card(f, manual_review.MAX_CARD_BYTES - slack)
                report = self.card(f)
                self.assertIn("contract_review_status", report)
                self.assertEqual(report["contract_review_status"], "omitted_output_limit")
                card = report["review_card"]
                self.assertEqual(card["requirements"]["constraints"], f.a["constraints"])
                self.assertEqual(card["response_template"], {**received_response(f, f.evidence_dir / "plan.json"),
                                                             "reviewer": None, "decision": None})
                self.assertLessEqual(len((render_review_card(card, cli=True) + "\r\n").encode("utf-8")), 16*1024)
                self.assertEqual(report["verdict"], "blocked")
                self.assertIsNotNone(report["repair_draft"])
                if slack == 600:
                    self.assertEqual(card["contract_review"]["status"], "omitted")
                    self.assertEqual(card["contract_review"]["mandatory_verdict"], "blocked")
                else:
                    self.assertNotIn("contract_review", card)

    def test_workspace_clipboard_and_cli_card_match_and_limited_brief_warning_survives(self):
        case = workspace.WorkspaceViewTests()
        case.setUp()
        self.addCleanup(case.doCleanups)

        def configure(fixture):
            fixture.a.pop("review")

        fixture, panel = case.select_review_fixture(verdict="failure", selected=changes.FILES[:2], configure=configure)
        case.review_action("Комплект подтверждений…")
        case.review_action("Проверить план и результат")
        case.review_action("Копировать карточку проверки")
        copied = json.loads(case.window.clipboard_append.call_args.args[0])
        args = (*case.review_arguments[:-1], "--review-card", "A", "--input-revision", panel._selected().input_revision)
        report = self.call(args)
        self.assertEqual(copied, report["review_card"])
        contract = self.assert_full_contract(report, fixture)
        self.assertEqual(contract["mandatory"]["verdict"], "blocked")
        base = deepcopy(copied)
        base.pop("contract_review")
        with patch.object(manual_review, "MAX_CARD_BYTES", len(compact_json(base)) + 4):
            case.review_action("Копировать карточку проверки")
        self.assertEqual(json.loads(case.window.clipboard_append.call_args.args[0]), base)
        self.assertIn("Дополнительная подсказка не поместилась", panel.status.get())
