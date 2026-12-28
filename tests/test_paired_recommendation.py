"""Local configured estimates for both work and review, never a dispatch."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_recommendation as fixture
from test_recommendation import pair

from project_controller.recommendation import ManualChoice, evaluate_policy, recommend


class PairedRecommendationTests(unittest.TestCase):
    def setUp(self):
        self.cli = fixture.RecommendationTests()
        self.cli.setUp()
        self.policy = {"budget": 9, "project_budget": {"budget": 10, "spent": 4},
                       "period_budget": {"budget": 8, "spent": 3},
                       "models": [pair("Luna", "low", 1), pair("Sol", "medium", 2), pair("Astra", "high", 3),
                                  pair("Unavailable", "high", 0, False)]}

    def invoke(self, *options, task="routine", spent="4", review="high", policy=None):
        return self.cli.invoke(json.dumps(self.policy if policy is None else policy), "--all-budgets", "--spent", spent,
                               "--review-minimum-effort", review, *options, task=task)

    def report(self, *options, **kwargs):
        rc, out, err = self.invoke(*options, **kwargs)
        self.assertEqual((rc, err), (0, ""), out)
        result = json.loads(out)
        self.assertEqual(result["mode"], "work_and_review")
        self.assertEqual(result["cost_basis"], "configured_policy_estimates")
        for field in ("execution_authorization", "independent_review", "provider_availability"):
            self.assertEqual(result[field], "not_evaluated")
        for field in ("model", "effort", "cost", "reservation_snapshot"):
            self.assertNotIn(field, result)
        return result

    def chosen(self, result, worker, reviewer, total):
        self.assertEqual((result["status"], result["worker"], result["reviewer"], result["minimum_combined_estimated_cost"]),
                         ("suggested", {"model": worker[0], "effort": worker[1], "estimated_cost": worker[2]},
                          {"model": reviewer[0], "effort": reviewer[1], "estimated_cost": reviewer[2]}, total))

    def manual(self, result, total):
        self.assertEqual((result["status"], result["worker"], result["reviewer"], result["minimum_combined_estimated_cost"]),
                         ("manual", None, None, total))

    def test_routine_work_and_high_review_exact_sum_and_api_share_policy(self):
        result = self.report()
        self.chosen(result, ("Luna", "low", 1), ("Astra", "high", 3), 4)
        self.assertEqual((result["worker_minimum_effort"], result["requested_review_minimum_effort"],
                          result["review_minimum_effort"], result["effective_remaining_budget"]), ("low", "high", "high", 5))
        self.assertEqual(result["budgets"], {"task": {"budget": 9, "spent": 4, "remaining_budget": 5},
                         "project": {"budget": 10, "spent": 4, "remaining_budget": 6},
                         "period": {"budget": 8, "spent": 3, "remaining_budget": 5}})
        self.assertEqual(recommend("routine", self.policy, spent=4, all_budgets=True, review_minimum_effort="high"), result)
        checked = evaluate_policy("routine", self.policy, spent=4, all_budgets=True, review_minimum_effort="high")
        self.assertEqual(checked.report, result)
        self.assertIsNone(checked.manual_estimate)

    def test_risk_and_worker_override_raise_review_floor_and_same_pair_counts_twice(self):
        for task, override, requested, effective, model, cost in (
                ("high-risk", "low", "low", "high", "Astra", 3),
                ("routine", "high", "medium", "high", "Astra", 3),
                ("development", "low", "low", "medium", "Sol", 2)):
            with self.subTest(task=task, override=override, requested=requested):
                policy = {**self.policy, "project_budget": {"budget": 10, "spent": 0},
                          "period_budget": {"budget": 9, "spent": 0}}
                result = self.report("--minimum-effort", override, task=task, review=requested, spent="0", policy=policy)
                self.assertEqual((result["worker_minimum_effort"], result["requested_review_minimum_effort"],
                                  result["review_minimum_effort"]), (effective, requested, effective))
                self.chosen(result, (model, effective, cost), (model, effective, cost), 2 * cost)

    def test_cost_then_effort_then_name_ties_independent_of_policy_order(self):
        policy = {**self.policy, "models": [pair("Zulu", "low", 1), pair("Alpha", "low", 1),
                  pair("Cheapest high", "high", 1), pair("Bravo", "medium", 1), pair("Able", "medium", 1)]}
        result = self.report(policy=policy, review="medium")
        self.chosen(result, ("Alpha", "low", 1), ("Able", "medium", 1), 2)
        policy["models"].reverse()
        self.assertEqual(self.report(policy=policy, review="medium"), result)

    def test_combined_estimate_binds_each_remaining_scope_even_when_individual_pairs_fit(self):
        for scope in ("task", "project", "period"):
            policy = json.loads(json.dumps(self.policy))
            spent = "6" if scope == "task" else "4"
            if scope != "task":
                binding = policy[scope + "_budget"]
                binding["spent"] = binding["budget"] - 3
            with self.subTest(scope=scope):
                result = self.report(spent=spent, policy=policy)
                self.manual(result, 4)
                self.assertEqual(result["effective_remaining_budget"], 3)
                self.assertIn(scope, result["reason"].lower())
                self.assertIn("combined", result["reason"].lower())
        result = self.report(spent="5")
        self.chosen(result, ("Luna", "low", 1), ("Astra", "high", 3), 4)

    def test_unknown_overspent_and_combined_known_shortfall_are_distinct(self):
        policy = {**self.policy, "project_budget": {"budget": 10, "spent": 7},
                  "period_budget": {"budget": 8, "spent": 9}}
        result = self.report(spent="unknown", policy=policy)
        self.manual(result, 4)
        self.assertIsNone(result["effective_remaining_budget"])
        for word in ("unknown", "task", "project", "period", "exceeds", "combined"):
            self.assertIn(word, result["reason"].lower())
        policy["models"] = [pair("Free", "high", 0)]
        self.manual(self.report(spent="0", policy=policy), 0)
        policy["period_budget"]["spent"] = 8
        result = self.report(spent="9", policy=policy)
        self.chosen(result, ("Free", "high", 0), ("Free", "high", 0), 0)
        policy["project_budget"]["spent"] = None
        self.manual(self.report(spent="9", policy=policy), 0)

    def test_missing_eligible_reviewer_and_worker_never_partial_suggestion(self):
        policy = {**self.policy, "models": [pair("Luna", "low", 1), pair("Unavailable", "high", 0, False)]}
        result = self.report(policy=policy)
        self.manual(result, None)
        self.assertIn("review", result["reason"].lower())
        result = self.report(policy=policy, task="high-risk")
        self.manual(result, None)
        self.assertIn("worker", result["reason"].lower())
        self.assertIn("review", result["reason"].lower())

    def test_explicit_flag_validation_before_policy_read_and_text_output(self):
        full = ("--all-budgets", "--spent", "0")
        selected = ("--review-minimum-effort", "high")
        for options in (selected, ("--spent", "0", *selected), ("--all-budgets", *selected),
                        (*full, *selected, *selected), (*full, "--review-minimum-effort", "ultra"),
                        (*full, "--review-min", "high"), (*full, *selected, "--check-pair", "Astra", "high"),
                        (*full, *selected, "--reservation-snapshot", "state", "demo", "A", "dec")):
            with self.subTest(options=options), patch.object(Path, "read_text", side_effect=AssertionError("read policy")):
                self.assertEqual(self.cli.invoke("not a policy", *options)[:2], (2, ""))
        rc, out, err = self.invoke("--format", "text")
        self.assertEqual((rc, err), (0, ""))
        for phrase in ("Luna / low", "Astra / high", "estimated cost 1", "estimated cost 3",
                       "Minimum combined configured estimate: 4", "Execution authorization: not evaluated",
                       "Independent review: not evaluated", "Provider availability: not evaluated"):
            self.assertIn(phrase, out)
        rc, out, err = self.invoke("--format", "text", spent="6")
        self.assertEqual((rc, err), (0, ""))
        self.assertNotIn("Luna", out)
        self.assertNotIn("Astra", out)
        self.assertIn("Minimum combined configured estimate: 4", out)
        self.assertIn("--review-minimum-effort", self.cli.invoke(json.dumps(self.policy), "--help")[1])

    def test_legacy_all_budgets_output_shape_and_api_validation(self):
        rc, out, err = self.cli.invoke(json.dumps(self.policy), "--all-budgets", "--spent", "4")
        self.assertEqual((rc, err), (0, ""))
        actual = json.loads(out)
        self.assertEqual(set(actual), {"task", "minimum_effort", "budget", "status", "model", "effort", "cost",
                                      "spent", "remaining_budget", "budgets", "effective_remaining_budget", "reason"})
        self.assertEqual((actual["model"], actual["effort"], actual["cost"]), ("Luna", "low", 1))
        self.assertEqual(out, json.dumps(recommend("routine", self.policy, spent=4, all_budgets=True), indent=2) + "\n")
        for extra in ({"review_minimum_effort": "high"}, {"all_budgets": True, "review_minimum_effort": "high"},
                      {"all_budgets": True, "spent": 0, "review_minimum_effort": "ultra"},
                      {"all_budgets": True, "spent": 0, "review_minimum_effort": True},
                      {"all_budgets": True, "spent": 0, "review_minimum_effort": "high", "check_pair": ManualChoice("Astra", "high")}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                recommend("routine", self.policy, **extra)
