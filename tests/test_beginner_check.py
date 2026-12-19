"""Public URL and beginner result contract; no test contacts GitHub."""

import unittest
from unittest.mock import Mock, call
from urllib.error import URLError

from test_github import HEAD, OTHER_HEAD, pull_request, workflow

from project_controller.beginner_check import CheckView, check
from project_controller.github import GitHubError, GitHubTimeout, RateLimited

REPO = "example/project"
API = f"repos/{REPO}"
BRANCH = "release/one"
BRANCH_API = f"{API}/branches/release%2Fone"


def repository(**overrides):
    return {"full_name": "Example/Project", "private": False, "default_branch": BRANCH, **overrides}, False


def branch(sha=HEAD):
    return {"name": BRANCH, "commit": {"sha": sha}}, False


def runs(*items):
    return {"total_count": len(items), "workflow_runs": list(items)}, False


def push(**kwargs):
    return dict(workflow(**kwargs), event="push", head_branch=BRANCH)


class BeginnerCheckTests(unittest.TestCase):
    def test_invalid_urls_never_touch_the_reader(self):
        for url in (
            "https://evil.example/owner/repo", "http://github.com/example/project",
            "https://github.com:443/example/project", "https://github.com.evil/example/project",
            "https://github.com@evil.example/example/project",
            "https://evil.example@github.com/example/project",
            "https://github.com/example/project?token=SECRET", "https://github.com/example/project#here",
            "https://github.com/example/project\\pull\\7", "https://github.com/example/%2e%2e",
            "https://github.com/example/..", "https://github.com/example/project//",
            "https://github.com/example/project/tree/main", "https://github.com/example/project/issues/7",
            "https://github.com/example/project/pull/0", "https://github.com/example/project/pull/-7",
            "https://github.com/example/project/pull/0007", "https://github.com/example/project/pull/７",
            "https://github.com/exam\nple/project", "//github.com/example/project",
            "https://github.com/example/project/pull/" + "9" * 100,
        ):
            with self.subTest(url=url):
                read = Mock()
                result = check(url, read=read)
                self.assertIsInstance(result, CheckView)
                self.assertEqual(result.title, "Неподходящая ссылка")
                self.assertNotIn("SECRET", repr(result))
                read.assert_not_called()

    def test_repo_preflight_uses_matching_public_metadata_and_current_branch_sha(self):
        read = Mock(side_effect=[repository(), branch(), branch(), runs(push()), branch(), repository()])
        result = check(f"  https://github.com/{REPO}/\n", read=read)
        self.assertEqual(result.title, "Видимые проверки прошли")
        self.assertIn("не подтверждает", result.message)
        self.assertEqual(read.call_args_list, [
            call(API), call(BRANCH_API), call(BRANCH_API),
            call(f"{API}/actions/runs", {"head_sha": HEAD, "event": "push", "per_page": 100,
                                       "branch": BRANCH, "page": 1}),
            call(BRANCH_API), call(API),
        ])
        self.assertIn(HEAD, result.details)

    def test_private_redirected_or_malformed_repository_stops_before_more_calls(self):
        for metadata in (
            repository(private=True), repository(private=0), repository(full_name="another/project"),
            repository(default_branch="../../SECRET"), repository(default_branch="main\nSECRET"),
            repository(default_branch=True), ({"full_name": REPO}, False),
        ):
            with self.subTest(metadata=metadata):
                read = Mock(return_value=metadata)
                result = check(f"https://github.com/{REPO}", read=read)
                self.assertEqual(result.title, "Не удалось проверить")
                self.assertNotIn("SECRET", repr(result))
                read.assert_called_once_with(API)
        read = Mock(return_value=repository(private=True))
        self.assertEqual(check(f"https://github.com/{REPO}/pull/7", read=read).title, "Не удалось проверить")
        read.assert_called_once_with(API)

    def test_pull_request_reuses_bound_runs_and_reports_distinct_statuses(self):
        for items, expected in (
            ([workflow(status="completed", conclusion="failure"), workflow(11, status="queued", conclusion=None)],
             "Есть ошибки в проверках"),
            ([workflow(status="in_progress", conclusion=None)], "Проверки ещё идут"),
            ([], "Запуски проверок не найдены"),
            ([workflow(conclusion="cancelled")], "Результат неясен"),
        ):
            with self.subTest(expected=expected):
                named = [dict(item, name="SECRET from remote") for item in items]
                read = Mock(side_effect=[repository(default_branch=None), (pull_request(), False),
                                         runs(*named), (pull_request(), False)])
                result = check(f"https://github.com/{REPO}/pull/7/", read=read)
                self.assertEqual(result.title, expected)
                self.assertIn("PR №7", result.details)
                self.assertNotIn("SECRET", repr(result))
                self.assertEqual([entry.args[0] for entry in read.call_args_list],
                                 [API, f"{API}/pulls/7", f"{API}/actions/runs", f"{API}/pulls/7"])

    def test_branch_movement_is_not_reported_as_success(self):
        read = Mock(side_effect=[repository(), branch(), branch(), runs(push()), branch(OTHER_HEAD)])
        result = check(f"https://github.com/{REPO}", read=read)
        self.assertEqual(result.title, "Не удалось проверить")
        self.assertNotIn(HEAD, repr(result))
        self.assertNotIn(OTHER_HEAD, repr(result))
        read = Mock(side_effect=[repository(), ({"name": "other", "commit": {"sha": HEAD}}, False)])
        self.assertEqual(check(f"https://github.com/{REPO}", read=read).title, "Не удалось проверить")
        self.assertEqual(read.call_args_list, [call(API), call(BRANCH_API)])

    def test_old_branch_is_not_reported_as_default_after_repository_changes(self):
        for changed in (repository(default_branch="new-main"), repository(private=True)):
            with self.subTest(changed=changed):
                read = Mock(side_effect=[repository(), branch(), branch(), runs(push()), branch(), changed])
                view = check(f"https://github.com/{REPO}", read=read)
                self.assertEqual(view.title, "Не удалось проверить")
                self.assertNotIn(HEAD, repr(view))
                self.assertEqual(read.call_args, call(API))

    def test_distinct_safe_failures_never_echo_exception_or_rate_limit_payload(self):
        transport = GitHubError("SECRET raw network string")
        transport.__cause__ = URLError("SECRET cause")
        for error, title in (
            (RateLimited({"Retry-After": "SECRET"}), "GitHub ограничил запросы"),
            (GitHubTimeout("SECRET raw timeout"), "GitHub не ответил вовремя"),
            (transport, "Не удалось связаться с GitHub"),
            (GitHubError("SECRET raw response"), "Не удалось проверить"),
        ):
            with self.subTest(title=title):
                result = check(f"https://github.com/{REPO}", read=Mock(side_effect=error))
                self.assertEqual(result.title, title)
                self.assertNotIn("SECRET", repr(result))
