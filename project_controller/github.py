"""Read workflow runs tied to an open pull request's current head."""

import re
from email.message import Message
from http.client import HTTPException
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .json_input import unambiguous_loads

_INVALID_RUN_EVENT = "Invalid GitHub response for workflow run event."
# Per returned HTTP body, not the number of pages or rows. A typical 100-row
# check-runs page with two near-64 KiB output fields per row fits within this
# ceiling; larger legitimate pages are possible and must fail closed.
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_RESPONSE_CHUNK_BYTES = 64 * 1024
_BODY_LENGTH_INVALID = "GitHub response body length could not be verified."


class GitHubError(Exception):
    """The requested GitHub data could not be verified."""


class GitHubTimeout(GitHubError):
    """A single transport operation timed out, not necessarily the overall wait."""


class GitHubBodyError(GitHubError):
    """The returned HTTP body could not be confirmed as complete."""


class GitHubBodyTooLarge(GitHubBodyError):
    """The returned HTTP body exceeded the local resource limit."""


class SignInExpired(GitHubError):
    """User must reconnect explicitly; never retry anonymously."""


class RateLimited(GitHubError):
    def __init__(self, headers, *, skipped=False):
        super().__init__(
            "Skipped GitHub request after rate limit." if skipped
            else "GitHub rate limit reached. Try again later.")
        self.retry_after = headers.get("Retry-After")
        self.reset = headers.get("X-RateLimit-Reset")


class StopReadsAfterRateLimit:
    """Share one optional-read limit across all sections of a CLI report."""

    def __init__(self, read):
        self._read = read
        self.limited = False

    @classmethod
    def wrap(cls, read):
        return read if isinstance(read, cls) else cls(read)

    def __call__(self, path, query=None):
        if self.limited:
            raise RateLimited({}, skipped=True)
        try:
            return self._read(path, query)
        except RateLimited:
            self.limited = True
            raise


# RFC 8288 §3: delimiters inside <targets> and quoted parameters are data.
_URI_CHAR = r"(?:[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=-]|%[0-9a-fA-F]{2})"
_TARGET = re.compile(rf"<{_URI_CHAR}*>[ \t]*")
_TOKEN = r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+"
_QUOTED = r'"(?:[^"\\\x00-\x08\x0a-\x1f\x7f]|\\[\t\x20-\x7e\x80-\xff])*"'
_PARAM = re.compile(rf";[ \t]*({_TOKEN})[ \t]*(?:=[ \t]*({_TOKEN}|{_QUOTED}))?[ \t]*")
_RELATION = re.compile(rf"[A-Za-z][A-Za-z0-9.-]*|[A-Za-z][A-Za-z0-9.+-]*:{_URI_CHAR}*")
_LIST_SPACE = re.compile(r"[ \t,]*")


_LINK_INVALID = "Invalid GitHub pagination Link header."


def _link_parameters(field: str, pos: int) -> tuple[int, list[str], str | None]:
    relations = None
    anchor = None
    while param := _PARAM.match(field, pos):
        name, value = param.groups()
        pos = param.end()
        name = name.lower()
        if name not in ("rel", "anchor"):
            continue
        if value is None:
            raise GitHubError(_LINK_INVALID)
        if value.startswith('"'):
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        if name == "anchor":
            # Its context is not necessarily the page being read (§3.2).
            if anchor is not None or not re.fullmatch(rf"{_URI_CHAR}*", value):
                raise GitHubError(_LINK_INVALID)
            anchor = value
        else:
            if relations is not None:
                raise GitHubError(_LINK_INVALID)
            relations = re.split(" +", value)
            if not all(_RELATION.fullmatch(rel) for rel in relations):
                raise GitHubError(_LINK_INVALID)
    if relations is None or (pos < len(field) and field[pos] != ","):
        raise GitHubError(_LINK_INVALID)
    return pos, relations, anchor


