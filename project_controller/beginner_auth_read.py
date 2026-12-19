"""Restrict a beginner-screen scope-free GitHub OAuth session to public build evidence."""

import re
from urllib.error import HTTPError
from urllib.parse import quote, unquote
from urllib.request import build_opener

from .beginner_check import _public_repository, check, parse_public_link
from .device_signin import _TOKEN_VALUE, _NoRedirect
from .github import (
    GitHubError,
    RateLimited,
    SignInExpired,
    _read_github_api,
    _valid_literal_branch_ref,
)


class AuthenticatedReads:
    """One check, confined to its selected repository and read-only routes."""

    def __init__(self, repository, token):
        target = parse_public_link(f"https://github.com/{repository}")
        if (target is None or target["repository"] != repository
                or not isinstance(token, str) or not _TOKEN_VALUE.fullmatch(token)):
            raise GitHubError("Invalid GitHub check target or session.")
        self._repository = repository
        self._base = f"repos/{repository}"
        self._public = False
        self._token = token
        self._opener = build_opener(_NoRedirect())

    def _read(self, path, query=None):
        try:
            return _read_github_api(path, query, token=self._token, opener=self._opener.open, timeout=15)
        except RateLimited:
            raise
        except GitHubError as error:
            cause = error.__cause__
            if isinstance(cause, HTTPError) and cause.code == 401:
                raise SignInExpired("GitHub sign-in expired or was revoked.") from None
            raise

    def __call__(self, path, query=None):
        if path == self._base and query is None:
            self._public = False
            metadata = _public_repository(self._repository, self._read)
            self._public = True
            return metadata, False
        if self._public and path.startswith(self._base + "/"):
            suffix = path[len(self._base) + 1:]
            if suffix == "actions/runs":
                return self._read(path, query)
            if query is None and (_is_branch(suffix) or re.fullmatch(r"pulls/[1-9][0-9]{0,18}", suffix)):
                return self._read(path)
        raise GitHubError("GitHub sign-in is restricted to public build evidence.")


def _is_branch(path):
    if not path.startswith("branches/"):
        return False
    encoded = path.removeprefix("branches/")
    decoded = unquote(encoded)
    return quote(decoded, safe="") == encoded and _valid_literal_branch_ref(decoded)


def authenticated_check(url, token):
    target = parse_public_link(url)
    if target is None:
        return check(url)  # Invalid input returns locally, without a network request.
    return check(url, read=AuthenticatedReads(target["repository"], token))
