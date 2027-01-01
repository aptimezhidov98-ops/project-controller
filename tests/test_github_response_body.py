"""One real decoder for public/authenticated HTTP responses, using only local streams."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from http.client import HTTPResponse, IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_branch import branch, push
from test_coverage import check as check_run
from test_coverage import rules
from test_github import HEAD, OTHER_HEAD, pull_request, workflow
from test_shared_rate_limit import (
    BRANCH,
    CHECKS,
    JOBS,
    PROTECTION,
    REPO,
    RULES,
    STATUS,
    WORKFLOWS,
)

from project_controller import github
from project_controller.__main__ import main
from project_controller.beginner_auth_read import (
    AuthenticatedReads,
    authenticated_check,
)
from project_controller.beginner_check import check
from project_controller.github import GitHubError, GitHubTimeout, read_public_github
from project_controller.wait import InterruptedWait, wait_for_runs

_LIMIT = 16 * 1024 * 1024
_CHUNK = 64 * 1024
_SMALL = 2048
_PULL = f"{REPO}/pulls/7"
_TOKEN = "gho_" + "Z" * 36
_PUBLIC = {"full_name": "example/project", "private": False}


def document(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class Stream(io.BytesIO):
    def __init__(self, value, *, headers=(), short=None, fail=None):
        data = value if isinstance(value, bytes) else document(value)
        super().__init__(data)
        self.headers = Message()
        for name, header in headers:
            self.headers[name] = header
        self.short = short
        self.fail = fail
        self.requests = []
        self.received = 0

    def read(self, size=-1):
        self.requests.append(size)
        if self.fail is not None and self.received:
            raise self.fail
        if self.short is not None:
            size = self.short if size < 0 else min(size, self.short)
        data = super().read(size)
        self.received += len(data)
        return data


def padded(value, size):
    body = document(value)
    assert len(body) <= size
    return body + b" " * (size - len(body))


def listing(*rows, total=None):
    return {"total_count": len(rows) if total is None else total, "workflow_runs": list(rows)}


class GitHubResponseBodyTests(unittest.TestCase):
    def read(self, response, *, authenticated=False):
        if authenticated:
            with patch("project_controller.beginner_auth_read.build_opener") as build:
                build.return_value.open.return_value = response
                reader = AuthenticatedReads("example/project", _TOKEN)
                result = reader("repos/example/project")
                build.return_value.open.assert_called_once()
                return result
        with patch("project_controller.github.urlopen", return_value=response):
            return read_public_github("repos/example/project")

    def test_exact_limit_and_first_extra_byte_for_both_real_read_paths(self):
        for authenticated in (False, True):
            with self.subTest(authenticated=authenticated, size="exact"):
                response = Stream(padded(_PUBLIC, _LIMIT))
                with patch.object(github, "unambiguous_loads", wraps=github.unambiguous_loads) as decode:
                    self.assertEqual(self.read(response, authenticated=authenticated), (_PUBLIC, False))
                    decode.assert_called_once()
                self.assertEqual(response.received, _LIMIT)
                self.assertEqual(response.requests[-1], 1)
                self.assertTrue(all(0 < size <= _CHUNK for size in response.requests))
                self.assertTrue(response.closed)
            with self.subTest(authenticated=authenticated, size="extra"):
                # The otherwise valid JSON has one excess whitespace byte.
                response = Stream(padded(_PUBLIC, _LIMIT + 1))
                with (patch.object(github, "unambiguous_loads", wraps=github.unambiguous_loads) as decode,
                      self.assertRaisesRegex(GitHubError, "response body.*limit")):
                    self.read(response, authenticated=authenticated)
                decode.assert_not_called()
                self.assertEqual(response.received, _LIMIT + 1)
                self.assertEqual(response.requests[-1], 1)
                self.assertTrue(all(0 < size <= _CHUNK for size in response.requests))
                self.assertTrue(response.closed)

    def test_short_reads_and_valid_or_missing_length_keep_unicode_and_link(self):
        value = {"text": "Привет 🌿"}
        size = len(document(value))
        for framing in ((), (("Content-Length", f"000{size}"),), (("Transfer-Encoding", "chunked"),)):
            with self.subTest(framing=framing):
                response = Stream(value, short=3, headers=(*framing, ("Link", "<page2>; rel=next")))
                self.assertEqual(self.read(response), (value, True))
                self.assertEqual(response.received, size)
                self.assertGreater(len(response.requests), 2)
                self.assertTrue(response.closed)

    def test_unverified_content_length_never_confirms_even_valid_json(self):
        value = {"valid": True}
        size = len(document(value))
        cases = (
            (("Content-Length", str(size - 1)),),
            (("Content-Length", str(size + 1)),),
            (("Content-Length", "-1"),),
            (("Content-Length", "bad"),),
            (("Content-Length", "9" * 5000),),
            (("Content-Length", f"{size}, {size}"),),
            (("Content-Length", str(size)), ("Content-Length", str(size))),
            (("Content-Length", str(size)), ("Content-Length", str(size + 1))),
            (("Transfer-Encoding", "chunked"), ("Content-Length", str(size))),
        )
        for headers in cases:
            with self.subTest(length_fields=len(headers), first_value=headers[0][1][:10]):
                response = Stream(value, headers=headers)
                with (patch.object(github, "unambiguous_loads", wraps=github.unambiguous_loads) as decode,
                      self.assertRaisesRegex(GitHubError, "response body length")):
                    self.read(response)
                decode.assert_not_called()
                self.assertTrue(response.closed)

    def test_declared_small_length_cannot_hide_actual_excess_or_make_it_read_the_rest(self):
        response = Stream(padded({}, _SMALL + 400), headers=(("Content-Length", "2"),), short=29)
        with (patch.object(github, "_MAX_RESPONSE_BYTES", _SMALL, create=True),
              patch.object(github, "unambiguous_loads", wraps=github.unambiguous_loads) as decode,
              self.assertRaisesRegex(GitHubError, "response body.*limit")):
            self.read(response)
        decode.assert_not_called()
        self.assertEqual(response.received, _SMALL + 1)
        self.assertTrue(response.closed)

    def test_stdlib_framed_response_truncated_after_valid_json_is_not_complete(self):
        # Exercise HTTPResponse.read(amt) on a local socket double: truncation
        # can end the bounded reads without raising IncompleteRead.
        class Socket:
            def __init__(self, data):
                self.data = data

            def makefile(self, *args, **kwargs):
                return io.BytesIO(self.data)

        for header, body, valid in (
            (b"Content-Length: 2", b"{}", True),
            (b"Content-Length: 10", b"{}", False),
            (b"Transfer-Encoding: chunked", b"2\r\n{}\r\n0\r\n\r\n", True),
        ):
            with self.subTest(header=header):
                response = HTTPResponse(Socket(b"HTTP/1.1 200 OK\r\n" + header + b"\r\n\r\n" + body))
                response.begin()
                if valid:
                    self.assertEqual(self.read(response), ({}, False))
                else:
                    with self.assertRaises(GitHubError):
                        self.read(response)

    def test_timeout_and_interrupted_read_after_prefix_preserve_existing_transport_types(self):
        for error, expected in ((TimeoutError("PRIVATE"), GitHubTimeout),
                                (IncompleteRead(b"PRIVATE"), GitHubError)):
            with self.subTest(error=type(error)):
                response = Stream({"valid": True}, short=3, fail=error)
                with (patch.object(github, "unambiguous_loads", wraps=github.unambiguous_loads) as decode,
                      self.assertRaises(expected) as caught):
                    self.read(response)
                self.assertIs(type(caught.exception), expected)
                self.assertIs(caught.exception.__cause__, error)
                self.assertNotIn("PRIVATE", str(caught.exception))
                decode.assert_not_called()
                self.assertTrue(response.closed)

    def test_hundred_long_check_run_outputs_fit_representative_page(self):
        # Full-size page with two near-64KiB UTF-8 output fields per row.
        summary = "s" * 65535
        text = "t" * 64000 + "я" * 1535
        rows = [dict(check_run("Tests", 23, i), output={"title": "Fixture", "summary": summary, "text": text})
                for i in range(1, 101)]
        body = document({"total_count": 100, "check_runs": rows})
        self.assertGreater(len(body), 12 * 1024 * 1024)
        self.assertLess(len(body), _LIMIT)
        response = Stream(body, headers=(("Content-Length", str(len(body))),))
        result, more = self.read(response)
        self.assertFalse(more)
        self.assertEqual(result["total_count"], 100)
        self.assertEqual(result["check_runs"], rows)
        self.assertTrue(all(0 < size <= _CHUNK for size in response.requests))

    def test_beginner_checks_explain_size_limit_without_showing_prefix_as_no_runs(self):
        for authenticated in (False, True):
            with self.subTest(authenticated=authenticated):
                response = Stream(padded(_PUBLIC, _SMALL + 1))
                with patch.object(github, "_MAX_RESPONSE_BYTES", _SMALL, create=True):
                    if authenticated:
                        with patch("project_controller.beginner_auth_read.build_opener") as build:
                            build.return_value.open.return_value = response
                            view = authenticated_check("https://github.com/example/project", _TOKEN)
                            build.return_value.open.assert_called_once()
                    else:
                        with patch("project_controller.github.urlopen", return_value=response) as opener:
                            view = check("https://github.com/example/project")
                            opener.assert_called_once()
                self.assertEqual(view.title, "Ответ GitHub слишком большой")
                self.assertIn("неизвестен", view.details)
                self.assertFalse(view.reconnect)


class ResponseEvidenceTests(unittest.TestCase):
    def cli(self, script, flags, *, retained=None):
        calls = []
        now = 0

        def urlopen(request, *, timeout):
            url = urlsplit(request.full_url)
            self.assertLess(len(calls), len(script))
            path, page, response = script[len(calls)]
            self.assertEqual((url.path, parse_qs(url.query).get("page")), (path, [str(page)] if page else None))
            calls.append(url.path)
            return response

        def sleep(seconds):
            nonlocal now
            now += seconds

        def wait(repository, number, timeout):
            try:
                return wait_for_runs(repository, number, timeout, clock=lambda: now, sleep=sleep)
            except InterruptedWait as error:
                if retained is not None:
                    retained.append(error.report)
                raise

        with (patch("sys.argv", ["pc", "example/project", *flags]),
              patch.object(github, "_MAX_RESPONSE_BYTES", _SMALL, create=True),
              patch("project_controller.github.urlopen", urlopen),
              patch("project_controller.__main__.wait_for_runs", wait),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            code = main()
        self.assertEqual(len(calls), len(script))
        return code, out.getvalue(), err.getvalue()

    def test_multipage_complete_and_changed_head_after_final_page(self):
        for head in (HEAD, OTHER_HEAD):
            with self.subTest(head=head):
                script = [
                    (_PULL, None, Stream(pull_request())),
                    (WORKFLOWS, 1, Stream(listing(workflow(10), total=2), headers=(("Link", "<p2>; rel=next"),))),
                    (WORKFLOWS, 2, Stream(listing(workflow(11), total=2), short=31)),
                    (_PULL, None, Stream(pull_request(head))),
                ]
                code, out, err = self.cli(script, ["7", "--next-action"])
                if head == HEAD:
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual([r["id"] for r in json.loads(out)["workflow_runs"]], [11, 10])
                else:
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn("changed", err)

    def test_unreadable_later_page_and_retained_wait_cannot_replace_verified_history(self):
        with tempfile.TemporaryDirectory() as history:
            accepted = [(_PULL, None, Stream(pull_request())),
                        (WORKFLOWS, 1, Stream(listing(workflow(10)))),
                        (_PULL, None, Stream(pull_request()))]
            self.assertEqual(self.cli(accepted, ["7", "--history", history])[0], 0)
            path, = Path(history).glob("*.json")
            before = path.read_bytes()
            for wait in (False, True):
                with self.subTest(wait=wait):
                    retained = []
                    prior = [(_PULL, None, Stream(pull_request())),
                             (WORKFLOWS, 1, Stream(listing(workflow(10)))),
                             (_PULL, None, Stream(pull_request()))] if wait else []
                    later = [
                        (_PULL, None, Stream(pull_request())),
                        (WORKFLOWS, 1, Stream(listing(workflow(98), total=2), headers=(("Link", "<p2>; rel=next"),))),
                        (WORKFLOWS, 2, Stream(padded(listing(workflow(99), total=2), _SMALL + 1))),
                    ]
                    flags = ["7", "--history", history, "--next-action"]
                    if wait:
                        flags += ["--wait", "--timeout", "60"]
                    code, out, err = self.cli(prior + later, flags, retained=retained)
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn("response body", err)
                    self.assertEqual(path.read_bytes(), before)
                    if wait:
                        self.assertEqual(len(retained), 1)
                        self.assertEqual(retained[0]["wait_reason"], "transport_interrupted")
                        self.assertEqual([r["id"] for r in retained[0]["workflow_runs"]], [10])
                    else:
                        self.assertEqual(retained, [])

    def test_oversized_optional_coverage_page_is_unknown_not_missing_or_complete(self):
        initial = [ (BRANCH, None, Stream(branch()[0])),
                    (WORKFLOWS, 1, Stream(listing(push()))),
                    (BRANCH, None, Stream(branch()[0]))]
        evidence = [
            (RULES, 1, Stream(rules(("Lint", None)))),
            (PROTECTION, None, Stream({"checks": []})),
            (CHECKS, 1, Stream({"total_count": 2, "check_runs": [check_run("Lint", 23)]},
                                headers=(("Link", "<p2>; rel=next"),))),
            (CHECKS, 2, Stream(padded({"total_count": 2, "check_runs": [check_run("Other", 23, 2)]}, _SMALL + 1))),
            (STATUS, 1, Stream([])),
            (BRANCH, None, Stream(branch()[0])),
        ]
        code, out, err = self.cli(initial + evidence, ["--branch", "release/one", "--sha", HEAD,
                                                     "--coverage", "--next-action"])
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["coverage"]["status"], "unknown")
        self.assertEqual(result["coverage"]["requirements"][0]["status"], "unknown")
        self.assertIn("response body", result["coverage"]["issues"]["check_runs"])
        self.assertEqual(result["next_action"]["kind"], "verify_coverage")

    def test_oversized_failure_diagnostics_does_not_claim_no_failed_jobs(self):
        result_branch = dict(push(), conclusion="failure", run_attempt=2)
        script = [(BRANCH, None, Stream(branch()[0])),
                  (WORKFLOWS, 1, Stream(listing(result_branch))),
                  (BRANCH, None, Stream(branch()[0])),
                  (JOBS, 1, Stream(padded({"total_count": 0, "jobs": []}, _SMALL + 1)))]
        code, out, err = self.cli(script, ["--branch", "release/one", "--sha", HEAD, "--diagnose"])
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["summary"], "failed")
        self.assertEqual(result["diagnostics"][0]["status"], "unavailable")
        self.assertIn("response body", result["diagnostics"][0]["reason"])