def _next_page_in_link(field: str, current_url: str) -> tuple[bool, bool]:
    """Return whether this field confirms a next page or has unresolved context."""
    has_next = False
    unresolved_next = False
    pos = 0
    while True:
        # HTTP lists can contain empty members, including at the ends.
        space = _LIST_SPACE.match(field, pos)
        if space is None:
            raise GitHubError(_LINK_INVALID)
        pos = space.end()
        if pos == len(field):
            return has_next, unresolved_next
        target = _TARGET.match(field, pos)
        if not target:
            raise GitHubError(_LINK_INVALID)
        pos, relations, anchor = _link_parameters(field, target.end())
        if any(rel.lower() == "next" for rel in relations):
            # An empty reference or a literal match identifies the current context.
            if anchor in (None, "", current_url):
                has_next = True
            else:
                unresolved_next = True


def read_public_github(path, query=None, *, timeout=15):
    return read_api_json(path, query, opener=urlopen, timeout=timeout)


class GitHubRead(Protocol):
    def __call__(self, path: str, query: dict | None = None) -> tuple[object, bool]: ...


def _declared_body_length(headers) -> str | None:
    lengths = [value for name, value in headers.items() if name.lower() == "content-length"]
    if not lengths:
        return None
    # Reject ambiguous framing, even repeated identical length fields.
    if len(lengths) != 1 or any(name.lower() == "transfer-encoding" for name, _ in headers.items()):
        raise GitHubBodyError(_BODY_LENGTH_INVALID)
    if not isinstance(lengths[0], str):
        raise GitHubBodyError(_BODY_LENGTH_INVALID)
    digits = lengths[0].strip(" \t")
    if not digits.isascii() or not digits.isdecimal():
        raise GitHubBodyError(_BODY_LENGTH_INVALID)
    # Compare canonical decimal text at EOF, without allocating from the
    # declaration or converting unbounded header digits to an integer.
    return digits.lstrip("0") or "0"


def _read_response_body(response) -> bytearray:
    declared = _declared_body_length(response.headers)
    body = bytearray()
    while True:
        size = min(_RESPONSE_CHUNK_BYTES, _MAX_RESPONSE_BYTES + 1 - len(body))
        chunk = response.read(size)
        if not isinstance(chunk, bytes):
            raise GitHubBodyError("Invalid GitHub response body.")
        if not chunk:
            if declared is not None and declared != str(len(body)):
                raise GitHubBodyError(_BODY_LENGTH_INVALID)
            return body
        if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
            raise GitHubBodyTooLarge(
                f"GitHub response body exceeds the supported size limit of {_MAX_RESPONSE_BYTES} bytes.")
        if len(chunk) > size:
            raise GitHubBodyError(_BODY_LENGTH_INVALID)
        body.extend(chunk)


def read_api_json(path: str, query: dict | None, *, opener, timeout: float,
                  token: str | None = None) -> tuple[object, bool]:
    """Decode one GitHub API response; authenticated callers must bind routes and disable redirects."""
    url = f"https://api.github.com/{path}"
    if query:
        url += "?" + urlencode(query)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "project-controller",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers)
    try:
        with opener(request, timeout=timeout) as response:
            has_next = False
            unresolved_next = False
            for name, value in response.headers.items():  # Includes repeated HTTP fields.
                if name.lower() == "link":
                    field_next, field_unresolved = _next_page_in_link(value, request.full_url)
                    has_next |= field_next
                    unresolved_next |= field_unresolved
            if unresolved_next and not has_next:
                raise GitHubError("GitHub pagination Link context could not be verified.")
            return unambiguous_loads(_read_response_body(response)), has_next
    except HTTPError as error:
        response_headers: Message[str, str] | dict[str, str] = error.headers or {}
        if error.code == 429 or (error.code == 403 and (
            response_headers.get("X-RateLimit-Remaining") == "0" or response_headers.get("Retry-After")
        )):
            raise RateLimited(response_headers) from error
        raise GitHubError(f"GitHub request failed (HTTP {error.code}).") from error
    except (OSError, HTTPException) as error:
        # urllib can wrap a connection timeout but expose a body-read timeout directly.
        cause = error.reason if isinstance(error, URLError) else error
        error_type = GitHubTimeout if isinstance(cause, TimeoutError) else GitHubError
        raise error_type("GitHub network request failed. Try again.") from error
    except ValueError as error:
        raise GitHubError("Invalid JSON in GitHub response.") from error


