import io
import unittest
from unittest.mock import patch

from project_controller.github import GitHubError, read_public_github


class JsonDecoderEvidenceTests(unittest.TestCase):
    def test_http_rejects_repeated_members_even_when_values_match(self):
        body = rb'{"record":{"fixtureName":1,"fixture\u004eame":1}}'
        response = io.BytesIO(body)
        response.headers = {}
        with (
            patch("project_controller.github.urlopen", return_value=response),
            self.assertRaisesRegex(GitHubError, "Invalid JSON") as error,
        ):
            read_public_github("repos/example/project")
        self.assertNotIn("fixtureName", str(error.exception))
