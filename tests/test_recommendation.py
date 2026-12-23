import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from project_controller.__main__ import main
from project_controller.recommendation import ManualChoice, recommend


def pair(model, effort, cost, available=True):
    return {"model": model, "effort": effort, "cost": cost, "available": available}


class RecommendationTests(unittest.TestCase):
    def setUp(self):
        self.policy = {"budget": 3, "models": [
            pair("Luna", "low", 1), pair("Sol", "medium", 2), pair("Astra", "high", 3)
        ]}

    def test_selects_for_each_task(self):
        for task, model, effort in (
            ("routine", "Luna", "low"),
            ("development", "Sol", "medium"),
            ("high-risk", "Astra", "high"),
        ):
            with self.subTest(task=task):
                result = recommend(task, self.policy)
                self.assertEqual((result["status"], result["model"], result["effort"]),
                                 ("suggested", model, effort))

    def test_override_raises_but_cannot_lower_floor(self):
        self.assertEqual(recommend("routine", self.policy, "medium")["model"], "Sol")
        self.assertEqual(recommend("high-risk", self.policy, "low")["model"], "Astra")

    def test_unavailable_pairs_and_budget(self):
        self.policy["models"][1]["available"] = False
        self.assertEqual(recommend("development", self.policy)["model"], "Astra")
        self.policy["budget"] = 2
        result = recommend("development", self.policy)
        self.assertEqual((result["status"], result["model"]), ("manual", None))
        self.assertIn("within budget", result["reason"])
        self.policy["models"].pop()
        self.assertIn("No available pair", recommend("development", self.policy)["reason"])

    def test_cost_then_effort_then_model_name_break_ties(self):
        self.policy["models"] = [
            pair("Sol", "low", 2), pair("Sol", "medium", 1),
            pair("Luna", "low", 1), pair("Another", "low", 1),
        ]
        for pairs in (self.policy["models"], self.policy["models"][::-1]):
            result = recommend("routine", {"models": pairs, "budget": 2})
            self.assertEqual((result["model"], result["effort"]), ("Another", "low"))
        policy = {"models": [pair("Sol", "medium", 1), pair("Luna", "low", 2)], "budget": 2}
        self.assertEqual(recommend("routine", policy)["model"], "Sol")

    def test_rejects_malformed_policy(self):
        for policy in (
            [],
            {"budget": True, "models": []},
            {"budget": -1, "models": []},
            {"budget": 1, "models": [{"model": "Luna"}]},
            {"budget": 1, "models": [pair("Luna", [], 1)]},
            {"budget": 1, "models": [pair("Luna", "low", 1)] * 2},
            {"budget": 1, "models": [pair("Luna", "low", 1, "yes")]},
        ):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                recommend("routine", policy)

    def invoke(self, contents, *options, task="routine"):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text(contents, encoding="utf-8")
            argv = ["project_controller", "recommend", task, "--policy", str(path), *options]
            with patch("sys.argv", argv), redirect_stdout(io.StringIO()) as output, \
                    redirect_stderr(io.StringIO()) as error:
                try:
                    status = main()
                except SystemExit as exc:
                    status = exc.code
        return status, output.getvalue(), error.getvalue()

    def test_cli_json_and_manual_text(self):
        status, output, error = self.invoke(json.dumps(self.policy))
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(output)["model"], "Luna")
        self.policy["budget"] = 0
        status, output, error = self.invoke(json.dumps(self.policy), "--format", "text")
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Manual selection", output)

    def test_cli_invalid_json_reports_error(self):
        status, output, error = self.invoke("{")
        self.assertEqual((status, output), (1, ""))
        self.assertIn("project-controller:", error)

    def test_spent_preserves_total_and_has_an_inclusive_remaining_boundary(self):
        for spent, remaining, model, cost in (
            (0, 3, "Sol", 2), (1, 2, "Sol", 2), (2, 1, None, None),
        ):
            with self.subTest(spent=spent):
                code, out, err = self.invoke(json.dumps(self.policy), "--minimum-effort", "medium",
                                             "--spent", str(spent))
                self.assertEqual((code, err), (0, ""))
                result = json.loads(out)
                self.assertEqual((result["budget"], result["spent"], result["remaining_budget"]), (3, spent, remaining))
                self.assertEqual((result["model"], result["cost"]), (model, cost))

    def test_over_budget_never_suggests_even_free_model_and_unknown_is_not_zero(self):
        policy = json.dumps({"budget": 3, "models": [pair("Free", "low", 0)]})
        for spent, balance, expected_cost in (("3", 0, 0), ("4", 0, None), ("unknown", None, None)):
            with self.subTest(spent=spent):
                code, out, err = self.invoke(policy, "--spent", spent)
                self.assertEqual((code, err), (0, ""))
                result = json.loads(out)
                self.assertEqual((result["budget"], result["remaining_budget"], result["cost"]),
                                 (3, balance, expected_cost))
                self.assertEqual(result["spent"], None if spent == "unknown" else int(spent))
                if expected_cost is None:
                    self.assertEqual((result["status"], result["model"], result["effort"]), ("manual", None, None))
                if spent == "unknown":
                    self.assertIn("unknown", result["reason"].lower())

    def test_invalid_or_duplicate_spent_is_a_usage_error_before_policy_read(self):
        for options in (
            ("--spent", "-1"), ("--spent", "-0"), ("--spent", "+1"), ("--spent", "2.0"),
            ("--spent", " 2"), ("--spent", "２"), ("--spent", "1_0"), ("--spent", "Unknown"),
            ("--spent", ""), ("--spent", "9" * 5000), ("--spent",), ("--spent", "1", "--spent", "1"),
        ):
            with self.subTest(options=options), patch.object(Path, "read_text", side_effect=AssertionError):
                code, out, err = self.invoke("not a policy", *options)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("error:", err)

    def test_unknown_still_validates_complete_policy_and_shows_only_reported_values(self):
        code, out, err = self.invoke('{"budget":3,"models":[{"model":"bad"}]}', "--spent", "unknown")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("model pair", err)
        policy = json.dumps(self.policy)
        code, out, err = self.invoke(policy, "--format", "text", "--spent", "unknown")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Total budget: 3; reported spent: unknown; remaining budget: unknown.", out)
        self.assertNotIn("estimated cost", out)
        code, out, err = self.invoke(policy, "--format", "text", "--spent", "2")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Luna / low (estimated cost 1)", out)
        self.assertIn("Total budget: 3; reported spent: 2; remaining budget: 1.", out)

    def test_spent_requires_exact_integer_or_unknown_and_is_discoverable(self):
        for invalid in (False, True, 1.0, -1, "1", "unknown"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                recommend("routine", self.policy, spent=invalid)
        code, out, err = self.invoke(json.dumps(self.policy), "--help")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("--spent", out)

    def test_no_spent_preserves_output_bytes(self):
        policy = json.dumps(self.policy)
        reason = "Lowest configured cost among available pairs meeting the minimum effort and budget."
        code, json_out, err = self.invoke(policy)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json_out, json.dumps({
            "task": "routine", "minimum_effort": "low", "budget": 3, "status": "suggested",
            "model": "Luna", "effort": "low", "cost": 1, "reason": reason,
        }, indent=2) + "\n")
        self.assertEqual(self.invoke(policy, "--format", "text"), (0, f"Luna / low (cost 1). {reason}\n", ""))

    def test_all_budgets_use_smallest_remaining_and_preserve_task_totals(self):
        self.policy.update(project_budget={"budget": 10, "spent": 7}, period_budget={"budget": 8, "spent": 6})
        for spent, expected_status, remaining in ((1, "suggested", 2), (2, "manual", 1)):
            with self.subTest(spent=spent):
                code, out, err = self.invoke(json.dumps(self.policy), "--spent", str(spent), "--all-budgets",
                                             "--minimum-effort", "medium")
                self.assertEqual((code, err), (0, ""))
                result = json.loads(out)
                self.assertEqual((result["budget"], result["spent"], result["remaining_budget"]), (3, spent, 3 - spent))
                self.assertEqual(result["budgets"], {
                    "task": {"budget": 3, "spent": spent, "remaining_budget": 3 - spent},
                    "project": {"budget": 10, "spent": 7, "remaining_budget": 3},
                    "period": {"budget": 8, "spent": 6, "remaining_budget": 2},
                })
                self.assertEqual((result["status"], result["effective_remaining_budget"]), (expected_status, remaining))
                self.assertEqual(result["model"], "Sol" if expected_status == "suggested" else None)
        self.policy["project_budget"]["spent"] = 9
        code, out, err = self.invoke(json.dumps(self.policy), "--spent", "0", "--all-budgets",
                                     "--minimum-effort", "medium")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((json.loads(out)["status"], json.loads(out)["effective_remaining_budget"]), ("manual", 1))

    def test_all_budgets_report_named_unknown_and_overspent_scopes_even_for_free_models(self):
        policy = {"budget": 3, "models": [pair("Free", "low", 0)],
                  "project_budget": {"budget": 0, "spent": 1}, "period_budget": {"budget": 5, "spent": None}}
        code, out, err = self.invoke(json.dumps(policy), "--spent", "unknown", "--all-budgets")
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual((result["status"], result["model"], result["cost"], result["effective_remaining_budget"]),
                         ("manual", None, None, None))
        self.assertEqual(result["budgets"]["task"]["remaining_budget"], None)
        self.assertEqual(result["budgets"]["project"]["remaining_budget"], 0)
        self.assertEqual(result["budgets"]["period"]["remaining_budget"], None)
        for word in ("unknown", "task", "period", "exceeds", "project"):
            self.assertIn(word, result["reason"].lower())

        policy["period_budget"]["spent"] = 0
        code, out, err = self.invoke(json.dumps(policy), "--spent", "0", "--all-budgets")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((json.loads(out)["status"], json.loads(out)["effective_remaining_budget"]), ("manual", 0))
        policy["project_budget"]["spent"] = 0
        code, out, err = self.invoke(json.dumps(policy), "--spent", "3", "--all-budgets")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((json.loads(out)["status"], json.loads(out)["cost"]), ("suggested", 0))

    def test_risk_availability_and_combined_estimate_share_the_same_budget_decision(self):
        work, review = 2, 1
        models = [pair("Too shallow", "low", 0), pair("Unavailable", "high", 1, False),
                  pair("Zulu", "high", work + review), pair("Alpha", "high", work + review)]
        policy = {"budget": 10, "models": models, "project_budget": {"budget": 10, "spent": 6},
                  "period_budget": {"budget": 6, "spent": 3}}

        def result():
            code, out, err = self.invoke(json.dumps(policy), "--spent", "5", "--all-budgets",
                                         "--minimum-effort", "low", task="high-risk")
            self.assertEqual((code, err), (0, ""))
            return json.loads(out)

        chosen = result()
        self.assertEqual((chosen["minimum_effort"], chosen["effective_remaining_budget"]), ("high", 3))
        self.assertEqual((chosen["status"], chosen["model"], chosen["effort"], chosen["cost"]),
                         ("suggested", "Alpha", "high", 3))
        self.assertEqual({key: value["remaining_budget"] for key, value in chosen["budgets"].items()},
                         {"task": 5, "project": 4, "period": 3})
        models.reverse()
        self.assertEqual(result(), chosen)

        policy["period_budget"]["spent"] = 4  # Work alone fits; its review does not.
        insufficient = result()
        self.assertEqual((insufficient["status"], insufficient["model"], insufficient["cost"],
                          insufficient["effective_remaining_budget"]), ("manual", None, None, 2))
        self.assertIn("within budget", insufficient["reason"])
        policy["period_budget"]["spent"] = None
        unknown = result()
        self.assertEqual((unknown["status"], unknown["model"], unknown["effective_remaining_budget"]),
                         ("manual", None, None))
        self.assertIn("unknown", unknown["reason"])
        self.assertIn("period", unknown["reason"])

    def test_scope_validation_is_opt_in_and_requires_explicit_spending(self):
        malformed = (None, [], {}, {"budget": 2}, {"budget": True, "spent": None},
                     {"budget": -1, "spent": 2}, {"budget": 2, "spent": False},
                     {"budget": 2, "spent": -1}, {"budget": 2, "spent": 1.0},
                     {"budget": 2, "spent": "unknown"}, {"budget": 2, "spent": None, "extra": 0})
        base = json.dumps(self.policy)
        for scope in ("project_budget", "period_budget"):
            for bad in malformed:
                with self.subTest(scope=scope, value=bad):
                    policy = self.policy | {"project_budget": {"budget": 2, "spent": 0},
                                            "period_budget": {"budget": 2, "spent": 0}, scope: bad}
                    contents = json.dumps(policy)
                    self.assertEqual(self.invoke(contents), self.invoke(base))
                    self.assertEqual(self.invoke(contents, "--spent", "1"), self.invoke(base, "--spent", "1"))
                    code, out, err = self.invoke(contents, "--spent", "unknown", "--all-budgets")
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn(scope, err)

        with patch.object(Path, "read_text", side_effect=AssertionError):
            for options in (("--all-budgets",), ("--all-budgets", "--all-budgets", "--spent", "1")):
                code, out, err = self.invoke(base, *options)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("error:", err)

    def test_all_budgets_text_shows_each_balance_without_inferred_estimate(self):
        self.policy.update(project_budget={"budget": 10, "spent": 2}, period_budget={"budget": 8, "spent": None})
        code, out, err = self.invoke(json.dumps(self.policy), "--spent", "2", "--all-budgets", "--format", "text")
        self.assertEqual((code, err), (0, ""))
        for sentence in (
            "Task budget: 3; reported spent: 2; remaining budget: 1.",
            "Project budget: 10; reported spent: 2; remaining budget: 8.",
            "Period budget: 8; reported spent: unknown; remaining budget: unknown.",
            "Effective remaining budget: unknown.",
        ):
            self.assertIn(sentence, out)
        self.assertNotIn("estimated cost", out)
        code, out, err = self.invoke(json.dumps(self.policy), "--help")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("--all-budgets", out)

    def checked_pair(self, policy, model, effort, *, spent="0", task="development", options=()):
        code, out, err = self.invoke(json.dumps(policy), "--all-budgets", "--spent", spent,
                                     "--check-pair", model, effort, *options, task=task)
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual((result["mode"], result["model"], result["effort"], result["execution_authorization"]),
                         ("manual_pair_check", model, effort, "not_evaluated"))
        return result

    def manual_policy(self):
        return {"budget": 3, "project_budget": {"budget": 6, "spent": 3},
                "period_budget": {"budget": 10, "spent": 7},
                "models": [pair("Basic", "medium", 1), pair("Pro", "high", 3)]}

    def test_manual_check_retains_requested_noncheapest_pair_and_is_order_independent(self):
        policy = self.manual_policy()
        code, out, err = self.invoke(json.dumps(policy), "--all-budgets", "--spent", "0", task="development")
        self.assertEqual((code, err, json.loads(out)["model"]), (0, "", "Basic"))
        checked = self.checked_pair(policy, "Pro", "high")
        self.assertEqual((checked["status"], checked["cost"], checked["effective_remaining_budget"]),
                         ("within_policy", 3, 3))
        policy["models"].reverse()
        self.assertEqual(self.checked_pair(policy, "Pro", "high"), checked)
        for binding in ("task", "project_budget", "period_budget"):
            limited = self.manual_policy()
            if binding != "task":
                limited[binding]["spent"] += 1
            with self.subTest(binding=binding):
                result = self.checked_pair(limited, "Pro", "high", spent="1" if binding == "task" else "0")
                self.assertEqual((result["status"], result["cost"], result["effective_remaining_budget"]),
                                 ("outside_policy", 3, 2))

    def test_manual_choice_requires_exact_available_pair_above_risk_floor(self):
        policy = self.manual_policy()
        policy["models"].extend([pair("Pro", "low", 1), pair("Basic", "high", 2, False)])
        for model, effort, task, override, reason in (
            ("Pro", "medium", "development", "low", "not listed"),
            ("pro", "high", "development", "low", "not listed"),
            ("Basic", "high", "development", "low", "unavailable"),
            ("Basic", "medium", "high-risk", "low", "minimum effort"),
            ("Basic", "medium", "routine", "high", "minimum effort"),
        ):
            with self.subTest(model=model, effort=effort, task=task, override=override):
                result = self.checked_pair(policy, model, effort, task=task, options=("--minimum-effort", override))
                self.assertEqual(result["status"], "outside_policy")
                self.assertIn(reason, result["reason"].lower())
                if reason == "not listed":
                    self.assertIsNone(result["cost"])

    def test_manual_zero_estimate_is_not_permission_when_spending_unknown_or_overspent(self):
        for scope in ("task", "project_budget", "period_budget"):
            for condition, expected in (("equal", "within_policy"), ("over", "outside_policy"),
                                        ("unknown", "insufficient_data")):
                policy = self.manual_policy()
                policy["models"].append(pair("Free", "high", 0))
                task_spent = "0"
                if scope == "task":
                    task_spent = {"equal": "3", "over": "4", "unknown": "unknown"}[condition]
                else:
                    limit = policy[scope]["budget"]
                    policy[scope]["spent"] = {"equal": limit, "over": limit + 1, "unknown": None}[condition]
                with self.subTest(scope=scope, condition=condition):
                    result = self.checked_pair(policy, "Free", "high", spent=task_spent)
                    self.assertEqual(result["status"], expected)
                    self.assertEqual(result["effective_remaining_budget"], None if condition == "unknown" else 0)

    def test_manual_cli_reports_non_authority_in_text_and_validates_whole_policy(self):
        policy = self.manual_policy()
        options = ("--all-budgets", "--spent", "0", "--check-pair", "Pro", "high")
        code, out, err = self.invoke(json.dumps(policy), *options, "--format", "text")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Pro / high", out)
        self.assertIn("within_policy", out)
        self.assertIn("estimated cost 3, minimum effort low", out)
        self.assertIn("Execution authorization: not evaluated", out)
        self.assertIn("Effective remaining budget: 3.", out)
        self.assertNotIn("Basic", out)
        for malformed in (pair("Other", "low", True), pair("Other", "low", None),
                          pair("Basic", "medium", 2), pair("Other", "low", 1, 1)):
            with self.subTest(malformed=malformed):
                bad = dict(policy, models=policy["models"] + [malformed])
                code, out, err = self.invoke(json.dumps(bad), *options)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("project-controller:", err)
        del policy["period_budget"]
        self.assertEqual(self.invoke(json.dumps(policy), *options)[:2], (1, ""))

    def test_invalid_manual_requests_never_read_policy(self):
        selected = ("--check-pair", "Pro", "high")
        full = ("--all-budgets", "--spent", "0")
        for options in (selected, ("--spent", "0", *selected), ("--all-budgets", *selected),
                        (*full, *selected, *selected), (*full, "--check-pair", "Pro"),
                        (*full, "--check-pair", "Pro", "ultra"), (*full, "--check-pair", "", "low"),
                        (*full, "--check-pair", " Pro", "high"), (*full, "--check-pair", "P\nro", "high"),
                        (*full, "--check-p", "Pro", "high")):
            with self.subTest(options=options), patch.object(Path, "read_text", side_effect=AssertionError):
                self.assertEqual(self.invoke("not a policy", *options)[:2], (2, ""))

    def test_manual_api_invalid_types_and_task_only_budget_do_not_give_a_positive_result(self):
        for model, effort in ((None, "high"), (False, "medium"), ("Pro", []), ("Pro", True)):
            with self.subTest(model=model, effort=effort), self.assertRaises(ValueError):
                ManualChoice(model, effort)
        for choice, all_budgets in ((ManualChoice("Pro", "high"), False), (("Pro", "high"), True)):
            with self.subTest(choice=choice), self.assertRaises(ValueError):
                recommend("routine", self.manual_policy(), spent=0, all_budgets=all_budgets, check_pair=choice)
