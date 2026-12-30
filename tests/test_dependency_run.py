"""Managed analysis must advance, return a reason, or yield control without replay."""

import errno
import unittest
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import test_dependency_checkpoint as fixture
import test_diff_coverage as git_fixture

from project_controller import dependency_checkpoint as checkpoints
from project_controller import dependency_inventory as inventory
from project_controller import (
    dependency_map,
    dependency_publication,
    project_plan_save,
    python_function_inventory,
    python_imports,
)
from project_controller import git_change_inventory as git
from project_controller.dependency_join import build_graph
from project_controller.dependency_run import AnalysisPolicy, managed_analysis
from project_controller.project_plan_save import PublicationUnconfirmed


@contextmanager
def clock():
    now = [1000.0]
    with ExitStack() as stack:
        for module in (git, dependency_map, inventory):
            stack.enter_context(patch.object(module, "monotonic", lambda: now[0]))
        yield now


@unittest.skipUnless(git_fixture.GIT, "Git is required for managed analysis")
class ManagedTests(unittest.TestCase):
    def setUp(self):
        self.t = fixture.CheckpointTests()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)
        self.repo = self.t.t.repo
        self.paths = (self.t.t.root, str(self.t.state))
        self.pin = self.t.pin
        self.repo.git("update-ref", "HEAD", self.pin.commit)

    def steps(self, previous=None, *, pin=None, count=2, delays=(.01, .02), seconds=25, **options):
        return managed_analysis(*self.paths, pin or self.pin, profile="compact", previous=previous,
                                policy=AnalysisPolicy(count, seconds, delays), **options)

    def test_slow_steps_and_consumer_idle_time_do_not_expire_the_run(self):
        parse = dependency_map.parse_file
        with clock() as now:
            def slow(*args, **kwargs):
                now[0] += 7
                return parse(*args, **kwargs)

            with patch.object(dependency_map, "parse_file", side_effect=slow) as calls:
                run = self.steps()
                first = next(run)
                now[0] += 30
                rest = list(run)
                self.assertEqual([u.checkpoint.next_file for u in [first, *rest]], [2, 4, 5])
                self.assertEqual(rest[-1].status, "complete")
                self.assertEqual(calls.call_count, 5)
            legacy = self.t.steps()
            next(legacy)
            now[0] += 30
            with self.assertRaises(dependency_map.StepExpired):
                next(legacy)
        self.assertEqual(self.t.rows(rest[-1].checkpoint), self.t.rows(list(self.t.steps())[-1]))

    def test_expired_unit_cannot_publish_and_retains_last_verified_cursor(self):
        with clock() as now:
            run = self.steps(delays=())
            first = next(run)
            old_files = self.t.t.contents()
            parse = dependency_map.parse_file

            def late(*args, **kwargs):
                now[0] += 26
                return parse(*args, **kwargs)

            with patch.object(dependency_map, "parse_file", side_effect=late):
                stopped, = run
            self.assertEqual((stopped.status, stopped.reason), ("stopped", "step_timeout"))
            self.assertEqual(stopped.checkpoint, first.checkpoint)
            self.assertEqual(old_files, self.t.t.contents())
        self.assertEqual(list(self.steps(stopped.checkpoint))[-1].checkpoint.next_file, 5)

    def test_pressure_shrinks_windows_and_real_parser_memory_error_is_retryable(self):
        pressure = Event()
        pressure.set()
        actual = git.LocalGit.blobs
        sizes = []

        def observe(repo, oids, limit, **kwargs):
            sizes.append(len(oids))
            return actual(repo, oids, limit, **kwargs)

        with patch.object(git.LocalGit, "blobs", autospec=True, side_effect=observe):
            updates = list(self.steps(count=4, memory_pressure=pressure))
        self.assertEqual([u.batch_width for u in updates], [2, 1, 1, 1])
        self.assertTrue(all(size <= 2 for size in sizes))
        run = self.steps(count=4)
        with patch.object(python_imports, "_within_limits", side_effect=MemoryError):
            retry = next(run)
        self.assertEqual((retry.status, retry.reason, retry.files_per_step), ("retrying", "memory_pressure", 2))
        self.assertIsNone(retry.checkpoint)
        last = list(run)[-1]
        self.assertEqual((last.status, last.skipped), ("complete", ()))
        with patch.object(dependency_map, "parse_file", side_effect=MemoryError):
            end, = self.steps(count=1)
        self.assertEqual((end.status, end.reason, end.checkpoint), ("stopped", "memory_pressure", None))

    def test_timeout_backoff_is_finite_and_cancellable(self):
        cancel = Event()
        with (patch.object(git.LocalGit, "blobs", side_effect=git.GitTimeout("slow")) as call,
              patch.object(cancel, "wait", wraps=cancel.wait) as waits):
            reports = list(self.steps(count=5, cancel=cancel))
        self.assertEqual(call.call_count, 3)
        self.assertEqual([c.args[0] for c in waits.call_args_list], [.01, .02])
        self.assertEqual([r.status for r in reports], ["retrying", "retrying", "stopped"])
        self.assertEqual(reports[-1].reason, "git_timeout")
        with patch.object(git.LocalGit, "blobs", side_effect=OSError(errno.EAGAIN, "busy")) as call:
            run = self.steps(delays=(20,), cancel=cancel)
            self.assertEqual(next(run).reason, "temporary_io")
            cancel.set()
            stopped, = run
            self.assertEqual(stopped.status, "cancelled")
            call.assert_called_once()

    def test_cancel_during_parse_and_resume_from_only_verified_files(self):
        event = Event()
        parse = dependency_map.parse_file

        def stop(*args, **kwargs):
            result = parse(*args, **kwargs)
            event.set()
            return result

        with patch.object(dependency_map, "parse_file", side_effect=stop):
            cancelled, = self.steps(cancel=event)
        self.assertEqual((cancelled.status, cancelled.checkpoint.next_file), ("cancelled", 1))
        with patch.object(dependency_map, "parse_file", wraps=parse) as p:
            complete = list(self.steps(cancelled.checkpoint))[-1]
        self.assertEqual(p.call_count, 4)
        self.assertTrue(complete.checkpoint.complete)
        with patch.object(git.LocalGit, "blobs", side_effect=AssertionError("unexpected read")):
            again, = self.steps(complete.checkpoint)
        self.assertEqual(again.checkpoint, complete.checkpoint)

    def test_source_disappearance_stops_but_oversize_and_filtered_paths_are_counted(self):
        t = self.t.t
        missing = t.save(t.commit(t.ordinary(1) + [b"100644 blob " + b"1"*40 + b"\tz.py"]))
        self.repo.git("update-ref", "HEAD", missing.commit)
        first, stop = self.steps(pin=missing, count=1)
        self.assertEqual((stop.reason, stop.checkpoint), ("source_unavailable", first.checkpoint))
        large = t.git_bytes("hash-object", "-w", "--stdin", data=b"#"*65537)
        mixed = t.save(t.commit(t.ordinary(1) + [b"100644 blob " + large + b"\tz.py", t.prefix+b"secrets.py"]))
        self.repo.git("update-ref", "HEAD", mixed.commit)
        done, = self.steps(pin=mixed)
        self.assertEqual((done.status, done.checkpoint.next_file), ("complete_with_skips", 2))
        self.assertEqual(dict(done.skipped), {"filtered_path": 1, "read_unavailable_or_size_limit": 1})

    def test_disk_failure_and_no_progress_do_not_retry(self):
        run = self.steps()
        first = next(run)
        with patch.object(checkpoints, "disk_usage", return_value=SimpleNamespace(free=0)):
            stop, = run
        self.assertEqual((stop.reason, stop.checkpoint), ("disk_full", first.checkpoint))
        with patch.object(checkpoints._Analysis, "save", return_value=first.checkpoint) as save:
            stale, = self.steps(first.checkpoint)
        save.assert_called_once()
        self.assertEqual((stale.reason, stale.checkpoint), ("no_progress", first.checkpoint))
        self.assertEqual(list(self.steps(stop.checkpoint))[-1].status, "complete")

    def test_transient_failure_after_part_write_discards_uncommitted_cursor(self):
        run = self.steps()
        first = next(run)
        with patch.object(checkpoints._Analysis, "save", side_effect=OSError(errno.EBUSY, "busy")):
            retry = next(run)
        self.assertEqual((retry.status, retry.checkpoint), ("retrying", first.checkpoint))
        last = list(run)[-1]
        self.assertEqual(self.t.rows(last.checkpoint), self.t.rows(list(self.t.steps())[-1]))
        with patch.object(checkpoints._Analysis, "save", side_effect=PublicationUnconfirmed("unknown")):
            uncertain, = self.steps(first.checkpoint)
        self.assertEqual((uncertain.reason, uncertain.checkpoint), ("publication_unconfirmed", first.checkpoint))

    def test_data_errors_and_changed_inputs_never_retry_or_advance(self):
        run = self.steps()
        first = next(run)
        with patch.object(git.LocalGit, "blobs", return_value={}) as read:
            stopped, = run
        self.assertEqual(stopped.reason, "unconfirmed_input")
        self.assertEqual(stopped.checkpoint, first.checkpoint)
        read.assert_called_once()
        forged, = self.steps(replace(first.checkpoint, next_file=3))
        self.assertEqual(forged.status, "stopped")
        self.repo.git("update-ref", "HEAD", self.t.t.fixture.base)
        with patch.object(git.LocalGit, "blobs", side_effect=AssertionError("stale read")):
            stale, = self.steps(first.checkpoint)
        self.assertEqual((stale.reason, stale.checkpoint), ("head_changed", first.checkpoint))

    def test_graph_progress_renews_only_verified_units_and_publication_checks_deadline(self):
        last = list(self.steps(count=1))[-1].checkpoint
        with clock() as now:
            original = checkpoints._restore_part

            def delayed(*args, **kwargs):
                now[0] += 7
                return original(*args, **kwargs)

            with patch.object(checkpoints, "_restore_part", side_effect=delayed):
                graph = build_graph(*self.paths, self.pin, checkpoint=last.digest, profile="compact",
                                    byte_budget=1 << 20, step_seconds=25)
                published = dependency_publication.publish_graph(*self.paths, graph, expected=None, step_seconds=25)
            opened = dependency_publication.open_current_graph(*self.paths, trusted=graph, step_seconds=25)
            self.assertEqual(opened.counts["files"], 5)
            check = dependency_publication.confirm_bound_file

            def expire(*args):
                check(*args)
                now[0] += 26

            with (patch.object(dependency_publication, "confirm_bound_file", side_effect=expire),
                  patch.object(dependency_publication, "_move", side_effect=AssertionError("late move")),
                  self.assertRaises(dependency_map.StepExpired)):
                dependency_publication.publish_graph(*self.paths, graph, expected=published, step_seconds=25)
            self.assertEqual(dependency_publication.observe_publication(*self.paths, profile="compact"), published)
            with (patch.object(checkpoints, "_restore_part", side_effect=delayed),
                  self.assertRaises(dependency_map.StepExpired)):
                build_graph(*self.paths, self.pin, checkpoint=last.digest, profile="compact",
                            byte_budget=1 << 20, step_seconds=6)

    def test_repair_checks_head_and_cursor_before_reading_and_respects_width(self):
        first = next(self.steps(count=4)).checkpoint
        self.t.part(self.t.index(first)["parts"][0]).write_bytes(b"[]")
        before = self.t.t.contents()
        self.repo.git("update-ref", "HEAD", self.t.t.fixture.base)
        with patch.object(git.LocalGit, "blobs", side_effect=AssertionError("premature repair")):
            stale, = self.steps(first)
            self.assertEqual(stale.reason, "head_changed")
            self.repo.git("update-ref", "HEAD", self.pin.commit)
            forged, = self.steps(replace(first, complete=True))
            self.assertEqual(forged.reason, "unconfirmed_input")
        self.assertEqual(before, self.t.t.contents())
        with patch.object(git.LocalGit, "blobs", autospec=True, side_effect=git.LocalGit.blobs) as reads:
            repaired, = self.steps(first, count=1)
        self.assertEqual(repaired.status, "complete")
        self.assertEqual(reads.call_count, 5)

    def test_memory_error_during_definition_visit_never_saves_empty_facts(self):
        with patch.object(python_function_inventory._MapDefinitions, "visit", side_effect=MemoryError):
            stop, = self.steps(count=1)
        self.assertEqual((stop.reason, stop.checkpoint), ("memory_pressure", None))

    def test_expiry_before_move_survives_storage_wrapper(self):
        with clock() as now:
            write = project_plan_save._write_bytes

            def late(*args):
                write(*args)
                now[0] += 26

            before = self.t.t.contents()
            run = self.steps()
            with patch.object(project_plan_save, "_write_bytes", side_effect=late):
                retry = next(run)
            self.assertEqual((retry.status, retry.reason), ("retrying", "step_timeout"))
            self.assertEqual(before, self.t.t.contents())
            self.assertEqual(list(run)[-1].status, "complete")

    def test_cancel_between_inventory_pages_skips_remaining_reads(self):
        t = self.t.t
        pin = t.save(t.commit(t.ordinary(513)))
        self.repo.git("update-ref", "HEAD", pin.commit)
        cancel = Event()
        read = inventory._read_part

        def stop(*args):
            cancel.set()
            return read(*args)

        with patch.object(inventory, "_read_part", side_effect=stop) as called:
            stopped, = self.steps(pin=pin, cancel=cancel)
        self.assertEqual(stopped.status, "cancelled")
        called.assert_called_once()

    def test_policy_rejects_unsafe_limits_before_io(self):
        with patch.object(git.LocalGit, "__init__", side_effect=AssertionError("unexpected Git call")):
            for opts in (dict(seconds=1), dict(seconds=True), dict(seconds=26), dict(seconds=float("nan")),
                         dict(count=0), dict(count=513), dict(delays=(0,)), dict(delays=(True,)),
                         dict(delays=(1, 1, 1, 1)), dict(delays=(float("inf"),))):
                with self.subTest(opts=opts), self.assertRaises(ValueError):
                    next(self.steps(**opts))
