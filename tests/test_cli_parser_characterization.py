"""Pin public CLI routing and linked validation before parser extraction."""

import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from test_branch import push
from test_github import HEAD, pull_request, workflow
from test_next_action import BRANCH_FLAGS, branch_reads
from test_plan_local import run_cli
from test_shared_rate_limit import BRANCH, RULES, Response

ENV = {"COLUMNS": "80", "LINES": "24", "LC_ALL": "C", "LANGUAGE": "C", "NO_COLOR": "1"}
COMMANDS = ("activity", "claim", "dispatch", "draft", "gate", "journal", "plan", "quality", "recommend", "resume")

USAGE = """usage: pc [-h] [--branch BRANCH] [--sha SHA] [--format {json,text,handoff}]
          [--history DIR] [--coverage] [--diagnose] [--next-action] [--wait]
          [--timeout TIMEOUT]
          OWNER/REPO [PR]
"""
HELP = USAGE + """
List GitHub Actions runs for a pull request or branch revision.

positional arguments:
  OWNER/REPO
  PR

<options-heading>
  -h, --help            show this help message and exit
  --branch BRANCH       Branch to check after a push
  --sha SHA             Expected branch HEAD, full commit SHA
  --format {json,text,handoff}
                        Output format (default: json)
  --history DIR         Compare and save observations in this local directory
  --coverage            Check visibility of required checks for a branch
                        revision
  --diagnose            Show failed jobs and steps
  --next-action         Suggest one next action from the sampled CI report
  --wait                Wait for confirmed workflow results
  --timeout TIMEOUT     Wait limit in seconds (default 300)

Use 'recommend --help' to suggest a model from a local policy; 'draft --help'
for an offline draft.
"""
TARGET_ERROR = "Choose either a pull request number or --branch"
SHA_ERROR = "--branch and --sha must be used together"
COVERAGE_ERROR = "--coverage requires --branch and cannot be combined with --wait"
TIMEOUT_ERROR = "--timeout requires --wait and a value from 1 to 86400"


class CliParserCharacterizationTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", ENV)
        env.start()
        self.addCleanup(env.stop)

    def test_root_help_bytes_and_literal_subcommand_help_do_not_access_ci_or_history(self):
        # Keep the application text exact, without tying it to a stdlib's
        # presentation of its generic argument-group title.
        options_title = argparse.ArgumentParser(prog="sample").format_help().split("\n\n")[-1].splitlines()[0]
        with patch("project_controller.github.urlopen", side_effect=AssertionError("unexpected transport")), \
                patch("project_controller.__main__.capture_baseline", side_effect=AssertionError("preflight")):
            expected = HELP.replace("<options-heading>", options_title)
            self.assertEqual(run_cli("--help"), (0, expected, ""))
            for command in COMMANDS:
                with self.subTest(command=command):
                    code, out, err = run_cli(command, "--help")
                    self.assertEqual((code, err), (0, ""))
                    self.assertTrue(out.startswith(f"usage: project_controller {command} "))

    def test_linked_errors_keep_first_error_usage_and_never_access_history_or_network(self):
        cases = (
            (("--sha", HEAD, "--coverage", "--timeout", "0"), TARGET_ERROR),
            (("7", "--branch", "release/one", "--coverage", "--wait", "--timeout", "0"), TARGET_ERROR),
            (("--branch", "release/one", "--coverage", "--wait", "--timeout", "0"), SHA_ERROR),
            (("7", "--sha", HEAD, "--coverage", "--timeout", "0"), SHA_ERROR),
            (("7", "--coverage", "--timeout", "0"), COVERAGE_ERROR),
            ((*BRANCH_FLAGS, "--wait", "--coverage", "--timeout", "0"), COVERAGE_ERROR),
            (("7", "--timeout", "1"), TIMEOUT_ERROR),
            (("7", "--wait", "--timeout", "0"), TIMEOUT_ERROR),
            (("7", "--wait", "--timeout", "86401"), TIMEOUT_ERROR),
        )
        with patch("project_controller.github.urlopen", side_effect=AssertionError("unexpected transport")), \
                patch("project_controller.__main__.capture_baseline", side_effect=AssertionError("preflight")):
            for tail, message in cases:
                with self.subTest(tail=tail):
                    actual = run_cli("example/project", *tail, "--history", "unused")
                    self.assertEqual(actual, (2, "", USAGE + f"pc: error: {message}\n"))

    def test_command_names_are_not_substrings_or_scanned_after_options(self):
        reject = (1, "", "project-controller: Repository must have the form OWNER/REPO.\n")
        with patch("project_controller.github.urlopen", side_effect=AssertionError("unexpected transport")):
            self.assertEqual(run_cli("--", "plan", "7"), reject)
            self.assertEqual(run_cli("--format", "json", "quality", "7"), reject)

        for name in COMMANDS:
            with self.subTest(qualifier=name):
                paths = []

                def urlopen(request, *, timeout, paths=paths):
                    path = urlsplit(request.full_url).path
                    paths.append(path)
                    if path.endswith("/pulls/7"):
                        return Response(pull_request())
                    return Response({"total_count": 1, "workflow_runs": [workflow()]})

                repo = f"example/{name}"
                with patch("project_controller.github.urlopen", urlopen):
                    code, out, err = run_cli("--forma", "json", repo, "7")
                self.assertEqual((code, err, json.loads(out)["repository"]), (0, "", repo))
                self.assertEqual(paths, [f"/repos/{repo}/pulls/7", f"/repos/{repo}/actions/runs",
                                         f"/repos/{repo}/pulls/7"])

    def test_ci_interrupt_stops_first_or_optional_read_with_no_report_or_history_change(self):
        def invoke(script, history, *extra):
            calls = []

            def urlopen(request, *, timeout):
                path = urlsplit(request.full_url).path
                self.assertLess(len(calls), len(script), f"extra endpoint: {path}")
                expected, response = script[len(calls)]
                self.assertEqual(path, expected)
                calls.append(path)
                if response is KeyboardInterrupt:
                    raise KeyboardInterrupt
                return Response(response)

            with patch("project_controller.github.urlopen", urlopen):
                result = run_cli("example/project", *BRANCH_FLAGS, "--history", history, *extra)
            self.assertEqual(calls, [path for path, _ in script])
            return result

        for late in (False, True):
            with self.subTest(late=late), tempfile.TemporaryDirectory() as history:
                self.assertEqual(invoke(branch_reads(push()), history)[0], 0)
                root = Path(history)
                before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
                self.assertTrue(any(path.suffix == ".json" for path in before))
                script = (branch_reads(dict(push(), conclusion="failure")) + [(RULES, KeyboardInterrupt)]
                          if late else [(BRANCH, KeyboardInterrupt)])
                self.assertEqual(invoke(script, history, "--coverage"),
                                 (130, "", "project-controller: interrupted\n"))
                self.assertEqual({path: path.read_bytes() for path in root.rglob("*") if path.is_file()}, before)
