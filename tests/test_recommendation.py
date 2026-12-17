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
                status = main()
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
