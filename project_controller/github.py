"""Read workflow runs tied to an open pull request's current head."""

import json
import re
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class GitHubError(Exception):
    """The requested GitHub data could not be verified."""


def read_public_github(path, query=None):
    url = f"https://api.github.com/{path}"
    if query:
        url += "?" + urlencode(query)
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "project-controller",
    })
    try:
        with urlopen(request, timeout=15) as response:
            has_next = 'rel="next"' in response.headers.get("Link", "")
            return json.load(response), has_next
    except (URLError, TimeoutError, ValueError) as error:
        raise GitHubError(f"GitHub request failed for {path}: {error}") from error


def pull_request_status(repository, number, read=read_public_github):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repository):
        raise GitHubError("Repository must have the form OWNER/REPO.")
    if number < 1:
        raise GitHubError("Pull request number must be positive.")

    pull_path = f"repos/{repository}/pulls/{number}"
    pull, _ = read(pull_path)
    if pull["state"] != "open":
        raise GitHubError("Pull request is not open.")
    head = pull["head"]["sha"]
    runs = list_workflow_runs(repository, head, read)

    current, _ = read(pull_path)
    if current["state"] != "open" or current["head"]["sha"] != head:
        raise GitHubError("Pull request changed during the check. Run the command again.")

    linked = [
        {"name": run["name"], "status": run["status"],
         "conclusion": run["conclusion"], "url": run["html_url"]}
        for run in sorted(runs.values(), key=lambda run: run["id"], reverse=True)
        if run["head_sha"] == head and run["event"] == "pull_request"
        and any(link["number"] == number and link["head"]["sha"] == head
                for link in run["pull_requests"])
    ]
    return {"repository": repository, "pull_request": number,
            "head_sha": head, "workflow_runs": linked}


def list_workflow_runs(repository, head, read):
    path = f"repos/{repository}/actions/runs"
    runs = {}
    total = None
    # GitHub caps filtered workflow listings at 1,000 results.
    for page in range(1, 11):
        data, has_next = read(path, {
            "head_sha": head, "event": "pull_request", "per_page": 100, "page": page,
        })
        if total is None:
            total = data["total_count"]
        if data["total_count"] != total:
            break
        for run in data["workflow_runs"]:
            runs[run["id"]] = run
        if not has_next:
            if len(runs) == total:
                return runs
            break
    raise GitHubError("GitHub workflow listing is incomplete. Run the command again.")
