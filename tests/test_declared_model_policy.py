"""Opt-in v2 policy advice uses declared capabilities, never provider authority."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_quality_python import run_cli

from project_controller import __main__ as cli


def declared_pair(model, effort, cost, **changes):
    return {"model": model, "effort": effort, "cost": cost, "available": True,
            "declared_level": "medium", "capabilities": ["routine", "development"],
            "roles": ["worker"], "location": "local", "data_classes": ["public", "private", "unknown"],
            **changes}


def declared_document():
    return {"model_policy_version": 2, "budget": 70,
            "project_budget": {"budget": 70, "spent": 0}, "period_budget": {"budget": 70, "spent": 0},
            "pairs": [
                declared_pair("Worker", "Max", 5),
                declared_pair("Auditor", "Ultra", 7, declared_level="high", roles=["reviewer"],
                              capabilities=["routine", "development", "high-risk"]),
                declared_pair("CheapWrongRole", "Ultra", 0, roles=["reviewer"], declared_level="low"),
                declared_pair("CheapWrongTask", "Ultra", 0, capabilities=["routine"], declared_level="high"),
                declared_pair("CheapWrongLevel", "Ultra", 0, declared_level="low"),
                declared_pair("Cloud", "Ultra", 1, location="cloud", declared_level="high", roles=["worker", "reviewer"]),
                declared_pair("UnknownLocation", "Ultra", 0, location="unknown", declared_level="high"),
                declared_pair("UnknownPrice", "Max", None, declared_level="high"),
                declared_pair("UnknownAvailability", "Max", 0, available=None),
            ]}


class DeclaredModelPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.policy = self.root / "models.json"
        self.document = declared_document()

    def invoke(self, *flags, task="development", spent="0", document=None, declared=True):
        self.policy.write_text(json.dumps(self.document if document is None else document), encoding="utf-8")
        before = self.policy.read_bytes()
        mode = ("--declared-policy",) if declared else ()
        result = run_cli("recommend", task, "--policy", self.policy, "--all-budgets", "--spent", spent, *mode, *flags)
        self.assertEqual(self.policy.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.policy])
        return result

    def report(self, *flags, **kwargs):
        with (patch("socket.socket", side_effect=AssertionError("no network")),
              patch("subprocess.Popen", side_effect=AssertionError("no provider process"))):
            code, out, err = self.invoke(*flags, **kwargs)
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(report["model_policy_version"], 2)
        for name in ("execution_authorization", "provider_availability", "independent_review", "actual_cost"):
            self.assertEqual(report[name], "not_evaluated")
        return report

    def manual(self, model, effort, *flags, **kwargs):
        report = self.report("--check-pair", model, effort, *flags, **kwargs)
        self.assertEqual((report["model"], report["effort"]), (model, effort))
        return report

    def test_exact_capability_level_and_role_not_model_name_choose_pairs(self):
        report = self.report("--review-minimum-effort", "high")
        self.assertEqual((report["status"], report["worker"]["model"], report["reviewer"]["model"],
                          report["minimum_combined_estimated_cost"]), ("suggested", "Worker", "Auditor", 12))
        self.assertEqual((report["worker"]["effort"], report["reviewer"]["effort"]), ("Max", "Ultra"))
        self.assertEqual(report["data_class"], "unknown")
        self.assertEqual(report["allowed_locations"], ["local"])
        for model, effort, reason in (("CheapWrongRole", "Ultra", "role_not_declared"),
                                      ("CheapWrongTask", "Ultra", "capability_not_declared"),
                                      ("CheapWrongLevel", "Ultra", "below_declared_level"),
                                      ("Worker", "max", "not_listed")):
            with self.subTest(model=model):
                refusal = self.manual(model, effort)
                self.assertEqual((refusal["status"], refusal["reason_code"]), ("outside_policy", reason))
        single = self.report()
        self.assertEqual((single["status"], single["model"], single["effort"], single["cost"]),
                         ("suggested", "Worker", "Max", 5))
        # A low override does not reduce the fixed risk floor.
        self.assertEqual(self.manual("Worker", "Max", "--minimum-effort", "low", task="high-risk")["status"],
                         "outside_policy")

    def test_public_cloud_requires_explicit_opt_in_private_unknown_are_local_only(self):
        for data, allow, allowed, model in (("public", False, ["local"], "Worker"),
                                            ("public", True, ["local", "cloud"], "Cloud"),
                                            ("private", True, ["local"], "Worker"),
                                            ("unknown", True, ["local"], "Worker")):
            with self.subTest(data=data, allow=allow):
                flags = ("--data-class", data, *(("--allow-cloud",) if allow else ()))
                advice = self.report(*flags)
                self.assertEqual((advice["allowed_locations"], advice["model"]), (allowed, model))
                manual = self.manual("Cloud", "Ultra", *flags)
                self.assertEqual(manual["status"], "within_policy" if model == "Cloud" else "outside_policy")
        self.document["pairs"].append(declared_pair("PublicOnly", "Max", 0, data_classes=["public"]))
        self.assertEqual(self.manual("PublicOnly", "Max", "--data-class", "private")["reason_code"], "data_not_declared")
        self.assertEqual(self.manual("PublicOnly", "Max")["status"], "insufficient_data")
        self.assertEqual(self.manual("UnknownLocation", "Ultra")["reason_code"], "location_unknown")

    def test_zero_not_unknown_and_manual_choice_is_retained(self):
        for model, effort, reason in (("UnknownPrice", "Max", "unknown_estimate"),
                                      ("UnknownAvailability", "Max", "availability_unknown"),
                                      ("UnknownLocation", "Ultra", "location_unknown")):
            report = self.manual(model, effort)
            self.assertEqual((report["status"], report["reason_code"]), ("insufficient_data", reason))
        self.assertIsNone(self.manual("UnknownPrice", "Max")["cost"])
        self.document["pairs"].append(declared_pair("FreeLocal", "ExactLabel", 0))
        free = self.manual("FreeLocal", "ExactLabel", spent="70")
        self.assertEqual((free["status"], free["cost"], free["effective_remaining_budget"]), ("within_policy", 0, 0))
        unknown = self.manual("FreeLocal", "ExactLabel", spent="unknown")
        self.assertEqual((unknown["status"], unknown["effective_remaining_budget"]), ("insufficient_data", None))
        code, out, err = self.invoke("--check-pair", "UnknownPrice", "Max", "--format", "text")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("UnknownPrice / Max", out)
        self.assertIn("estimated cost unknown", out)
        self.assertIn("Provider availability: not evaluated", out)

    def test_paired_estimate_uses_all_three_balances_and_no_partial_suggestion(self):
        for scope in ("task", "project", "period"):
            for previous, expected in ((58, "suggested"), (59, "manual"), (None, "manual")):
                with self.subTest(scope=scope, previous=previous):
                    doc = declared_document()
                    spent = "0"
                    if scope == "task":
                        spent = "unknown" if previous is None else str(previous)
                    else:
                        doc[scope + "_budget"]["spent"] = previous
                    result = self.report("--review-minimum-effort", "high", document=doc, spent=spent)
                    self.assertEqual((result["status"], result["minimum_combined_estimated_cost"]), (expected, 12))
                    if expected == "manual":
                        self.assertIsNone(result["worker"])
                        self.assertIsNone(result["reviewer"])
                    if previous is None:
                        self.assertIsNone(result["effective_remaining_budget"])
        self.document["pairs"][1]["cost"] = None  # Only compatible local reviewer estimate now unknown.
        result = self.report("--review-minimum-effort", "high")
        self.assertEqual((result["status"], result["worker"], result["reviewer"],
                          result["minimum_combined_estimated_cost"]), ("manual", None, None, None))

    def test_confirmed_shortfall_remains_visible_with_an_unknown_other_scope(self):
        self.document["project_budget"]["spent"] = 69
        self.document["period_budget"]["spent"] = None
        paired = self.report("--review-minimum-effort", "high")
        self.assertEqual(paired["status"], "manual")
        self.assertEqual(paired["reported_shortfall_scopes"], ["project"])
        self.assertIsNone(paired["budgets"]["period"]["remaining_budget"])
        self.assertEqual(paired["minimum_combined_estimated_cost"], 12)
        self.assertIn("period", paired["budget_reason"])
        manual = self.manual("Worker", "Max")
        self.assertEqual((manual["status"], manual["reported_shortfall_scopes"]), ("outside_policy", ["project"]))
        self.assertIsNone(manual["effective_remaining_budget"])
        single = self.report()
        self.assertEqual((single["status"], single["reported_shortfall_scopes"]), ("manual", ["project"]))

    def test_definite_overspend_is_not_an_unknown_zero_estimate_or_hidden_by_incompatibility(self):
        doc = declared_document()
        doc["pairs"][0]["cost"] = 0
        doc["pairs"][1]["cost"] = 0
        doc["project_budget"]["spent"] = 71
        doc["period_budget"]["spent"] = None
        reports = (self.manual("Worker", "Max", document=doc), self.report(document=doc),
                   self.report("--review-minimum-effort", "high", document=doc),
                   self.manual("UnknownPrice", "Max", document=doc),
                   self.manual("CheapWrongRole", "Ultra", document=doc))
        for report in reports:
            with self.subTest(mode=report.get("mode"), model=report.get("model")):
                self.assertEqual(report["reason_code"], "budget_overspent")
                self.assertEqual(report["reported_overspent_scopes"], ["project"])
                self.assertIn("period", report["budget_reason"])
                self.assertIn("project", report["reason"])
                self.assertIsNone(report["effective_remaining_budget"])
                self.assertEqual(report["reported_shortfall_scopes"], [])
                self.assertIn(report["status"], ("outside_policy", "manual"))
        self.assertEqual(reports[0]["cost"], 0)
        self.assertEqual(reports[2]["minimum_combined_estimated_cost"], 0)
        self.assertIsNone(reports[3]["cost"])
        self.assertEqual(reports[3]["compatibility_reason_code"], "unknown_estimate")
        self.assertEqual(reports[4]["compatibility_reason_code"], "role_not_declared")
        for pair in doc["pairs"]:
            pair["cost"] = None
        unpriced = self.report("--review-minimum-effort", "high", document=doc)
        self.assertEqual((unpriced["reason_code"], unpriced["minimum_combined_estimated_cost"],
                          unpriced["reported_overspent_scopes"]), ("budget_overspent", None, ["project"]))
        code, out, err = self.invoke("--check-pair", "UnknownPrice", "Max", "--format", "text", document=doc)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("estimated cost unknown", out)
        self.assertIn("Overspent scope(s): project", out)
        self.assertIn("configured estimate is unknown", out)

    def test_confirmed_shortfall_and_unknown_availability_are_both_retained(self):
        doc = declared_document()
        doc["pairs"][0]["available"] = None
        doc["project_budget"]["spent"] = 70
        doc["period_budget"]["spent"] = None
        result = self.manual("Worker", "Max", document=doc)
        self.assertEqual((result["status"], result["reason_code"], result["compatibility_reason_code"], result["cost"]),
                         ("outside_policy", "outside_budget", "availability_unknown", 5))
        self.assertEqual(result["reported_shortfall_scopes"], ["project"])
        self.assertEqual(result["reported_overspent_scopes"], [])
        self.assertIsNone(result["declared_pair"]["declared_available"])
        self.assertIsNone(result["effective_remaining_budget"])

    def test_direct_api_selection_cannot_bypass_version_or_manual_identity(self):
        from project_controller.declared_model_policy import (
            DeclaredChoice,
            DeclaredPolicySelection,
        )
        from project_controller.recommendation import ManualChoice, evaluate_policy

        selection = DeclaredPolicySelection()
        for extra in ({"all_budgets": False}, {"all_budgets": True, "check_pair": ManualChoice("Worker", "medium")},
                      {"all_budgets": True, "review_minimum_effort": "high", "check_pair": DeclaredChoice("Worker", "Max")}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                evaluate_policy("development", self.document, spent=0, declared_selection=selection, **extra)
        with self.assertRaises(ValueError):
            evaluate_policy("development", self.document, spent=0, all_budgets=True)
        chosen = DeclaredChoice("Worker", "Max")
        self.document["pairs"].append(declared_pair("Worker", "max", 0, available=False))
        direct = evaluate_policy("development", self.document, spent=0, all_budgets=True,
                                 check_pair=chosen, declared_selection=selection)
        self.assertEqual(direct.report, self.manual("Worker", "Max"))
        self.assertEqual(direct.manual_estimate, 5)
        self.assertEqual(self.manual("Worker", "max")["reason_code"], "unavailable")

    def test_v2_selected_file_replaced_after_read_never_yields_advice_or_ledger_read(self):
        from test_model_policy_loader import replace_during_close

        from project_controller import model_policy

        self.policy.write_text(json.dumps(self.document), encoding="utf-8")
        replacement = self.root / "replacement.json"
        replacement.write_text(json.dumps({**self.document, "budget": 0}), encoding="utf-8")
        ledger = self.root / "not-created"
        with (patch.object(model_policy, "open", side_effect=replace_during_close(self.policy, replacement), create=True),
              patch.object(cli, "evaluate_policy", wraps=cli.evaluate_policy) as evaluate,
              patch.object(cli, "observe_snapshot", wraps=cli.observe_snapshot) as read):
            code, out, err = run_cli("recommend", "development", "--policy", self.policy, "--declared-policy",
                                     "--all-budgets", "--spent", "0", "--check-pair", "Worker", "Max",
                                     "--reservation-snapshot", ledger, "alpha", "A", "period")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("changed", err)
        evaluate.assert_not_called()
        read.assert_not_called()
        self.assertFalse(ledger.exists())

    def test_large_declared_catalog_keeps_final_eligible_pair_under_existing_limit(self):
        doc = declared_document()
        doc["pairs"] = [declared_pair(f"Declared-{index}", "ExactLabel", 1) for index in range(2500)]
        doc["pairs"].append(declared_pair("Final", "Max", 0))
        self.assertLess(len(json.dumps(doc).encode("utf-8")), 1024 * 1024)
        report = self.report(document=doc)
        self.assertEqual((report["model"], report["effort"], report["cost"]), ("Final", "Max", 0))
        # A known zero estimate still cannot justify exceeding a stated budget.
        blocked = self.manual("Final", "Max", spent="71", document=doc)
        self.assertEqual((blocked["status"], blocked["cost"]), ("outside_policy", 0))

    def test_explicit_version_and_strict_shape_never_downgrade(self):
        legacy = {"budget": 70, "project_budget": {"budget": 70, "spent": 0},
                  "period_budget": {"budget": 70, "spent": 0},
                  "models": [{"model": "Legacy", "effort": "medium", "cost": 2, "available": True}]}
        code, out, err = self.invoke(declared=False, document=legacy)
        self.assertEqual((code, err, json.loads(out)["model"]), (0, "", "Legacy"))
        self.assertNotIn("model_policy_version", json.loads(out))
        self.assertEqual(self.invoke(declared=False)[:2], (1, ""))
        self.assertEqual(self.invoke(document=legacy)[:2], (1, ""))
        hybrid = {**self.document, "models": legacy["models"]}
        self.assertEqual(self.invoke(declared=False, document=hybrid)[:2], (1, ""))
        self.assertEqual(self.invoke(document=hybrid)[:2], (1, ""))
        for changes in ({"model_policy_version": True}, {"model_policy_version": 3}, {"private_extra": "SECRET"}):
            with self.subTest(changes=changes):
                code, out, err = self.invoke(document={**self.document, **changes})
                self.assertEqual((code, out), (1, ""))
                self.assertNotIn("SECRET", err)
        for changes in ({"cost": True}, {"cost": -1}, {"declared_level": "ultra"}, {"roles": ["worker", "worker"]},
                        {"capabilities": ["missing"]}, {"available": "yes"}, {"location": "remote"},
                        {"data_classes": ["unknown", "secret"]}, {"effort": " Max"}, {"model": "\n"},
                        {"extra": "SECRET"}):
            with self.subTest(changes=changes):
                doc = declared_document()
                doc["pairs"].append(dict(declared_pair("Other", "Max", 3), **changes))
                code, out, err = self.invoke(document=doc)
                self.assertEqual((code, out), (1, ""))
                self.assertNotIn("SECRET", err)
        self.document["pairs"].append(dict(self.document["pairs"][0], location="cloud"))
        self.assertEqual(self.invoke()[:2], (1, ""))

    def test_invalid_selection_rejected_before_policy_read(self):
        options = ("--all-budgets", "--spent", "0")
        for flags in (("--declared-policy",), (*options, "--data-class", "public"), (*options, "--allow-cloud"),
                      (*options, "--declared-policy", "--declared-policy"),
                      (*options, "--declared-policy", "--data-class", "private", "--data-class", "public"),
                      (*options, "--declared-policy", "--allow-cloud", "--allow-cloud"),
                      (*options, "--declared-policy", "--data-class", "secret"),
                      (*options, "--check-pair", "Worker", "Max")):
            with self.subTest(flags=flags), patch.object(cli, "load_model_policy") as read:
                self.assertEqual(run_cli("recommend", "development", "--policy", self.policy, *flags)[:2], (2, ""))
                read.assert_not_called()
