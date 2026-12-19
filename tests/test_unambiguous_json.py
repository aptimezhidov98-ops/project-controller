"""Public CLI regression checks for ambiguous or excessively nested JSON inputs."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_github import HEAD, OTHER_HEAD, pull_request, workflow
from test_next_action import PR, pr_reads
from test_shared_rate_limit import WORKFLOWS

from project_controller.__main__ import main


def raw_object_with_repeated_member(data, name, *values):
    # Construct raw member pairs deliberately; a dict would discard duplicates.
    pairs = [(key, value) for key, value in data.items() if key != name]
    pairs.extend((name, value) for value in values)
    return "{" + ",".join(f"{json.dumps(key)}:{json.dumps(value)}" for key, value in pairs) + "}"


def workflow_listing(raw_workflow):
    return '{"total_count":1,"workflow_runs":[' + raw_workflow + "]}"


def too_deep():
    # CPython 3.12 also has a C recursion guard above the Python default limit.
    depth = max(12_000, sys.getrecursionlimit() + 100)
    return "[" * depth + "0" + "]" * depth


class RawResponse(io.BytesIO):
    def __init__(self, value):
        raw = value if isinstance(value, str) else json.dumps(value)
        super().__init__(raw.encode("utf-8"))
        self.headers = {}


class UnambiguousJSONTests(unittest.TestCase):
    def invoke(self, args, reads=()):
        observed = []

        def urlopen(request, *, timeout):
            url = urlsplit(request.full_url)
            observed.append(url.path)
            self.assertLessEqual(len(observed), len(reads), f"unexpected HTTP call: {url.path}")
            expected_path, value = reads[len(observed) - 1]
            self.assertEqual(url.path, expected_path)
            if url.path == WORKFLOWS:
                self.assertEqual(parse_qs(url.query)["head_sha"], [HEAD])
            return RawResponse(value)

        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["pc", *args]), patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        self.assertEqual(observed, [path for path, _ in reads])
        return code, out.getvalue(), err.getvalue()

    def recommend(self, raw):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name, "policy.json")
            path.write_text(raw, encoding="utf-8")
            return self.invoke(["recommend", "routine", "--policy", str(path)])

    def assert_friendly_failure(self, result):
        code, out, err = result
        self.assertEqual((code, out), (1, ""))
        self.assertIn("project-controller:", err)
        self.assertRegex(err, r"(?i)JSON|duplicate|nest")
        self.assertNotIn("Traceback", err)

    def test_policy_rejects_repeated_budget_even_when_values_match(self):
        for pair in ((0, 5), (5, 0), (5, 5)):
            with self.subTest(budget=pair):
                raw = raw_object_with_repeated_member(
                    {"models": [{"model": "Simple", "effort": "low", "cost": 2, "available": True}]},
                    "budget", *pair,
                )
                self.assert_friendly_failure(self.recommend(raw))

    def test_policy_rejects_a_repeated_nested_member(self):
        nested = raw_object_with_repeated_member(
            {"model": "Simple", "effort": "low", "cost": 2}, "available", False, True,
        )
        self.assert_friendly_failure(self.recommend('{"budget":5,"models":[' + nested + "]}"))

    def test_policy_rejects_non_json_constants_even_in_unused_metadata(self):
        model = '"model":"Simple","effort":"low","cost":2,"available":true'
        locations = (
            '{"budget":2,"models":[{' + model + '}],"extra":TOKEN}',
            '{"budget":2,"models":[{' + model + ',"metadata":{"values":[0,TOKEN]}}]}',
        )
        for token in ("NaN", "Infinity", "-Infinity"):
            for index, template in enumerate(locations):
                with self.subTest(token=token, location=index):
                    self.assert_friendly_failure(self.recommend(template.replace("TOKEN", token)))

    def test_policy_still_accepts_valid_unused_metadata(self):
        raw = ('{"budget":2,"models":[{"model":"Simple","effort":"low","cost":2,'
               '"available":true,"metadata":{"values":["NaN","Infinity","-Infinity",null,1.25]}}],'
               '"extra":null}')
        code, out, err = self.recommend(raw)
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual((result["status"], result["model"]), ("suggested", "Simple"))

    def test_api_rejects_repeated_workflow_conclusion_before_further_requests_or_history(self):
        for pair in (("failure", "success"), ("success", "failure"), ("success", "success")):
            with self.subTest(conclusion=pair), tempfile.TemporaryDirectory() as history:
                raw = workflow_listing(raw_object_with_repeated_member(
                    workflow(), "conclusion", *pair,
                ))
                reads = [(PR, pull_request()), (WORKFLOWS, raw)]
                result = self.invoke(["example/project", "7", "--history", history], reads)
                self.assert_friendly_failure(result)
                self.assertEqual(list(Path(history).iterdir()), [])

    def test_api_rejects_duplicate_nested_head_member(self):
        for pair in ((HEAD, OTHER_HEAD), (OTHER_HEAD, HEAD), (HEAD, HEAD)):
            with self.subTest(identical=pair[0] == pair[1], first=pair[0][0]):
                raw_head = raw_object_with_repeated_member({}, "sha", *pair)
                raw = '{"state":"open","head":' + raw_head + "}"
                self.assert_friendly_failure(self.invoke(["example/project", "7"], [(PR, raw)]))

    def test_overly_nested_policy_is_a_friendly_configuration_failure(self):
        self.assert_friendly_failure(self.recommend(
            '{"budget":0,"models":[],"extra":' + too_deep() + "}",
        ))

    def test_overly_nested_api_payload_has_no_report_and_preserves_saved_history(self):
        with tempfile.TemporaryDirectory() as history:
            flags = ["example/project", "7", "--history", history]
            self.assertEqual(self.invoke(flags, pr_reads(workflow()))[0], 0)
            path, = Path(history).glob("*.json")
            entries = set(Path(history).iterdir())
            before = path.read_bytes()
            raw = '{"total_count":0,"workflow_runs":[],"extra":' + too_deep() + "}"
            result = self.invoke(flags, [(PR, pull_request()), (WORKFLOWS, raw)])
            self.assert_friendly_failure(result)
            self.assertEqual(set(Path(history).iterdir()), entries)
            self.assertEqual(path.read_bytes(), before)

    def test_repeated_history_identity_is_an_invalid_baseline_not_a_current_failure(self):
        expected = ["example/project", "pull_request", 7]
        other = ["example/project", "pull_request", 27]
        for pair in ((expected, other), (other, expected), (expected, expected)):
            with self.subTest(identities=pair), tempfile.TemporaryDirectory() as history:
                flags = ["example/project", "7", "--history", history]
                self.assertEqual(self.invoke(flags, pr_reads(workflow()))[0], 0)
                path, = Path(history).glob("*.json")
                initial = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(initial["identity"], expected)
                path.write_text(raw_object_with_repeated_member(initial, "identity", *pair),
                                encoding="utf-8")
                new = workflow(conclusion="failure")
                new["run_attempt"] = 2
                code, out, err = self.invoke(flags, pr_reads(new))
                self.assertEqual((code, err), (0, ""))
                result = json.loads(out)
                self.assertEqual((result["summary"], result["comparison"]["status"]), ("failed", "first"))
                self.assertEqual(list(Path(history).glob("*.json")), [path])
                stored = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual((stored["identity"], stored["workflow_runs"][0]["run_attempt"]),
                                 (expected, 2))

    def test_deep_history_payload_is_still_only_an_invalid_baseline(self):
        with tempfile.TemporaryDirectory() as history:
            flags = ["example/project", "7", "--history", history]
            self.assertEqual(self.invoke(flags, pr_reads(workflow()))[0], 0)
            path, = Path(history).glob("*.json")
            before = path.read_text(encoding="utf-8")
            path.write_text(before.rstrip()[:-1] + ',"extra":' + too_deep() + "}", encoding="utf-8")
            code, out, err = self.invoke(flags, pr_reads(workflow()))
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["comparison"]["status"], "first")
            self.assertEqual(list(Path(history).glob("*.json")), [path])

    def test_unique_keys_still_produce_recommendation_and_observation(self):
        code, out, err = self.recommend('{"budget":2,"models":[{"model":"Simple","effort":"low",'
                                        '"cost":2,"available":true}]}')
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["model"], "Simple")
        raw = workflow_listing(json.dumps(workflow(conclusion="failure")))
        code, out, err = self.invoke(
            ["example/project", "7"], [(PR, pull_request()), (WORKFLOWS, raw), (PR, pull_request())],
        )
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual((result["summary"], result["head_sha"]), ("failed", HEAD))