def head_sha(record):
    head = record.get("head") if isinstance(record, dict) else None
    sha = head.get("sha") if isinstance(head, dict) else None
    if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
        return sha
    return None


def read_pull_request(path, read, *, expected_number):
    data, _ = read(path)
    sha = head_sha(data)
    if sha is None or data.get("state") not in ("open", "closed"):
        raise GitHubError("Invalid GitHub response for pull request.")
    if "number" in data:
        number = data["number"]
        if not positive_integer(number) or number != expected_number:
            raise GitHubError("Invalid GitHub response for pull request.")
    return data["state"], sha


def positive_integer(value):
    return type(value) is int and value > 0


def valid_workflow_run(run):
    if not isinstance(run, dict) or not positive_integer(run.get("id")):
        return False
    if not all(isinstance(run.get(key), str) and run[key]
               for key in ("name", "status", "event", "head_sha", "html_url")):
        return False
    if re.fullmatch(r"[0-9a-f]{40}", run["head_sha"]) is None:
        return False
    if "conclusion" not in run or (
        run["conclusion"] is not None and not isinstance(run["conclusion"], str)
    ):
        return False
    if run.get("run_attempt") is not None and not positive_integer(run["run_attempt"]):
        return False
    links = run.get("pull_requests")
    return isinstance(links, list) and all(
        head_sha(link) is not None and positive_integer(link.get("number"))
        for link in links
    )


def pull_request_status(repository, number, read=read_public_github, *, expected_head=None):
    validate_repository(repository)
    if number < 1:
        raise GitHubError("Pull request number must be positive.")

    pull_path = f"repos/{repository}/pulls/{number}"
    state, head = read_pull_request(pull_path, read, expected_number=number)
    if state != "open":
        raise GitHubError("Pull request is not open.")
    if expected_head is not None and head != expected_head:
        raise GitHubError("Pull request changed during the wait.")
    runs = list_workflow_runs(repository, head, read)

    current_state, current_head = read_pull_request(pull_path, read, expected_number=number)
    if current_state != "open" or current_head != head:
        raise GitHubError("Pull request changed during the check. Run the command again.")

    linked, ambiguous = _classify_pr_runs(runs, number, head)
    report = {"repository": repository, "pull_request": number,
              "head_sha": head, "workflow_runs": linked}
    if ambiguous:
        report["pr_link_uncertainty"] = {"ambiguous_runs": ambiguous}
    return report


def _classify_pr_runs(runs, number, head):
    linked = []
    ambiguous = 0
    for run in sorted(runs.values(), key=lambda run: run["id"], reverse=True):
        if run["head_sha"] != head:
            continue
        event = run["event"]
        if event != "pull_request" and not event.isspace():
            continue
        links = run["pull_requests"]
        target_links = [link for link in links if link["number"] == number]
        if event != "pull_request":
            if any(link["head"]["sha"] == head for link in target_links):
                raise GitHubError(_INVALID_RUN_EVENT)
            continue
        if not links or any(link["head"]["sha"] != head for link in target_links):
            ambiguous += 1
        elif target_links:
            linked.append(workflow_report(run))
    return linked, ambiguous


def validate_repository(repository):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repository):
        raise GitHubError("Repository must have the form OWNER/REPO.")


def workflow_report(run):
    return {"name": run["name"], "status": run["status"],
            "conclusion": run["conclusion"], "url": run["html_url"],
            "id": run["id"], "run_attempt": run.get("run_attempt")}


