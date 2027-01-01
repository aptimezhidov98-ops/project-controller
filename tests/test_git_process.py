"""The bounded local Git transport reaps a real child on each refusal."""

import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from test_diff_coverage import GIT

from project_controller.git_change_inventory import (
    InventoryError,
    LocalGit,
    _consume_git,
    _run_git,
)


class GitProcessTests(unittest.TestCase):
    def assert_aborted(self, directory, expected, script, bound):
        create = subprocess.Popen
        children = []

        def spawn(command, **options):
            self.assertEqual(command[-3:], ["cat-file", "blob", "a" * 40])
            child = create([sys.executable, "-B", "-c", script], **options)
            children.append(child)
            return child

        with (
            patch("project_controller.git_change_inventory.subprocess.Popen", side_effect=spawn),
            self.assertRaisesRegex(InventoryError, expected) as caught,
        ):
            _run_git(sys.executable, directory, ("cat-file", "blob", "a" * 40), 16, monotonic() + bound)
        self.assertNotIn("fixture-only detail", str(caught.exception))
        child, = children
        self.assertIsNotNone(child.poll())

    def test_timeout_output_limit_and_failed_child_do_not_return_partial_output(self):
        cases = (
            ("deadline", "import time; time.sleep(20)", 0.25),
            ("exceeds", "import time; print('x' * 128, flush=True); time.sleep(20)", 5),
            ("pinned objects", "import sys; sys.stderr.write('fixture-only detail'); sys.exit(7)", 5),
        )
        with tempfile.TemporaryDirectory() as directory:
            for expected, script, bound in cases:
                with self.subTest(expected=expected):
                    self.assert_aborted(Path(directory), expected, script, bound)

    def test_failed_reader_start_is_distinct_from_unexpected_runtime_errors_and_reaps_child(self):
        for startup, detail, expected in (
            (True, "can't start new thread", InventoryError),
            (True, "fixture-only unrelated reader failure", RuntimeError),
            (False, "can't start new thread", RuntimeError),
        ):
            with self.subTest(startup=startup, detail=detail):
                self.assert_reader_failure(startup, detail, expected)

    def assert_reader_failure(self, startup, detail, expected):
        create = subprocess.Popen
        children = []
        injected = RuntimeError(detail)

        def spawn(command, **options):
            # A real, still-running producer must be terminated even when no reader started.
            child = create([sys.executable, "-B", "-c", "import time; time.sleep(20)"], **options)
            children.append(child)
            return child

        def consume(stream):
            if not startup:
                raise injected
            return stream.read(16)

        start = patch.object(threading.Thread, "start", side_effect=injected) if startup else nullcontext()
        with (tempfile.TemporaryDirectory() as directory,
              patch("project_controller.git_change_inventory.subprocess.Popen", side_effect=spawn),
              start, self.assertRaises((InventoryError, RuntimeError)) as caught):
            _consume_git(sys.executable, Path(directory), ("cat-file", "blob", "a" * 40), consume,
                         monotonic() + 5)
        child, = children
        self.assertIsNotNone(child.poll())
        self.assertNotEqual(child.returncode, 0)
        self.assertTrue(child.stdout.closed)
        self.assertIsInstance(caught.exception, expected)
        if expected is InventoryError:
            self.assertIs(caught.exception.__cause__, injected)
            self.assertIn("reader", str(caught.exception))
        else:
            self.assertIs(caught.exception, injected)

    def test_batch_input_preserves_the_output_cap_and_reaps_the_child(self):
        create = subprocess.Popen
        children = []
        script = ("import sys,time; assert sys.stdin.buffer.read() == b'a\\n'; "
                  "print('x' * 128, flush=True); time.sleep(20)")

        def spawn(command, **options):
            self.assertEqual(command[-2:], ["cat-file", "--batch-check"])
            child = create([sys.executable, "-B", "-c", script], **options)
            children.append(child)
            return child

        with (tempfile.TemporaryDirectory() as directory,
              patch("project_controller.git_change_inventory.subprocess.Popen", side_effect=spawn),
              self.assertRaisesRegex(InventoryError, "exceeds")):
            _run_git(sys.executable, Path(directory), ("cat-file", "--batch-check"), 16,
                     monotonic() + 5, input_data=b"a\n")
        child, = children
        self.assertIsNotNone(child.poll())


@unittest.skipUnless(GIT, "Git is required for native argument round-trip")
class GitLiteralArgumentTests(unittest.TestCase):
    def test_native_git_round_trip_and_pinned_read_with_special_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "репозиторий & %"
            root.mkdir()

            def git(*args):
                return subprocess.check_output((GIT, "-C", str(root), *args), timeout=10).decode().strip()

            git("init", "-q")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.test")
            name = "проверка & %.py"
            original = b"def f(): pass\n"
            (root / name).write_bytes(original)
            git("add", "--", name)
            git("commit", "--no-gpg-sign", "-qm", "fixture")
            reader = LocalGit(str(root))
            tree = reader.tree(git("rev-parse", "HEAD"))

            # The quoted and trailing-backslash values are arguments, not filenames.
            arguments = ("", "with spaces", "кириллица", 'contains"quote', "trail\\", "space trail\\",
                         "apostrophe's", "&", "%", "%PATH%")
            echo = _run_git(reader.executable, root, ("rev-parse", "--sq", "--", *arguments),
                            4096, monotonic() + 8)
            self.assertEqual(shlex.split(echo.decode("utf-8")), ["--", *arguments])

            (root / name).write_bytes(b"def unrelated(): pass\n")
            self.assertEqual(reader.blob(reader.regular_blob_at(tree, name), 128), original)
