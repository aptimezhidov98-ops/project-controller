"""Bound every snapshot read and publication without losing prior evidence."""

import errno
import hashlib
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from test_history import report
from test_history_concurrency import cli

from project_controller import history
from project_controller.history import capture_baseline, compare_and_save

_LIMIT = 32 * 1024 * 1024
_REASON = "history_size_limit"


def encoded(snapshot):
    return json.dumps(snapshot).encode("utf-8")


def padded(snapshot, size):
    body = encoded(snapshot)
    assert len(body) <= size
    return body + b" " * (size - len(body))


class HistorySizeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def seed(self):
        self.assertEqual(compare_and_save(self.directory, report())["status"], "first")
        path, = self.directory.glob("*.json")
        return path, json.loads(path.read_bytes())

    def assert_only_snapshot(self, path):
        self.assertEqual(set(self.directory.iterdir()), {path, self.directory / ".locks"})

    def assert_unknown_cli(self, result):
        code, response, error, _ = result
        self.assertEqual((code, error), (3, ""))
        self.assertEqual((response["summary"], response["observed_summary"]), ("inconclusive", "passed"))
        self.assertEqual(response["comparison"], {"status": "unavailable", "reason": _REASON})
        self.assertEqual(response["next_action"]["kind"], "recheck")
        self.assertIn("size limit", response["next_action"]["message"])

    def test_exact_32_mib_legacy_v1_read_and_first_excess_byte_preserved(self):
        path, original = self.seed()
        original.pop("generation")
        exact = padded(original, _LIMIT)
        path.write_bytes(exact)
        # Public fingerprint must hash the exact whitespace-containing legacy bytes,
        # not a reserialized document or a partial read.
        self.assertEqual(capture_baseline(self.directory, "example/project", 7), hashlib.sha256(exact).digest())
        code, response, error, _ = cli(self.directory, 1)
        self.assertEqual((code, error, response["comparison"]["status"]), (0, "", "unchanged"))
        self.assertEqual(path.read_bytes(), exact)
        with path.open("ab") as stream:
            stream.write(b" ")
        too_large = exact + b" "
        self.assert_unknown_cli(cli(self.directory, 2))
        self.assertEqual(path.read_bytes(), too_large)
        self.assert_only_snapshot(path)

    def test_no_whole_file_read_for_fingerprint_or_locked_conflict_only_reread(self):
        path, original = self.seed()
        body = padded(original, 4096)
        path.write_bytes(body)
        with (patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded Path.read_bytes")),
              patch.object(history, "_MAX_HISTORY_BYTES", len(body), create=True)):
            baseline = capture_baseline(self.directory, "example/project", 7)
            self.assertEqual(baseline, hashlib.sha256(body).digest())
            decision = compare_and_save(self.directory, report(), baseline=baseline, conflicts_only=True)
            self.assertEqual(decision["status"], "not_saved")
        self.assertEqual(path.read_bytes(), body)

    def test_oversize_at_initial_baseline_remains_unknown_even_if_file_shrinks_during_network(self):
        path, original = self.seed()
        old = encoded(original)
        too_large = padded(original, 4097)
        path.write_bytes(too_large)
        changed = []

        def shrink(_):
            path.write_bytes(old)
            changed.append(True)

        with patch.object(history, "_MAX_HISTORY_BYTES", 4096, create=True):
            self.assert_unknown_cli(cli(self.directory, 2, gate=("read", shrink)))
        self.assertTrue(changed)
        self.assertEqual(path.read_bytes(), old)
        self.assert_only_snapshot(path)

    def test_initial_file_lost_between_stat_and_open_is_not_a_missing_baseline(self):
        path, _ = self.seed()
        original = path.read_bytes()
        real_open = Path.open
        failed = []

        def open_path(source, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode")
            if source == path and mode == "rb" and not failed:
                failed.append(True)
                raise FileNotFoundError("snapshot disappeared after stat")
            return real_open(source, *args, **kwargs)

        with patch.object(Path, "open", new=open_path):
            result = compare_and_save(self.directory, report(attempt=2))
        self.assertTrue(failed)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(path.read_bytes(), original)
        self.assert_only_snapshot(path)

    def test_disappearance_after_fingerprint_cannot_confirm_older_passing_cli_observation(self):
        failure = report(attempt=2)
        failure["workflow_runs"][0]["conclusion"] = "failure"
        failure["summary"] = "failed"
        self.assertEqual(compare_and_save(self.directory, failure)["status"], "first")
        path, = self.directory.glob("*.json")
        before = path.read_bytes()
        backup = path.with_suffix(".backup")

        def move(_):
            path.rename(backup)

        code, result, error, _ = cli(self.directory, 1, gate=("read", move))
        self.assertEqual((code, error), (3, ""))
        self.assertEqual((result["summary"], result["observed_summary"]), ("inconclusive", "passed"))
        self.assertEqual(result["comparison"], {"status": "unavailable", "reason": "attempt_evidence_unavailable"})
        self.assertEqual(result["next_action"]["kind"], "recheck")
        self.assertFalse(path.exists())
        self.assertEqual(backup.read_bytes(), before)

    def test_missing_observed_snapshot_blocks_conflict_only_pre_read_and_evidence_publication(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                self.assertEqual(compare_and_save(directory, report(attempt=2))["status"], "first")
                path, = directory.glob("*.json")
                before = path.read_bytes()
                baseline = capture_baseline(directory, "example/project", 7)
                backup = path.with_suffix(".backup")
                path.rename(backup)
                observation = report(attempt=1)
                if explicit:
                    observation.update(wait_reason="attempt_conflict", attempt_conflicts=[{"run_id": 10,
                                                                                          "attempt": 1}])
                result = compare_and_save(directory, observation, baseline=baseline, conflicts_only=True)
                self.assertEqual((result["status"], result.get("reason")),
                                 ("unavailable", "attempt_evidence_unavailable"))
                self.assertFalse(path.exists())
                self.assertEqual(backup.read_bytes(), before)

    def test_conflict_pre_read_observed_file_disappears_before_lock_even_if_initially_absent(self):
        baseline = capture_baseline(self.directory, "example/project", 7)
        self.assertIsNone(baseline)
        path, _ = self.seed()
        before = path.read_bytes()
        backup = path.with_suffix(".backup")
        real_lock = history.history_lock

        @contextmanager
        def lock(*args, **kwargs):
            path.rename(backup)
            with real_lock(*args, **kwargs):
                yield

        with patch.object(history, "history_lock", lock):
            outcome = compare_and_save(self.directory, report(), baseline=baseline, conflicts_only=True)
        self.assertEqual((outcome["status"], outcome.get("reason")),
                         ("unavailable", "attempt_evidence_unavailable"))
        self.assertFalse(path.exists())
        self.assertEqual(backup.read_bytes(), before)

    def test_confirmed_absent_snapshot_keeps_conflicts_only_no_evidence_no_creation(self):
        baseline = capture_baseline(self.directory, "example/project", 7)
        self.assertIsNone(baseline)
        outcome = compare_and_save(self.directory, report(), baseline=baseline, conflicts_only=True)
        self.assertEqual(outcome["status"], "not_saved")
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_locked_reread_refuses_file_grown_after_valid_fingerprint(self):
        path, original = self.seed()
        too_large = padded(original, 4097)

        def grow(_):
            path.write_bytes(too_large)

        with patch.object(history, "_MAX_HISTORY_BYTES", 4096, create=True):
            self.assert_unknown_cli(cli(self.directory, 2, gate=("read", grow)))
        self.assertEqual(path.read_bytes(), too_large)
        self.assert_only_snapshot(path)

    def test_growth_during_bounded_short_reads_stops_after_first_extra_byte(self):
        path, original = self.seed()
        full = padded(original, 8192)
        real_open = Path.open
        requests = []
        received = []

        class GrowingReader:
            def __init__(self):
                self.context = real_open(path, "rb")

            def __enter__(self):
                self.context.__enter__()
                return self

            def __exit__(self, *args):
                return self.context.__exit__(*args)

            def fileno(self):
                return self.context.fileno()

            def read(self, size=-1):
                requests.append(size)
                if len(requests) == 1:
                    with real_open(path, "wb") as grown:
                        grown.write(full)
                self_test.assertGreater(size, 0)
                part = self.context.read(min(size, 23))
                received.append(len(part))
                return part

        self_test = self

        def open_path(source, *args, **kwargs):
            if source == path and (args[0] if args else kwargs.get("mode")) == "rb":
                return GrowingReader()
            return real_open(source, *args, **kwargs)

        with (patch.object(Path, "open", new=open_path),
              patch.object(history, "_MAX_HISTORY_BYTES", 4096, create=True)):
            result = compare_and_save(self.directory, report(attempt=2))
        self.assertEqual((result["status"], result.get("reason")), ("unavailable", _REASON))
        self.assertEqual(sum(received), 4097)
        self.assertTrue(all(0 < size <= 4097 for size in requests))
        self.assertEqual(path.read_bytes(), full)
        self.assert_only_snapshot(path)

    def test_conflict_only_pre_read_refuses_oversize_after_valid_fingerprint(self):
        path, original = self.seed()
        baseline = capture_baseline(self.directory, "example/project", 7)
        too_large = padded(original, 4097)
        path.write_bytes(too_large)
        with patch.object(history, "_MAX_HISTORY_BYTES", 4096, create=True):
            result = compare_and_save(self.directory, report(), baseline=baseline, conflicts_only=True)
        self.assertEqual((result["status"], result.get("reason")), ("unavailable", _REASON))
        self.assertEqual(path.read_bytes(), too_large)
        self.assert_only_snapshot(path)

    def test_exact_serialized_writer_boundary_and_one_byte_over_with_unicode(self):
        path, prior = self.seed()
        before = path.read_bytes()
        candidate = report(attempt=2)
        candidate["workflow_runs"][0]["name"] = "Проверка 😀" * 80
        snapshot = {**prior, "workflow_runs": candidate["workflow_runs"], "generation": 2}
        expected = encoded(snapshot)
        self.assertGreater(len(expected), len(json.dumps(snapshot, ensure_ascii=False).encode("utf-8")))
        with patch.object(history, "_MAX_HISTORY_BYTES", len(expected) - 1, create=True):
            result = compare_and_save(self.directory, candidate)
            self.assertEqual((result["status"], result.get("reason")), ("unavailable", _REASON))
            self.assertEqual(path.read_bytes(), before)
            self.assert_only_snapshot(path)
        with patch.object(history, "_MAX_HISTORY_BYTES", len(expected), create=True):
            self.assertEqual(compare_and_save(self.directory, candidate)["status"], "changed")
            # The same bounded reader can immediately reopen the written snapshot.
            self.assertEqual(compare_and_save(self.directory, candidate)["status"], "unchanged")
        self.assertEqual(json.loads(path.read_bytes()), snapshot)
        self.assertEqual(path.stat().st_size, len(expected))
        self.assert_only_snapshot(path)

    def test_new_snapshot_too_large_does_not_create_empty_history(self):
        candidate = report()
        candidate["workflow_runs"][0]["name"] = "x" * 4096
        with patch.object(history, "_MAX_HISTORY_BYTES", 4096, create=True):
            result = compare_and_save(self.directory, candidate)
        self.assertEqual((result["status"], result.get("reason")), ("unavailable", _REASON))
        self.assertEqual(list(self.directory.iterdir()), [self.directory / ".locks"])

    def test_conflict_publication_too_large_preserves_previous_verified_bytes(self):
        path, prior = self.seed()
        before = path.read_bytes()
        conflict = report()
        conflict["workflow_runs"][0]["conclusion"] = "failure"
        conflict["summary"] = "failed"
        with patch.object(history, "_MAX_HISTORY_BYTES", len(encoded(prior)), create=True):
            result = compare_and_save(self.directory, conflict)
        self.assertEqual((result["status"], result.get("reason")), ("unavailable", _REASON))
        self.assertEqual(path.read_bytes(), before)
        self.assert_only_snapshot(path)
        # When enough space is available, the same conflict is still journaled.
        self.assertEqual(compare_and_save(self.directory, conflict)["reason"], "attempt_conflict")
        self.assertEqual(json.loads(path.read_bytes())["workflow_runs"], prior["workflow_runs"])

    def test_old_v2_and_evidence_only_v3_are_reopened_and_conflicts_retained(self):
        current = report()
        current.update(wait_reason="attempt_conflict", attempt_conflicts=[{"run_id": 10, "attempt": 1}])
        first = compare_and_save(self.directory, current, conflicts_only=True)
        self.assertEqual(first["reason"], "attempt_conflict")
        path, = self.directory.glob("*.json")
        v2 = json.loads(path.read_bytes())
        self.assertEqual(v2["version"], 2)
        self.assertNotIn("workflow_runs", v2)
        other = {**current, "head_sha": "b" * 40}
        second = compare_and_save(self.directory, other, conflicts_only=True)
        self.assertEqual(second["reason"], "attempt_conflict")
        v3 = json.loads(path.read_bytes())
        self.assertEqual(v3["version"], 3)
        self.assertNotIn("workflow_runs", v3)
        self.assertEqual(v3["conflicts_by_head"], {"b" * 40: [[10, 1]]})
        self.assertEqual(compare_and_save(self.directory, report())["reason"], "attempt_conflict")
        self.assertEqual(compare_and_save(self.directory, report(attempt=2) | {"wait_reason": "completed"})["status"],
                         "first")
        resolved = json.loads(path.read_bytes())
        self.assertEqual(resolved["conflicts_by_head"], v3["conflicts_by_head"])
        self.assertEqual(resolved["workflow_runs"][0]["run_attempt"], 2)

    def test_large_valid_v3_full_archive_remains_readable_and_writable(self):
        path, prior = self.seed()
        ids = range(10**18, 10**18 + 4096)
        attempt = 10**18
        runs = [{**prior["workflow_runs"][0], "id": k, "run_attempt": attempt,
                 "name": "😀" * 1024, "url": "https://example.com/" + "x" * 2048} for k in list(ids)[:1000]]
        conflicts = [[k, attempt] for k in ids]
        known = [[k, attempt, "success" if k < ids.start + 1000 else None] for k in ids]
        archive = {f"{index:040x}": conflicts for index in range(16)}
        legacy = {**prior, "version": 3, "workflow_runs": runs, "archive_saturated": True,
                  "conflicts_by_head": archive, "attempt_evidence": {"known": known, "conflicts": conflicts}}
        body = encoded(legacy)
        self.assertGreater(len(body), 16 * 1024 * 1024)
        self.assertLess(len(body), _LIMIT)
        path.write_bytes(body)
        conflict = {**report(), "workflow_runs": [runs[0]], "wait_reason": "attempt_conflict",
                    "attempt_conflicts": [{"run_id": ids.stop - 1, "attempt": attempt + 1}]}
        self.assertEqual(compare_and_save(self.directory, conflict, conflicts_only=True)["reason"],
                         "attempt_conflict")
        updated = json.loads(path.read_bytes())
        self.assertEqual(updated["generation"], prior["generation"] + 1)
        self.assertEqual(updated["version"], 3)
        self.assertIs(updated["archive_saturated"], True)
        self.assertEqual(updated["conflicts_by_head"], archive)
        self.assertEqual(updated["workflow_runs"], runs)
        self.assertEqual(updated["attempt_evidence"]["conflicts"][-1], [ids.stop - 1, attempt + 1])
        self.assertLess(path.stat().st_size, _LIMIT)
        before = hashlib.sha256(path.read_bytes()).digest()
        self.assertEqual(compare_and_save(self.directory, conflict, conflicts_only=True)["reason"],
                         "attempt_conflict")
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), before)
        self.assert_only_snapshot(path)

    def test_write_and_replace_failures_preserve_snapshot_and_clean_temp(self):
        path, _ = self.seed()
        before = path.read_bytes()
        real_temp = tempfile.NamedTemporaryFile

        class FailingWriter:
            def __init__(self, mode, options, failure):
                self.context = real_temp(mode=mode, **options)
                self.failure = failure
                self.name = self.context.name

            def __enter__(self):
                self.context.__enter__()
                return self

            def __exit__(self, *args):
                return self.context.__exit__(*args)

            def write(self, data):
                if self.failure is None:
                    return self.context.write(data[:-1])
                self.context.write(data[:1])
                raise self.failure

        for failure in (None, OSError(errno.EIO, "write failed"), OSError(errno.ENOSPC, "disk full")):
            with self.subTest(errno=failure.errno if failure is not None else "short write"):
                def temp(*, mode, fail=failure, **kwargs):
                    return FailingWriter(mode, kwargs, fail)
                with patch.object(history.tempfile, "NamedTemporaryFile", side_effect=temp):
                    result = compare_and_save(self.directory, report(attempt=2))
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(path.read_bytes(), before)
                self.assert_only_snapshot(path)
                if failure is not None:
                    with patch.object(Path, "replace", side_effect=failure):
                        self.assertEqual(compare_and_save(self.directory, report(attempt=2))["status"], "unavailable")
                    self.assertEqual(path.read_bytes(), before)
                    self.assert_only_snapshot(path)
        self.assertEqual(compare_and_save(self.directory, report(attempt=2))["status"], "changed")

    def test_staged_bytes_different_from_intended_snapshot_are_not_published(self):
        path, _ = self.seed()
        before = path.read_bytes()
        original_write = history._write_snapshot_body

        def corrupt(stream, snapshot):
            digest = original_write(stream, snapshot)
            stream.seek(0)
            stream.write(b"!")
            return digest

        with patch.object(history, "_write_snapshot_body", side_effect=corrupt):
            result = compare_and_save(self.directory, report(attempt=2))
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(path.read_bytes(), before)
        self.assert_only_snapshot(path)

    def test_staged_snapshot_with_inconsistent_attempt_evidence_is_not_published(self):
        path, prior = self.seed()
        before = path.read_bytes()
        damaged = {**prior, "attempt_evidence": {"known": [[10, 1, "failure"]], "conflicts": []}}
        with self.assertRaises(history.AttemptEvidenceError):
            history.write_snapshot(path, damaged)
        self.assertEqual(path.read_bytes(), before)
        self.assert_only_snapshot(path)

    def test_invalid_staged_snapshot_cannot_replace_verified_file(self):
        path, _ = self.seed()
        before = path.read_bytes()
        wrong = {**report(attempt=2), "summary": "failed"}
        result = compare_and_save(self.directory, wrong)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(path.read_bytes(), before)
        self.assert_only_snapshot(path)