def is_literal_branch_ref(name: str) -> bool:
    """Check the syntax of refs/heads/<name>, without Git's shorthand expansion."""
    if (name.endswith(".") or ".." in name or "@{" in name
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", name)):
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock")
               for part in name.split("/"))


def branch_status(repository, branch, read=read_public_github, *, expected_head):
    validate_repository(repository)
    if any(part in ("", ".", "..") for part in branch.split("/")):
        raise GitHubError("Invalid branch name.")
    if not re.fullmatch(r"[0-9a-fA-F]{40}", expected_head):
        raise GitHubError("Expected SHA must contain 40 hexadecimal digits.")
    expected_head = expected_head.lower()
    branch_path = f"repos/{repository}/branches/{quote(branch, safe='')}"
    require_branch_head(branch_path, branch, expected_head, read)
    runs = list_workflow_runs(repository, expected_head, read, branch=branch)
    linked = []
    for run in sorted(runs.values(), key=lambda run: run["id"], reverse=True):
        if run["head_sha"] != expected_head:
            continue
        event = run["event"]
        if event != "push" and not event.isspace():
            continue
        run_branch = run.get("head_branch")
        # Only an explicit null or a valid foreign branch proves non-membership.
        if run_branch is None and "head_branch" in run:
            continue
        literal_branch = isinstance(run_branch, str) and is_literal_branch_ref(run_branch)
        if literal_branch and run_branch != branch:
            continue
        if event != "push":
            raise GitHubError(_INVALID_RUN_EVENT)
        if not literal_branch:
            raise GitHubError("Invalid GitHub response for workflow run head_branch.")
        linked.append(workflow_report(run))
    require_branch_head(branch_path, branch, expected_head, read)
    return {"repository": repository, "branch": branch,
            "head_sha": expected_head, "workflow_runs": linked}


def require_branch_head(path, branch, expected, read):
    data, _ = read(path)
    commit = data.get("commit") if isinstance(data, dict) else None
    actual = commit.get("sha") if isinstance(commit, dict) else None
    if (not isinstance(actual, str) or not re.fullmatch(r"[0-9a-f]{40}", actual)
            or data.get("name") != branch):
        raise GitHubError("Invalid GitHub response for branch.")
    if actual != expected:
        raise GitHubError(f"Branch HEAD differs. Expected {expected}, found {actual}.")


def _collect_workflow_page(rows: list, runs: dict[int, dict[str, object]]) -> None:
    for run in rows:
        if not valid_workflow_run(run):
            raise GitHubError("Invalid GitHub response for workflow run.")
        previous = runs.setdefault(run["id"], run)
        if previous != run:
            raise GitHubError("GitHub workflow listing is incomplete. Run the command again.")


def list_workflow_runs(repository, head, read, *, branch=None):
    path = f"repos/{repository}/actions/runs"
    query = {"head_sha": head, "event": "pull_request", "per_page": 100}
    if branch is not None:
        query.update(event="push", branch=branch)
    runs: dict[int, dict[str, object]] = {}
    total = None
    raw_count = 0
    for page in range(1, 11):
        data, has_next = read(path, {**query, "page": page})
        if (not isinstance(data, dict) or type(data.get("total_count")) is not int
                or data["total_count"] < 0 or not isinstance(data.get("workflow_runs"), list)):
            raise GitHubError("Invalid GitHub response for workflow listing.")
        if total is None:
            total = data["total_count"]
        if data["total_count"] != total:
            break
        page_runs = data["workflow_runs"]
        raw_count += len(page_runs)
        # Enforce the filtered-listing cap before deduplication or scope checks.
        if total > 1000 or raw_count > 1000:
            raise GitHubError("GitHub workflow listing exceeds the supported limit of 1,000 runs.")
        _collect_workflow_page(page_runs, runs)
        if not has_next:
            if len(runs) == total:
                return runs
            break
    raise GitHubError("GitHub workflow listing is incomplete. Run the command again.")
