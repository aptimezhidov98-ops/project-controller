"""Exercise the same successful-tree cache used by the public advisory observations."""

import ast
import hashlib
import unittest
from time import monotonic
from unittest.mock import Mock, patch

from project_controller import python_imports
from project_controller.advisory_syntax import AdvisorySyntax
from project_controller.git_change_inventory import LocalGit


def object_id(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()


class FreshBlobSyntaxTests(unittest.TestCase):
    def observation(self):
        repo = Mock(spec=LocalGit)
        repo.deadline = monotonic() + 25
        return repo, AdvisorySyntax(repo, "on")

    def test_exact_capacity_plus_one_keeps_fallback_working(self):
        for size, n, kept in ((20, 17, 16), (4096, 9, 8), (4097, 2, 0)):
            repo, obs = self.observation()
            contents = {}
            for i in range(n):
                data = f"x={i:02d}\n".replace("=0", "=").encode().ljust(size, b"#")
                contents[object_id(data)] = data
            repo.blob.side_effect = lambda oid, limit, files=contents: files[oid]
            for _ in range(2):
                for oid in contents:
                    self.assertIsNotNone(obs.read(oid, 1024)[1])
            counts = obs.summary()
            with self.subTest(size=size):
                self.assertEqual((counts["retained_entries"], counts["hits"], counts["retained_source_bytes"]),
                                 (kept, kept, kept * size))
                self.assertEqual((counts["blob_reads"], counts["parser_runs"]), (2*n, 2*n-kept))

    def test_byte_contradiction_discards_success_and_does_not_cache_wrong_bytes(self):
        repo, obs = self.observation()
        source, other = b"x = 1\n", b"x = 2\n"
        oid = object_id(source)
        repo.blob.side_effect = [source, other, other, source, source]
        values = [ast.literal_eval(obs.read(oid, 30)[1].body[0].value) for _ in range(5)]
        self.assertEqual(values, [1, 2, 2, 1, 1])
        self.assertEqual((obs.counts.identity_mismatches, obs.counts.parser_runs, obs.counts.hits), (2, 4, 1))

    def test_expired_syntax_or_changed_grammar_limits_are_not_hits(self):
        repo, obs = self.observation()
        data = b"x = f()\n"
        oid = object_id(data)
        repo.blob.return_value = data
        for field, altered in (("PYTHON_GRAMMAR", (3, 9)), ("MAX_NESTING", 32), ("MAX_FSTRING_CHARS", 512)):
            self.assertIsNotNone(obs.read(oid, 30)[1])
            runs = obs.counts.parser_runs
            with patch.object(python_imports, field, altered):
                self.assertIsNotNone(obs.read(oid, 30)[1])
            self.assertEqual(obs.counts.parser_runs, runs + 1)
        self.assertIsNone(obs.read(oid, 1)[1])
        self.assertIsNotNone(obs.read(oid, 30)[1])
        repo.deadline = monotonic() - 1
        self.assertIsNotNone(obs.read(oid, 30)[1])
        self.assertEqual(obs.summary()["retained_entries"], 0)

    def test_no_success_for_failed_read_and_no_memo_of_syntax_failure(self):
        repo, obs = self.observation()
        data, invalid = b"x = 1\n", b"def missing(:\n"
        repo.blob.side_effect = [data, TimeoutError(), invalid, invalid]
        self.assertIsNotNone(obs.read(object_id(data), 30)[1])
        with self.assertRaises(TimeoutError):
            obs.read(object_id(data), 30)
        for _ in range(2):
            self.assertIsNone(obs.read(object_id(invalid), 30)[1])
        self.assertEqual((obs.counts.blob_reads, obs.counts.parser_runs, obs.counts.hits), (4, 3, 0))
