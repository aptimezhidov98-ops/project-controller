"""Cross-HEAD managed scans reuse only independently retained exact file facts."""

import errno
import stat
import unittest
from dataclasses import replace
from threading import Event
from unittest.mock import patch

import test_dependency_checkpoint as checkpoint_fixture
import test_dependency_run as fixture

from project_controller import dependency_checkpoint, dependency_map
from project_controller.dependency_checkpoint import AnalysisReuse
from project_controller.dependency_join import build_graph
from project_controller.dependency_metadata import canonical, sha
from project_controller.dependency_run import AnalysisPolicy, managed_analysis
from project_controller.dependency_snapshot import open_graph
from project_controller.git_change_inventory import LocalGit


@unittest.skipUnless(fixture.git_fixture.GIT, "Git is required for exact cross-HEAD reuse")
class ReuseTests(unittest.TestCase):
    def setUp(self):
        # Each reuse scenario prepares its own commits, never the managed default.
        self.checkpoints = checkpoint_fixture.CheckpointTests()
        self.addCleanup(self.checkpoints.doCleanups)
        self.checkpoints.setup_repository()
        self.t = self.checkpoints.t
        self.repo, self.state = self.t.repo, self.t.state
        self.paths = (self.t.root, str(self.state))

    def blob(self, content):
        return self.t.git_bytes("hash-object", "-w", "--stdin", data=content)

    def entry(self, path, oid):
        return b"100644 blob " + oid + b"\t" + path.encode()

    def commit(self, rows, *, parent=None):
        tree = self.t.tree(rows)
        args = ["commit-tree", tree, "-m", "exact reuse fixture"]
        if parent is not None:
            args += ["-p", parent.commit]
        commit = self.repo.git(*args)
        self.repo.git("update-ref", "HEAD", commit)
        return self.t.save(commit)

    def scan(self, pin, *, reuse=None, previous=None, count=128, profile="compact", cancel=None):
        return managed_analysis(*self.paths, pin, profile=profile, policy=AnalysisPolicy(count, 25, ()),
                                previous=previous, reuse=reuse, cancel=cancel)

    def build(self, pin, checkpoint):
        graph = build_graph(*self.paths, pin, checkpoint=checkpoint.digest, profile="compact",
                            byte_budget=1 << 24, step_seconds=25)
        opened = open_graph(*self.paths, graph, step_seconds=25)
        return opened.counts, [row for page, _ in opened.pages() for row in page]

    def test_exact_changed_deleted_renamed_and_unparsed_rows_against_full_scan(self):
        unchanged = self.blob(b"def value(): return 1\n")
        changed = self.blob(b"def value(): return 2\n")
        deleted = self.blob(b"def removed(): pass\n")
        renamed = self.blob(b"def renamed(): pass\n")
        invalid = self.blob(b"def broken(")
        old = self.commit([self.entry("a.py", unchanged), self.entry("b.py", unchanged),
                           self.entry("c.py", deleted), self.entry("d.py", renamed),
                           self.entry("invalid.py", invalid), b"120000 blob "+unchanged+b"\tlink.py"])
        prior = list(self.scan(old, count=2))[-1].checkpoint
        new = self.commit([self.entry("a.py", unchanged), self.entry("b.py", changed),
                           self.entry("e.py", renamed), self.entry("invalid.py", invalid),
                           b"120000 blob "+unchanged+b"\tlink.py"], parent=old)
        original_read, original_parse = LocalGit.blobs, dependency_map.parse_file
        with (patch.object(LocalGit, "blobs", autospec=True, side_effect=original_read) as reads,
              patch.object(LocalGit, "confirm_cached_blobs", autospec=True,
                           side_effect=LocalGit.confirm_cached_blobs) as metadata,
              patch.object(dependency_map, "parse_file", wraps=original_parse) as parses):
            done = list(self.scan(new, reuse=AnalysisReuse(old, prior), count=3))[-1]
        self.assertEqual(done.status, "complete_with_skips")
        self.assertIsNone(done.reuse_warning)
        self.assertEqual([call.args[0] for call in parses.call_args_list], ["b.py", "e.py", "invalid.py"])
        read_oids = [oid for call in reads.call_args_list for oid in call.args[1]]
        self.assertCountEqual(read_oids, [x.decode() for x in (changed, renamed, invalid)])
        self.assertEqual([oid for call in metadata.call_args_list for oid in call.args[1]], [unchanged.decode()])
        cold = list(self.scan(new, count=4))[-1]
        self.assertEqual(self.checkpoints.rows(done.checkpoint), self.checkpoints.rows(cold.checkpoint))
        self.assertEqual(self.build(new, done.checkpoint), self.build(new, cold.checkpoint))
        # A former checkpoint is not a same-input resume for the new commit.
        stale, = self.scan(new, previous=prior)
        self.assertEqual((stale.status, stale.reason), ("stopped", "unconfirmed_input"))

    def test_late_module_collision_recomputes_facts_and_edges_without_old_blob_reads(self):
        caller = self.blob(b"from z import calculate\ndef run():\n    return calculate()\n")
        entries = self.t.ordinary(511) + [self.entry("x_use.py", caller), self.t.prefix+b"z.py"]
        old = self.commit(entries)
        prior = list(self.scan(old, count=128))[-1].checkpoint
        old_counts, old_graph = self.build(old, prior)
        self.assertGreater(old_counts["files"], 512)
        self.assertTrue(any(row.get("kind") == "call" and row["source"]["path"] == "x_use.py" and
                            row["target"]["path"] == "z.py" for row in old_graph))
        nested = self.t.tree([self.t.prefix+b"__init__.py"]).encode()
        new = self.commit(entries+[b"040000 tree "+nested+b"\tz"], parent=old)
        parse = dependency_map.parse_file
        with patch.object(dependency_map, "parse_file", wraps=parse) as calls:
            reused = list(self.scan(new, reuse=AnalysisReuse(old, prior), count=128))[-1]
        self.assertTrue(reused.checkpoint.complete, reused)
        self.assertEqual([c.args[0] for c in calls.call_args_list], ["z/__init__.py"])
        rows = self.checkpoints.rows(reused.checkpoint)
        self.assertEqual([r["path"] for r in rows[-2:]], ["z.py", "z/__init__.py"])
        self.assertTrue(all(not r["unique_module"] for r in rows[-2:]))
        cold = list(self.scan(new, count=128))[-1]
        self.assertEqual(rows, self.checkpoints.rows(cold.checkpoint))
        actual = self.build(new, reused.checkpoint)
        self.assertEqual(actual, self.build(new, cold.checkpoint))
        self.assertFalse(any(row.get("kind") == "call" and row["source"]["path"] == "x_use.py" and
                             row["target"]["path"] == "z.py" for row in actual[1]))

    def test_unconfirmed_prior_is_rejected_before_use_and_current_is_scanned_once(self):
        old = self.commit(self.t.ordinary(3))
        progress = list(self.scan(old, count=1))
        first, prior = progress[0].checkpoint, progress[-1].checkpoint
        new = self.commit(self.t.ordinary(3), parent=old)
        parse = dependency_map.parse_file
        for label, reference, profile in (
            ("incomplete", AnalysisReuse(old, first), "compact"),
            ("foreign", AnalysisReuse(replace(old, binding="0"*64), prior), "compact"),
            ("wrong_profile", AnalysisReuse(old, prior), "broad"),
            ("wrong_checkpoint", AnalysisReuse(old, replace(prior, digest="1"*64)), "compact"),
        ):
            with self.subTest(case=label), patch.object(dependency_map, "parse_file", wraps=parse) as called:
                result = list(self.scan(new, reuse=reference, profile=profile))[-1]
                self.assertEqual(result.status, "complete")
                self.assertTrue(result.reuse_warning and result.reuse_warning.startswith("prior_"))
                self.assertEqual([c.args[0] for c in called.call_args_list], ["f000.py", "f001.py", "f002.py"])
        part = self.checkpoints.part(self.checkpoints.index(prior)["parts"][1])
        part.write_bytes(b"[]")
        with patch.object(dependency_map, "parse_file", wraps=parse) as called:
            result = list(self.scan(new, reuse=AnalysisReuse(old, prior)))[-1]
        self.assertTrue(result.checkpoint.complete)
        self.assertTrue(result.reuse_warning)
        self.assertEqual(called.call_count, 3)
        self.assertEqual(part.read_bytes(), b"[]")

    def test_prior_changes_after_use_but_before_publication_stop_without_checkpoint(self):
        old = self.commit(self.t.ordinary(2))
        prior = list(self.scan(old))[-1].checkpoint
        changed = self.blob(b"def changed(): pass\n")
        new = self.commit([self.t.ordinary(1)[0], self.entry("f001.py", changed)], parent=old)
        prior_part = self.checkpoints.part(self.checkpoints.index(prior)["parts"][0])
        parse = dependency_map.parse_file
        def damaged(*args, **kwargs):
            result = parse(*args, **kwargs)
            prior_part.write_bytes(b"[]")
            return result
        before = set(self.state.glob("dependency-checkpoint-*.json"))
        with patch.object(dependency_map, "parse_file", side_effect=damaged):
            stopped, = self.scan(new, reuse=AnalysisReuse(old, prior))
        self.assertEqual((stopped.status, stopped.reason, stopped.checkpoint), ("stopped", "reuse_prior_changed", None))
        self.assertEqual(set(self.state.glob("dependency-checkpoint-*.json")), before)
        self.assertEqual(prior_part.read_bytes(), b"[]")

    def test_current_blob_disappearance_stops_reuse_without_rereading_source(self):
        oid = self.blob(b"def unique(): return 813\n")
        old = self.commit([self.entry("u.py", oid)])
        prior = list(self.scan(old))[-1].checkpoint
        new = self.commit([self.entry("u.py", oid)], parent=old)
        text = oid.decode()
        loose_blob = self.repo.root / ".git" / "objects" / text[:2] / text[2:]
        # Git for Windows can mark loose objects read-only, which prevents unlink.
        loose_blob.chmod(loose_blob.stat().st_mode | stat.S_IWRITE)
        loose_blob.unlink()
        with patch.object(dependency_map, "parse_file", side_effect=AssertionError("unexpected parse")):
            stopped, = self.scan(new, reuse=AnalysisReuse(old, prior))
        self.assertEqual((stopped.status, stopped.reason, stopped.checkpoint), ("stopped", "source_unavailable", None))

    def test_resume_between_old_part_boundaries(self):
        old = self.commit(self.t.ordinary(5))
        prior = list(self.scan(old, count=2))[-1].checkpoint
        new = self.commit(self.t.ordinary(5), parent=old)
        reference = AnalysisReuse(old, prior)
        event = Event()
        with patch.object(dependency_map, "parse_file", side_effect=AssertionError("unexpected reparse")):
            run = self.scan(new, reuse=reference, count=2, cancel=event)
            first = next(run)
            event.set()
            stopped, = run
            self.assertEqual((stopped.status, stopped.checkpoint), ("cancelled", first.checkpoint))
            last = list(self.scan(new, reuse=reference, previous=stopped.checkpoint, count=3))[-1]
        self.assertTrue(last.checkpoint.complete)
        self.assertEqual(self.checkpoints.rows(last.checkpoint), self.checkpoints.rows(prior))


    def test_cache_byte_cap_carries_unprocessed_rows_to_next_step_without_reparse(self):
        source = b"".join(f"def function_{i:03}(): return {i}\n".encode() for i in range(90))
        oid = self.blob(source)
        entries = [self.entry(f"f{i}.py", oid) for i in range(4)]
        old = self.commit(entries)
        prior = list(self.scan(old, count=1))[-1].checkpoint
        new = self.commit(entries, parent=old)
        rows = self.checkpoints.rows(prior)
        old_index = self.checkpoints.index(prior)
        cap = max(len(canonical(old_index)), *(len(canonical([row])) for row in rows)) + 16
        self.assertLess(cap, len(canonical(rows[:2])))
        with (patch.object(dependency_checkpoint, "_MAX_BYTES", cap),
              patch.object(dependency_map, "parse_file", side_effect=AssertionError("unexpected reparse"))):
            updates = list(self.scan(new, reuse=AnalysisReuse(old, prior), count=4))
        self.assertEqual([u.checkpoint.next_file for u in updates], [1, 2, 3, 4])
        self.assertTrue(all(u.reuse_warning is None for u in updates))
        self.assertEqual(self.checkpoints.rows(updates[-1].checkpoint), rows)

    def test_foreign_actual_project_and_wrong_analyzer_force_clean_scan(self):
        other = fixture.ManagedTests()
        other.setUp()
        self.addCleanup(other.doCleanups)
        foreign = list(other.steps())[-1].checkpoint
        old = self.commit(self.t.ordinary(3))
        prior = list(self.scan(old))[-1].checkpoint
        index = self.checkpoints.index(prior)
        index["profile"]["analyzer"] += "-foreign-version"
        data = canonical(index)
        digest = sha(data)
        altered = self.state / f"dependency-checkpoint-{digest}.json"
        altered.touch(mode=0o600)
        altered.write_bytes(data)
        new = self.commit(self.t.ordinary(3), parent=old)
        for reference in (AnalysisReuse(other.pin, foreign),
                          AnalysisReuse(old, replace(prior, digest=digest))):
            with self.subTest(reference=reference.checkpoint.digest):
                with patch.object(dependency_map, "parse_file", wraps=dependency_map.parse_file) as called:
                    result = list(self.scan(new, reuse=reference))[-1]
                self.assertEqual(result.status, "complete")
                self.assertTrue(result.reuse_warning)
                self.assertEqual(called.call_count, 3)

    def test_prior_unconfirmed_on_retry_after_reuse_never_silently_switches_modes(self):
        old = self.commit(self.t.ordinary(4))
        prior = list(self.scan(old, count=2))[-1].checkpoint
        new = self.commit(self.t.ordinary(4), parent=old)
        run = managed_analysis(*self.paths, new, profile="compact", policy=AnalysisPolicy(2, 25, (.01,)),
                               reuse=AnalysisReuse(old, prior))
        first = next(run)
        self.assertEqual((first.status, first.checkpoint.next_file), ("advanced", 2))
        with patch.object(dependency_checkpoint._Analysis, "save", side_effect=OSError(errno.EBUSY, "fixture busy")):
            retry = next(run)
        self.assertEqual((retry.status, retry.checkpoint), ("retrying", first.checkpoint))
        self.checkpoints.part(self.checkpoints.index(prior)["parts"][1]).write_bytes(b"[]")
        with patch.object(dependency_map, "parse_file", side_effect=AssertionError("unexpected fallback parse")):
            stopped, = run
        self.assertEqual((stopped.status, stopped.reason, stopped.checkpoint),
                         ("stopped", "reuse_prior_changed", first.checkpoint))
