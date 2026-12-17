"""Command line entry point for Project Controller."""

import argparse
import json
import sys

from .github import GitHubError, pull_request_status


def main():
    parser = argparse.ArgumentParser(description="List GitHub Actions runs for an open pull request.")
    parser.add_argument("repository", metavar="OWNER/REPO")
    parser.add_argument("pull_request", type=int, metavar="PR")
    args = parser.parse_args()
    try:
        result = pull_request_status(args.repository, args.pull_request)
    except (GitHubError, KeyError, TypeError) as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
