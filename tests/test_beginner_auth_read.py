import unittest
from email.message import Message
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from project_controller.beginner_auth_read import AuthenticatedReads, SignInExpired
from project_controller.github import GitHubError, RateLimited

TOKEN = "gho_" + "Z" * 36
REPO = "repos/owner/repo"


class AuthenticatedReadsTests(unittest.TestCase):
    def setUp(self):
        opener_patch = patch("project_controller.beginner_auth_read.build_opener")
        self.addCleanup(opener_patch.stop)
        self.opener = opener_patch.start().return_value
        self.response = MagicMock()
        self.response.headers = Message()
        self.response.read.return_value = b'{"full_name":"owner/repo","private":false}'
        self.opener.open.return_value.__enter__.return_value = self.response
        self.read = AuthenticatedReads("owner/repo", TOKEN)

    def test_only_exact_target_gets_the_bearer_header(self):
        for path in ("repos/other/repo", REPO + "/../anything", REPO + "/branches/main?query=x",
                     REPO + "/actions/runs/9/logs", REPO + "/branches/%2e%2e"):
            with self.subTest(path=path), self.assertRaises(GitHubError):
                self.read(path)
            self.opener.open.assert_not_called()
        self.read(REPO)
        request = self.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.github.com/repos/owner/repo")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + TOKEN)

    def test_checks_cannot_start_without_public_metadata(self):
        with self.assertRaises(GitHubError):
            self.read(REPO + "/actions/runs")
        self.opener.open.assert_not_called()
        self.response.read.return_value = b'{"full_name":"owner/repo","private":true}'
        with self.assertRaises(GitHubError):
            self.read(REPO)
        with self.assertRaises(GitHubError):
            self.read(REPO + "/actions/runs")
        self.assertEqual(self.opener.open.call_count, 1)

    def test_public_branch_and_workflow_reads(self):
        self.read(REPO)
        self.read(REPO + "/branches/releases%2Fstable")
        self.read(REPO + "/actions/runs", {"page": 2})
        self.assertEqual(self.opener.open.call_args.args[0].full_url,
                         "https://api.github.com/repos/owner/repo/actions/runs?page=2")

    def test_unauthorized_token_does_not_fall_back_to_anonymous_reads(self):
        self.opener.open.side_effect = HTTPError("https://api.github.com/" + REPO, 401, "", {}, None)
        with self.assertRaises(SignInExpired):
            self.read(REPO)
        self.assertEqual(self.opener.open.call_count, 1)

    def test_secondary_rate_limit_is_not_treated_as_an_expired_sign_in(self):
        self.opener.open.side_effect = HTTPError(
            "https://api.github.com/" + REPO, 403, "", {"Retry-After": "30"}, None)
        with self.assertRaises(RateLimited):
            self.read(REPO)


class AuthenticatedCheckTests(unittest.TestCase):
    def test_expired_login_is_visible_and_requests_reconnection(self):
        from project_controller.beginner_auth_read import authenticated_check

        with patch("project_controller.beginner_auth_read.build_opener") as make:
            make.return_value.open.side_effect = HTTPError("https://api.github.com/" + REPO, 401, "", {}, None)
            view = authenticated_check("https://github.com/owner/repo", TOKEN)
            self.assertTrue(view.reconnect)
            self.assertIn("Войдите", view.message)
            make.return_value.open.assert_called_once()

    def test_bad_link_does_not_make_an_authentication_request(self):
        from project_controller.beginner_auth_read import authenticated_check

        with patch("project_controller.beginner_auth_read.build_opener") as make:
            view = authenticated_check("https://example.com/owner/repo", TOKEN)
            self.assertEqual(view.title, "Неподходящая ссылка")
            make.assert_not_called()
