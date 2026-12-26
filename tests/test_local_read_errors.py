"""Pin the two CLI error vocabularies before sharing their local file checks."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import mock_open, patch

from test_plan_local import run_cli, task

from project_controller.task_plan import inspect_plan

PLAN_REGULAR = "Expected a local regular plan file."
PLAN_LIMIT = "Plan file exceeds the byte limit."
PLAN_CHANGED = "Plan file changed while being read."
EVIDENCE_REGULAR = "Expected a local regular evidence file."
EVIDENCE_BOUNDED = "Expected a local regular evidence file within the byte limit."
EVIDENCE_CHANGED = "Evidence file exceeded its limit or changed during reading."
PIN = "a" * 64
TASK = {**task("t"), "scope": ["x.py"], "inputs": {"quality_policy": PIN, "quality_original": PIN}}
PLAN = {"schema_version": 1, "project": "demo", "tasks": [TASK]}
REVISION = inspect_plan(PLAN)["tasks"][0]["input_revision"]


def observation(*, size=1, mtime=1, inode=1, mode=stat.S_IFREG):
    return SimpleNamespace(st_mode=mode, st_dev=1, st_ino=inode, st_size=size, st_mtime_ns=mtime)


def quality_flags(plan, policy):
    return ("quality", "--plan", plan, "--task", "t", "--input-revision", REVISION,
            "--policy", policy, "--label", "x.py", "--original", "original",
            "--candidate", "candidate", "--candidate-sha256", PIN)


def invoke(command, path):
    if command == "plan":
        return run_cli("plan", "--file", path)
    # Isolate the first pinned evidence file. End-to-end trust order, real hash
    # failures and limits are exercised in test_quality_python.
    with patch("project_controller.quality.read_snapshot", return_value=PLAN) as read:
        result = run_cli(*quality_flags("plan", path))
    read.assert_called_once_with("plan")
    return result


def error(message):
    return 1, "", f"project-controller: {message}\n"


class LocalReadErrorTests(unittest.TestCase):
    def test_remote_spellings_never_reach_the_filesystem(self):
        for path in ("https://example.invalid/path", r"\\server\share"):
            with self.subTest(path=path), patch("os.lstat") as lstat, patch("builtins.open") as opened:
                self.assertEqual(invoke("plan", path), error(PLAN_REGULAR))
                self.assertEqual(invoke("quality", path), error(EVIDENCE_REGULAR))
                # A plan rejected inside quality stays a generic quality-input error.
                self.assertEqual(run_cli(*quality_flags(path, "policy")),
                                 error("Invalid or unreadable local quality input."))
                lstat.assert_not_called()
                opened.assert_not_called()

    def test_offline_coordination_commands_reject_remote_paths_before_file_access(self):
        for remote in ("https://example.invalid/snapshot", r"\\server\share"):
            for name, args in (
                ("activity", ("--file", remote, "--as-of", 1000)),
                ("dispatch", ("--file", remote)),
                ("resume", ("--checkpoint", remote, "--observation", "unused.json")),
            ):
                with self.subTest(name=name, remote=remote), \
                        patch("os.lstat") as preflight, patch("builtins.open") as opened:
                    self.assertEqual(run_cli(name, *args),
                                     error(f"Invalid or unreadable local {name} input."))
                    preflight.assert_not_called()
                    opened.assert_not_called()

    def test_resume_rejects_remote_observation_after_reading_local_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "checkpoint.json"
            contents = b'{"schema_version":1,"project":"demo","tasks":[]}'
            checkpoint.write_bytes(contents)

            def only_checkpoint(function):
                def checked(path, *args, **kwargs):
                    self.assertEqual(path, str(checkpoint))
                    return function(path, *args, **kwargs)

                return checked

            for remote in ("https://example.invalid/snapshot", r"\\server\share"):
                with self.subTest(remote=remote), \
                        patch("os.lstat", side_effect=only_checkpoint(os.lstat)) as preflight, \
                        patch("builtins.open", side_effect=only_checkpoint(open)) as opened:
                    self.assertEqual(run_cli("resume", "--checkpoint", checkpoint, "--observation", remote),
                                     error("Invalid or unreadable local resume input."))
                    preflight.assert_called_once_with(str(checkpoint))
                    self.assertEqual(opened.call_count, 1)
                    self.assertEqual(opened.call_args.args[0], str(checkpoint))
                self.assertEqual(checkpoint.read_bytes(), contents)

    def test_preflight_and_descriptor_must_both_allow_reading(self):
        for command, limit, regular, too_large in (
            ("plan", 256 * 1024, PLAN_REGULAR, PLAN_LIMIT),
            ("quality", 16 * 1024, EVIDENCE_BOUNDED, EVIDENCE_BOUNDED),
        ):
            good = observation()
            for case, before, descriptor, message in (
                ("symlink", observation(mode=stat.S_IFLNK), None, regular),
                ("FIFO", observation(mode=stat.S_IFIFO), None, regular),
                ("oversized path", observation(size=limit + 1), None, too_large),
                ("nonregular descriptor", good, observation(mode=stat.S_IFDIR), regular),
                ("different descriptor", good, observation(inode=2), regular),
                ("oversized descriptor", good, observation(size=limit + 1), too_large),
            ):
                opened = mock_open()
                with self.subTest(command=command, case=case), patch("os.lstat", return_value=before), \
                        patch("builtins.open", opened), patch("os.fstat", return_value=descriptor):
                    self.assertEqual(invoke(command, "local"), error(message))
                    self.assertEqual(opened.call_count, int(descriptor is not None))
                    opened.return_value.read.assert_not_called()

    def test_bounded_read_and_post_read_error_precedence(self):
        for command, limit, too_large, changed in (
            ("plan", 256 * 1024, PLAN_LIMIT, PLAN_CHANGED),
            ("quality", 16 * 1024, EVIDENCE_CHANGED, EVIDENCE_CHANGED),
        ):
            before = observation()
            for case, after, count, message in (
                ("excess bytes alone", before, limit + 1, too_large),
                ("size changed alone", observation(size=2), 1, changed),
                ("mtime changed alone", observation(mtime=2), 1, changed),
                ("excess bytes and metadata change", observation(mtime=2), limit + 1, too_large),
            ):
                opened = mock_open(read_data=b"x" * count)
                with self.subTest(command=command, case=case), patch("os.lstat", return_value=before), \
                        patch("builtins.open", opened), patch("os.fstat", side_effect=[before, after]):
                    self.assertEqual(invoke(command, "local"), error(message))
                    opened.return_value.read.assert_called_once_with(limit + 1)
