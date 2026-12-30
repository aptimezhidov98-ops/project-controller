"""Cross-part resolution, pinned pagination and partial failure at the internal API."""

import json
import unittest
from concurrent.futures import CancelledError
from dataclasses import replace
from threading import Event
from unittest.mock import patch

import test_dependency_inventory as fixture

from project_controller import dependency_join as join
from project_controller import dependency_map
from project_controller import dependency_snapshot as snapshot
from project_controller.dependency_checkpoint import analysis_steps
from project_controller.dependency_graph import _node, resolve
from project_controller.dependency_metadata import DependencyLimit, canonical, sha
from project_controller.git_change_inventory import LocalGit
from project_controller.project_plan_view import PlanViewError


@unittest.skipUnless(fixture.git_fixture.GIT, "Git is required for pinned graphs")
class GraphTests(unittest.TestCase):
    def setUp(self):
        self.t = fixture.InventoryTests()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)
        self.paths = (self.t.root, str(self.t.state))
        self.repo = self.t.repo

    def facts(self, commit, *, step=512, profile="compact"):
        pin = self.t.save(commit)
        last = list(analysis_steps(*self.paths, pin, profile=profile, files_per_step=step))[-1]
        return pin, last.digest

    def build(self, facts, *, budget=64 << 20, profile="compact", cancel=None):
        with patch.object(LocalGit, "blobs", side_effect=AssertionError("unexpected source read")):
            return join.build_graph(*self.paths, facts[0], checkpoint=facts[1], profile=profile,
                                    byte_budget=budget, cancel=cancel)

    def opened(self, pin):
        return snapshot.open_graph(*self.paths, pin)

    def rows(self, pin):
        return [r for page, _ in self.opened(pin).pages() for r in page]

    def project(self):
        self.repo.put("tests/test_a.py", b"from z import f\ndef test_run():\n    f(); f()\n")
        self.repo.put("z.py", b"def f(): pass\n")
        return self.repo.commit()

    def links(self, pin):
        return [(r["kind"], r["target"]["path"], r["target"]["name"]) for r in self.rows(pin)
                if "source" in r and r["source"]["path"] == "tests/test_a.py"]

    def test_equivalent_to_one_pass_for_unambiguous_tree_and_any_partition(self):
        commit = self.project()
        facts = self.facts(commit, step=1)
        pin = self.build(facts)
        rows = self.rows(pin)
        self.assertEqual(self.links(pin), [("import", "z.py", "<module>"), ("import", "z.py", "f"),
                                         ("call", "z.py", "f")])
        self.assertEqual(rows, self.rows(self.build(self.facts(commit))))
        files = dependency_map._scan(LocalGit(self.t.root), facts[0].tree, None)[0]
        expected = resolve(files)
        self.assertCountEqual([row for row in rows if "kind" in row], expected.edges + expected.candidates)
        self.assertEqual({r["file"]["path"]: set(r["file"]["issues"]) for r in rows
                          if "file" in r and r["file"]["issues"]}, expected.issues)
        self.assertEqual(self.opened(pin).counts["test_references"],
                         sum(e["source"]["path"].startswith("tests/test_") for e in expected.edges))

    def test_late_conflicts_deletion_rename_and_historical_pin(self):
        original = self.build(self.facts(self.project(), step=1))
        self.repo.put("z/__init__.py", b"def f(): pass\n")
        collision = self.build(self.facts(self.repo.commit(), step=1))
        self.assertCountEqual(self.links(collision), [("candidate_import", p, "<module>")
                                                      for p in ("z.py", "z/__init__.py")])
        (self.repo.root / "z/__init__.py").unlink()
        restored = self.build(self.facts(self.repo.commit()))
        self.assertEqual(self.links(restored), self.links(original))
        (self.repo.root / "z.py").rename(self.repo.root / "renamed.py")
        renamed = self.build(self.facts(self.repo.commit()))
        self.assertEqual(self.links(renamed), [])
        self.assertEqual(len(self.links(original)), 3)
        (self.repo.root / "renamed.py").unlink()
        self.assertEqual(self.links(self.build(self.facts(self.repo.commit()))), [])
        with self.assertRaises(ValueError):
            self.opened(replace(original, inventory=renamed.inventory))

    def test_even_ambiguous_children_prevent_a_unique_function_claim(self):
        self.project()
        self.repo.put("z/f.py", b"pass\n")
        self.repo.put("z/f/__init__.py", b"pass\n")
        pin = self.build(self.facts(self.repo.commit(), step=1))
        self.assertCountEqual(self.links(pin), [("import", "z.py", "<module>"),
                                               ("candidate_import", "z/f.py", "<module>"),
                                               ("candidate_import", "z/f/__init__.py", "<module>")])
        file = next(r["file"] for r in self.rows(pin) if r.get("file", {}).get("path") == "tests/test_a.py")
        self.assertIn("call_target_unresolved", file["issues"])

    def test_child_over_label_limit_still_blocks_unique_call(self):
        name = b"f" * 159  # z.<name> exceeds 160 although both components are valid.
        consumer = self.t.git_bytes("hash-object", "-w", "--stdin",
                                    data=b"from z import " + name + b"\n" + name + b"()\n")
        target = self.t.git_bytes("hash-object", "-w", "--stdin", data=b"def " + name + b"(): pass\n")
        child = self.t.tree([self.t.prefix + name + b".py"]).encode()
        commit = self.t.commit([b"100644 blob " + consumer + b"\ta.py", b"100644 blob " + target + b"\tz.py",
                                b"040000 tree " + child + b"\tz"])
        rows = self.rows(self.build(self.facts(commit, step=1)))
        self.assertEqual([(r["kind"], r["target"]["name"]) for r in rows if "kind" in r],
                         [("import", "<module>")])
        self.assertIn("call_target_unresolved", next(r["file"]["issues"] for r in rows if "file" in r))

    def test_focus_after_512_and_cursor_after_999(self):
        oid = self.t.git_bytes("hash-object", "-w", "--stdin", data=b"from z import f\nf()\n")
        target = self.t.git_bytes("hash-object", "-w", "--stdin", data=b"def f(): pass\n")
        commit = self.t.commit(self.t.ordinary(1001) + [b"100644 blob " + oid + b"\ty.py",
                                                      b"100644 blob " + target + b"\tz.py"])
        facts = self.facts(commit, profile="broad")
        with patch.object(snapshot, "_MAX_EDGES", 1000):
            pin = self.build(facts, profile="broad")
        graph = self.opened(pin)
        self.assertEqual(graph.counts["files"], 1003)
        _, cursor = next(graph.pages())
        self.assertEqual(cursor.next_row, 1000)
        rows = [r for page, _ in graph.pages(cursor) for r in page]
        self.assertTrue(any(r.get("kind") == "call" and r["target"]["path"] == "z.py" for r in rows))
        for bad in (True, -1, 999, 10000):
            with self.assertRaises(ValueError):
                list(graph.pages(replace(cursor, next_row=bad)))
        with self.assertRaises(ValueError):
            list(graph.pages(replace(cursor, digest="1"*64)))

    def test_empty_and_rejected_inputs(self):
        pin = self.build(self.facts(self.t.commit([])))
        self.assertEqual(self.rows(pin), [])
        self.assertEqual(sum(self.opened(pin).counts.values()), 0)
        inv, digest = self.facts(self.project())
        first = next(analysis_steps(*self.paths, inv, files_per_step=1, profile="compact"))
        for bad, profile in ((first.digest, "compact"), (digest, "broad"), (pin.digest, "compact")):
            with self.assertRaises((ValueError, FileNotFoundError)):
                self.build((inv, bad), profile=profile)
        with self.assertRaises(DependencyLimit):
            self.build((inv, digest), budget=1)

    def test_cancel_after_page_and_corrupt_scratch_cannot_finish(self):
        facts = self.facts(self.project())
        stopped = Event()
        publish = snapshot._publish

        def stop(*args, **kwargs):
            result = publish(*args, **kwargs)
            stopped.set()
            return result

        with (patch.object(snapshot, "_MAX_EDGES", 2), patch.object(snapshot, "_publish", side_effect=stop),
              self.assertRaises(CancelledError)):
            self.build(facts, cancel=stopped)
        read = join._Facts.read

        def corrupt(index, slot):
            index.stream.seek(slot.offset)
            index.stream.write(b"!")
            return read(index, slot)

        with patch.object(join._Facts, "read", corrupt), self.assertRaises(ValueError):
            self.build(facts)
        self.assertFalse(list(self.t.state.glob("dependency-graph-v2-*.json")))
        self.assertEqual(len(self.links(self.build(facts))), 3)

    def test_small_byte_pages_and_missing_early_page_rejected_before_any_result(self):
        facts = self.facts(self.project())
        with patch.object(snapshot, "_MAX_BYTES", 2200):
            pin = self.build(facts)
        graph = self.opened(pin)
        parts = graph._pages
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(p.size <= 2200 for p in parts))
        self.assertEqual(len(self.links(pin)), 3)
        first = self.t.state / f"{snapshot._PAGE}-{parts[0].digest}.json"
        data = first.read_bytes()
        first.write_bytes(b"!" + data[1:])
        with self.assertRaises(ValueError):
            self.opened(pin)
        first.unlink()
        with self.assertRaises(PlanViewError):
            self.opened(pin)

    def test_reader_rejects_unknown_endpoints_even_with_fresh_digests(self):
        pin = self.build(self.facts(self.project()))
        manifest = self.t.state / f"{snapshot._MANIFEST}-{pin.digest}.json"

        def store(prefix, data):
            encoded = canonical(data)
            digest = sha(encoded)
            path = self.t.state / f"{prefix}-{digest}.json"
            path.write_bytes(encoded)
            path.chmod(0o600)
            return digest, len(encoded)

        for endpoint in ("source", "target"):
            doc = json.loads(manifest.read_bytes())
            part = doc["tail"]
            page = json.loads((self.t.state / f"{snapshot._PAGE}-{part['digest']}.json").read_bytes())
            call = next(row for row in page["rows"] if row.get("kind") == "call")
            node = call[endpoint]
            if endpoint == "target":
                node["path"] = "deleted.py"
            call[endpoint] = _node(node, "missing", node["span"])
            part["digest"], part["size"] = store(snapshot._PAGE, page)
            digest, _ = store(snapshot._MANIFEST, doc)
            with self.assertRaises(ValueError):
                self.opened(replace(pin, digest=digest))

    def test_cancel_during_read_prevents_delivery(self):
        graph = self.opened(self.build(self.facts(self.project())))
        stopped = Event()
        read = snapshot._read_page

        def stop(*args):
            result = read(*args)
            stopped.set()
            return result

        with patch.object(snapshot, "_read_page", side_effect=stop), self.assertRaises(CancelledError):
            next(graph.pages(cancel=stopped))

    def test_self_rehashed_counts_and_broken_page_chain(self):
        with patch.object(snapshot, "_MAX_EDGES", 2):
            pin = self.build(self.facts(self.project()))
        manifest = self.t.state / f"{snapshot._MANIFEST}-{pin.digest}.json"
        for key in ("count", "start", "counts", "pages", "size"):
            doc = json.loads(manifest.read_bytes())
            if key == "counts":
                doc[key]["edges"] += 1
            elif key == "pages":
                doc[key] = True
            else:
                doc["tail"][key] += 1
            data = canonical(doc)
            path = self.t.state / f"{snapshot._MANIFEST}-{sha(data)}.json"
            path.write_bytes(data)
            path.chmod(0o600)
            with self.assertRaises(ValueError):
                self.opened(replace(pin, digest=sha(data)))
