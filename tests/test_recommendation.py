import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from project_controller.__main__ import main
from project_controller.recommendation import recommend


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

    def invoke(self, contents, *options):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text(contents, encoding="utf-8")
            argv = ["project_controller", "recommend", "routine", "--policy", str(path), *options]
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
