"""Command line entry point for Project Controller."""

import argparse
import json
import sys
from pathlib import Path

from .diagnostics import diagnose_failures
from .github import GitHubError, branch_status, pull_request_status
from .history import compare_and_save
from .summary import summarize_runs
from .text_output import format_text
from .wait import wait_for_branch, wait_for_runs


def main():
    parser = argparse.ArgumentParser(description="List GitHub Actions runs for a pull request or branch revision.")
    parser.add_argument("repository", metavar="OWNER/REPO")
    parser.add_argument("pull_request", type=int, metavar="PR", nargs="?")
    parser.add_argument("--branch", help="Branch to check after a push")
    parser.add_argument("--sha", help="Expected branch HEAD, full commit SHA")
    parser.add_argument("--format", choices=("json", "text"), default="json",
                        help="Output format (default: json)")
    parser.add_argument("--history", type=Path, metavar="DIR",
                        help="Compare and save observations in this local directory")
    parser.add_argument("--diagnose", action="store_true", help="Show failed jobs and steps")
    parser.add_argument("--wait", action="store_true", help="Wait for confirmed workflow results")
    parser.add_argument("--timeout", type=int, help="Wait limit in seconds (default 300)")
    args = parser.parse_args()
    if (args.pull_request is None) == (args.branch is None):
        parser.error("Choose either a pull request number or --branch")
    if (args.sha is None) != (args.branch is None):
        parser.error("--branch and --sha must be used together")
    if args.timeout is not None and (not args.wait or not 1 <= args.timeout <= 86400):
        parser.error("--timeout requires --wait and a value from 1 to 86400")
    try:
        if args.branch is not None:
            if args.wait:
                result = wait_for_branch(args.repository, args.branch, args.sha, args.timeout or 300)
            else:
                result = branch_status(args.repository, args.branch, expected_head=args.sha)
        elif args.wait:
            result = wait_for_runs(args.repository, args.pull_request, args.timeout or 300)
        else:
            result = pull_request_status(args.repository, args.pull_request)
        result["summary"] = summarize_runs(result["workflow_runs"])
        if args.diagnose and result.get("wait_reason", "completed") == "completed":
            result["diagnostics"] = diagnose_failures(result)
        if args.history is not None:
            result["comparison"] = compare_and_save(args.history, result)
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    except GitHubError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    if args.format == "text":
        print(format_text(result))
    else:
        print(json.dumps(result, indent=2))
    return 0 if result.get("wait_reason", "completed") == "completed" else 3


if __name__ == "__main__":
    raise SystemExit(main())
