"""Actual local plan snapshots and scoped Python checks; never run project code."""

import hashlib
import json
import os
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from workspace_sqlite_fixture import require_explicit_sqlite_close

from project_controller.project_plan_view import (
    PlanViewError,
    check_task,
    load_plan,
    prepare_observed_draft,
    refresh_plan,
)
from project_controller.task_plan import inspect_plan
from project_controller.workspace_store import WorkspaceStore

POLICY = b'{"schema_version":1,"rule":{"id":"no-ui","kind":"python_forbidden_import","module":"pkg.ui"}}'
ORIGINAL = b"import pkg.domain\n"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def task(key, deps=(), inputs=None, scope=()):
    return {"id": key, "goal": f"Goal {key}", "criteria": [f"Criterion {key}"], "role": "engineer",
            "inputs": inputs or {}, "depends_on": list(deps), "scope": list(scope), "constraints": []}


class ProjectPlanViewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        require_explicit_sqlite_close(self)
        self.root = Path(temporary.name).resolve()
        self.folder = self.root / "Проект A"
        self.folder.mkdir()
        (self.folder / "pkg").mkdir()
        self.other = self.root / "Other"
        self.other.mkdir()
        self.store = WorkspaceStore(self.root / "data")
        self.project = self.store.add_project(str(self.folder))
        self.plan_path = self.folder / "План.json"
        self.policy = self.folder / "policy.json"
        self.original = self.folder / "original.py"
        self.candidate = self.folder / "pkg" / "core.py"
        self.policy.write_bytes(POLICY)
        self.original.write_bytes(ORIGINAL)
        self.candidate.write_bytes(b"import pkg.domain\n")
        self.plan = {"schema_version": 1, "project": "declared-demo", "tasks": [
            task("A", inputs={"quality_policy": digest(POLICY), "quality_original": digest(ORIGINAL)},
                 scope=("pkg/core.py",)),
            task("B", ("A",)), task("C", ("B",)), task("D"),
        ]}
        self.write_plan()

    def write_plan(self):
        self.plan_path.write_text(json.dumps(self.plan, ensure_ascii=False), encoding="utf-8")

    def snapshot(self):
        return load_plan(self.project, str(self.plan_path))

    def check(self, snapshot=None, **changes):
        args = {"project": self.project, "observation": snapshot or self.snapshot(), "task_id": "A",
                "label": "pkg/core.py", "policy_path": str(self.policy), "original_path": str(self.original),
                "candidate_path": str(self.candidate)}
        return check_task(**(args | changes))

    def accepted_a(self):
        a = self.plan["tasks"][0]
        a["assignment_id"] = "run-a"
        row = inspect_plan(self.plan)["tasks"][0]
        a["result"] = {"input_revision": row["input_revision"], "definition_revision": row["definition_revision"],
                       "assignment_id": "run-a", "artifact_sha256": "f" * 64, "tree": "a" * 40,
                       "author": "builder", "reference": str(self.root / "DO_NOT_READ")}
        a["review"] = {key: a["result"][key] for key in ("input_revision", "assignment_id", "artifact_sha256", "tree")}
        a["review"].update(reviewer="reviewer", decision="accepted")
        self.write_plan()

    def draft(self, task_id="A", snapshot=None):
        return prepare_observed_draft(self.project, snapshot or self.snapshot(), task_id)

    def accept_task(self, key):
        definition = next(item for item in self.plan["tasks"] if item["id"] == key)
        definition["assignment_id"] = "run-" + key
        row = next(item for item in inspect_plan(self.plan)["tasks"] if item["id"] == key)
        pins = {"input_revision": row["input_revision"], "assignment_id": definition["assignment_id"],
                "artifact_sha256": "a" * 64, "tree": "b" * 40}
        definition["result"] = {**pins, "definition_revision": row["definition_revision"], "author": "private-author",
                                "reference": "DO-NOT-READ-REFERENCE"}
        definition["review"] = {**pins, "reviewer": "private-reviewer", "decision": "accepted"}
        self.write_plan()

    def test_observed_manual_draft_ordinary_waiting_and_independent_tasks(self):
        a = self.plan["tasks"][0]
        a.update(goal="Проверить контракт", constraints=["Только выбранная область"],
                 inputs={"declared": "DO-NOT-COPY-INPUT"})
        self.write_plan()
        snapshot = self.snapshot()
        from project_controller import project_plan_view
        before = self.plan_path.read_bytes()
        with (patch("project_controller.project_plan_view.read_local_bytes", wraps=project_plan_view.read_local_bytes) as read,
              patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
              patch("socket.create_connection", side_effect=AssertionError("unexpected network")),
              patch("pathlib.Path.iterdir", side_effect=AssertionError("unexpected scan"))):
            value = self.draft(snapshot=snapshot)
        read.assert_called_once()
        self.assertEqual(value.reason, "local_plan_for_manual_copy")
        self.assertEqual(value.authorization, "not_evaluated")
        self.assertEqual(value.plan_digest, snapshot.digest)
        self.assertIn("Проверить контракт", value.text)
        self.assertIn("engineer", value.text)
        self.assertIn("Criterion A", value.text)
        self.assertIn("pkg/core.py", value.text)
        self.assertIn("Только выбранная область", value.text)
        self.assertIn("разрешение на исполнение не оценено", value.text)
        self.assertNotIn("DO-NOT-COPY", value.text)
        self.assertNotIn("Goal B", value.text)
        self.assertLessEqual(len(value.text.encode("utf-8")), 8192)
        waiting = self.draft("B", snapshot)
        self.assertIsNone(waiting.text)
        self.assertEqual(waiting.reason, "dependency_unaccepted")
        self.assertIn("A", waiting.explanation)
        self.assertIsNotNone(self.draft("D", snapshot).text)
        self.assertEqual(self.plan_path.read_bytes(), before)

    def test_declared_accepted_predecessor_is_not_independent_review(self):
        self.plan["tasks"][0]["inputs"] = {"declared": "private-input"}
        self.accept_task("A")
        value = self.draft("B")
        self.assertEqual(value.reason, "local_plan_for_manual_copy")
        self.assertIn("Зависимости: A", value.text)
        self.assertIn("заявлена в плане", value.text)
        self.assertIn("независимо не проверена", value.text)
        for private in ("private-input", "private-author", "private-reviewer", "DO-NOT-READ", "a" * 64):
            self.assertNotIn(private, value.text)
        self.assertEqual(self.draft("A").reason, "accepted_in_plan")
        self.assertIsNone(self.draft("A").text)

    def test_declared_requirements_block_ordinary_draft_even_partial_malformed_or_transitive(self):
        a = self.plan["tasks"][0]
        for inputs, requirement in (({"quality_policy": "malformed"}, "качества"),
                                    ({"quality_original": None}, "качества"),
                                    ({"ci_repository": "malformed"}, "CI"),
                                    ({"ci_policy": None}, "CI")):
            with self.subTest(inputs=inputs):
                a["inputs"] = inputs
                self.write_plan()
                value = self.draft()
                self.assertIsNone(value.text)
                self.assertEqual(value.reason, "declared_requirements")
                self.assertIn(requirement, value.explanation)
                self.assertIn("A", value.explanation)
                self.assertNotIn("malformed", value.explanation)
                self.assertIsNotNone(self.draft("D").text)
        a["inputs"] = {"quality_policy": "malformed", "ci_branch": "private-branch"}
        self.accept_task("A")
        self.accept_task("B")
        self.assertEqual(self.snapshot().tasks[2].action, "prepare")
        for key in ("B", "C"):
            with self.subTest(task=key):
                value = self.draft(key)
                self.assertIsNone(value.text)
                self.assertEqual(value.reason, "declared_requirements")
                self.assertIn("A", value.explanation)
                self.assertIn("качества", value.explanation)
                self.assertIn("CI", value.explanation)
                self.assertNotIn("private-branch", value.explanation)

    def test_unavailable_old_states_unsafe_text_and_large_copy(self):
        a = self.plan["tasks"][0]
        a["inputs"] = {"declared": None}
        self.write_plan()
        self.assertEqual(self.draft().reason, "unknown_input")
        a["inputs"] = {}
        a["assignment_id"] = "job"
        self.write_plan()
        self.assertEqual(self.draft().reason, "dispatch_unconfirmed")
        self.accept_task("A")
        review = a.pop("review")
        self.write_plan()
        self.assertEqual(self.draft().reason, "acceptance_unconfirmed")
        a["review"] = review | {"decision": "reviewed"}
        self.write_plan()
        self.assertEqual(self.draft().reason, "acceptance_unconfirmed")
        a["goal"] += " changed"
        self.write_plan()
        self.assertEqual(self.draft().reason, "stale_result")
        for key in ("assignment_id", "result", "review"):
            a.pop(key)
        a["goal"] = "first line\nsecond line"
        self.write_plan()
        unsafe = self.draft()
        self.assertIsNone(unsafe.text)
        self.assertEqual(unsafe.reason, "unsafe_copy_content")
        a["goal"] = "goal"
        a["criteria"] = ["x" * 512] * 32
        self.write_plan()
        oversized = self.draft()
        self.assertIsNone(oversized.text)
        self.assertEqual(oversized.reason, "draft_too_large")

    def test_localized_copy_has_its_own_byte_cap_without_changing_canonical_limit(self):
        from project_controller.manual_draft import (
            DRAFT_MAX_BYTES,
            compact_json,
            prepare_manual_draft,
        )
        a = self.plan["tasks"][0]
        a.update(inputs={}, goal="x", criteria=["x" * 480] * 16)
        probe = {"project": self.plan["project"], **{key: a[key] for key in (
            "id", "role", "goal", "criteria", "scope", "constraints")}, "input_revision": "a" * 64}
        a["goal"] += "x" * (DRAFT_MAX_BYTES - len(compact_json(probe).encode("utf-8")))
        self.write_plan()
        inspected = inspect_plan(self.plan)
        canonical = prepare_manual_draft(self.plan, inspected, "A", inspected["tasks"][0]["input_revision"])
        self.assertEqual(canonical["status"], "prepared")
        self.assertEqual(len(compact_json(canonical["draft"]).encode("utf-8")), DRAFT_MAX_BYTES)
        local = self.draft()
        self.assertIsNone(local.text)
        self.assertEqual(local.reason, "draft_too_large")

    def test_observed_draft_rechecks_exact_path_and_project(self):
        observation = self.snapshot()
        other = self.store.add_project(str(self.other))
        with self.assertRaises(PlanViewError):
            prepare_observed_draft(other, observation, "A")
        self.plan_path.write_bytes(self.plan_path.read_bytes() + b" ")
        with self.assertRaises(PlanViewError):
            self.draft(snapshot=observation)

    def test_graph_advice_is_plan_only_and_independent_task_remains_available(self):
        with (patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
              patch("socket.create_connection", side_effect=AssertionError("unexpected network")),
              patch("pathlib.Path.iterdir", side_effect=AssertionError("unexpected project scan"))):
            observation = self.snapshot()
        self.assertEqual(observation.logical_project, "declared-demo")
        self.assertEqual(observation.project_id, self.project.id)
        self.assertEqual(observation.digest, digest(self.plan_path.read_bytes()))
        rows = {item.id: item for item in observation.tasks}
        self.assertEqual((rows["A"].action, rows["D"].action), ("prepare", "prepare"))
        self.assertEqual((rows["B"].action, rows["B"].dependencies), ("wait", ("A",)))
        self.assertEqual((rows["C"].action, rows["C"].dependencies), ("wait", ("B",)))
        self.assertIn("проверки и запуск не разрешены", rows["A"].explanation)
        self.assertIn("A", rows["B"].explanation)
        self.assertEqual(rows["A"].criteria, ("Criterion A",))
        self.assertEqual(rows["A"].scope, ("pkg/core.py",))

    def test_alleged_accepted_result_cannot_authorize_and_reference_is_not_opened(self):
        self.plan["tasks"][0]["criteria"] = ["CI green (заявлено в плане)"]
        self.accepted_a()
        rows = {item.id: item for item in self.snapshot().tasks}
        self.assertEqual(rows["A"].action, "none")
        self.assertIn("независимо не проверено", rows["A"].explanation)
        self.assertEqual(rows["B"].action, "prepare")
        self.assertIn("запуск не разрешены", rows["B"].explanation)
        result = self.check()
        self.assertEqual(result.report["acceptance"], "not_evaluated")
        self.assertFalse(result.prior_result_matches)
        self.assertIn("не проверяется", result.explanation)
        self.candidate.write_bytes(b"import pkg.ui\n")
        result = self.check()
        self.assertEqual(result.report["verdict"], "rejected")
        self.assertEqual(result.report["acceptance"], "not_evaluated")
        self.assertIn("STOP", result.explanation)

    def test_actual_static_result_rejected_clear_and_unverified(self):
        observation = self.snapshot()
        for source, verdict, marker in ((b"import pkg.ui\n", "rejected", "STOP"),
                                        (b"import pkg.domain\n", "clear", "нарушений не выявило"),
                                        (b"def (\n", "unverified", "RECHECK")):
            with self.subTest(verdict=verdict):
                self.candidate.write_bytes(source)
                with (patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
                      patch("socket.create_connection", side_effect=AssertionError("unexpected network")),
                      patch("pathlib.Path.iterdir", side_effect=AssertionError("unexpected scan"))):
                    result = self.check(observation)
                self.assertEqual(result.report["verdict"], verdict)
                self.assertEqual(result.report["candidate_sha256"], digest(source))
                self.assertEqual(result.report["acceptance"], "not_evaluated")
                self.assertIn(marker, result.explanation)
                self.assertEqual(result.task_id, "A")
                self.assertEqual(result.plan_digest, observation.digest)

    def test_invalid_plan_unknown_input_and_stale_review_are_not_accepted(self):
        for bad in (b'{"schema_version":1,"schema_version":1}', b"x",
                    json.dumps({"schema_version": 1, "project": "demo", "tasks": [task("A", ("B",)), task("B", ("A",))]}).encode(),
                    json.dumps({"schema_version": 1, "project": "demo", "tasks": [task("A"), task("A")]}).encode(),
                    json.dumps({"schema_version": 1, "project": "demo", "tasks": [task("A", ("missing",))]}).encode(),
                    b" " * (256 * 1024 + 1)):
            with self.subTest(bad=bad[:30]):
                self.plan_path.write_bytes(bad)
                with self.assertRaises(PlanViewError):
                    self.snapshot()
        self.plan["tasks"][0]["inputs"]["unknown"] = None
        self.write_plan()
        unknown = self.snapshot()
        self.assertEqual(unknown.tasks[0].reason, "unknown_input")
        with (patch("project_controller.project_plan_view.read_local_bytes", side_effect=AssertionError("unknown input")),
              self.assertRaises(PlanViewError)):
            self.check(unknown)
        self.plan["tasks"][0]["inputs"].pop("unknown")
        self.accepted_a()
        self.plan["tasks"][0]["review"]["reviewer"] = "builder"
        self.write_plan()
        self.assertEqual(self.snapshot().tasks[0].reason, "review_mismatch")
        self.plan["tasks"][0]["goal"] = "changed"
        self.write_plan()
        self.assertEqual(self.snapshot().tasks[0].reason, "stale_result")

    def test_wrong_project_scope_path_pins_and_bounds_fail_closed(self):
        observation = self.snapshot()
        alternate = self.store.add_project(str(self.other))
        (self.other / "outside.py").write_text("outside")
        for changed in ({"project": alternate}, {"label": "../outside.py"}, {"label": "pkg/missing.py"},
                        {"candidate_path": str(self.original)}, {"original_path": str(self.other / "outside.py")},
                        {"policy_path": "//server/share/a"}):
            with self.subTest(changed=changed), self.assertRaises(PlanViewError):
                self.check(observation, **changed)
        self.policy.write_bytes(b"not pinned")
        with self.assertRaises(PlanViewError):
            self.check(observation)
        self.policy.write_bytes(POLICY)
        self.candidate.write_bytes(b"x" * (64 * 1024 + 1))
        with self.assertRaises(PlanViewError):
            self.check(observation)

    def test_policy_original_and_candidate_each_respect_byte_limits(self):
        for file, pin, size in ((self.policy, "quality_policy", 16 * 1024 + 1),
                                (self.original, "quality_original", 64 * 1024 + 1),
                                (self.candidate, None, 64 * 1024 + 1)):
            with self.subTest(file=file.name):
                old = file.read_bytes()
                value = b"x" * size
                file.write_bytes(value)
                if pin:
                    self.plan["tasks"][0]["inputs"][pin] = digest(value)
                self.write_plan()
                with self.assertRaises(PlanViewError):
                    self.check()
                file.write_bytes(old)
                if pin:
                    self.plan["tasks"][0]["inputs"][pin] = digest(old)
                self.write_plan()

    def test_reparse_leaf_is_rejected_before_byte_read(self):
        real_stat = os.lstat

        def redirected(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if Path(path).name == self.plan_path.name:
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink, st_ino=info.st_ino,
                                       st_dev=info.st_dev, st_size=info.st_size, st_mtime_ns=info.st_mtime_ns,
                                       st_ctime_ns=info.st_ctime_ns,
                                       st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info

        with (patch("project_controller.project_plan_view.os.lstat", side_effect=redirected),
              patch("project_controller.project_plan_view.read_local_bytes", side_effect=AssertionError("redirected read")),
              self.assertRaises(PlanViewError)):
            self.snapshot()

    def test_outside_plan_and_redirected_parent_never_reach_reader(self):
        outside = self.other / "outside.json"
        outside.write_bytes(self.plan_path.read_bytes())
        redirect = self.folder / "redirect"
        try:
            redirect.symlink_to(self.other, target_is_directory=True)
        except (OSError, NotImplementedError):
            redirect.write_text("non-directory fixture")
        for path in (str(outside), str(redirect / "outside.json"), "//server/share/plan.json",
                     str(self.folder / ".." / self.other.name / "outside.json")):
            with (self.subTest(path=path), patch("project_controller.project_plan_view.read_local_bytes",
                                                side_effect=AssertionError("unsafe path read")),
                  self.assertRaises(PlanViewError)):
                load_plan(self.project, path)

    def test_path_change_detected_before_read_does_not_open_file(self):
        from project_controller import project_plan_view

        real_stat = project_plan_view._stat_leaf
        real_read = project_plan_view.read_local_bytes
        for change in ("different_identity", "missing_path"):
            with self.subTest(change=change):
                observations = []

                def changed_metadata(*args, change=change, observations=observations):
                    stamp = real_stat(*args)
                    observations.append(stamp)
                    if len(observations) == 2:
                        if change == "missing_path":
                            raise FileNotFoundError("Selected path moved")
                        return replace(stamp, inode=stamp.inode + 1)
                    return stamp

                with (patch("project_controller.project_plan_view._stat_leaf", side_effect=changed_metadata),
                      patch("project_controller.project_plan_view.read_local_bytes", wraps=real_read) as reader,
                      self.assertRaises(PlanViewError)):
                    self.snapshot()
                self.assertEqual(len(observations), 2)
                reader.assert_not_called()
        self.assertEqual(self.snapshot().digest, digest(self.plan_path.read_bytes()))

    def test_root_replaced_or_plan_changed_including_same_bytes_requires_refresh(self):
        observation = self.snapshot()
        old = self.plan_path.with_suffix(".old")
        self.plan_path.rename(old)
        self.plan_path.write_bytes(old.read_bytes())
        with self.assertRaises(PlanViewError):
            self.check(observation)
        refreshed = refresh_plan(self.project, observation)
        self.assertEqual(refreshed.digest, observation.digest)
        self.folder.rename(self.root / "Moved")
        self.folder.mkdir()
        with (patch("project_controller.project_plan_view.read_local_bytes", side_effect=AssertionError("wrong root")),
              self.assertRaises(PlanViewError)):
            refresh_plan(self.project, refreshed)

    def test_plan_changes_during_quality_evaluation_discard_result(self):
        observation = self.snapshot()
        from project_controller import project_plan_view

        actual = project_plan_view.evaluate_quality_file

        def change(*args, **kwargs):
            result = actual(*args, **kwargs)
            self.plan["tasks"][0]["goal"] = "modified during evaluation"
            self.write_plan()
            return result

        with (patch("project_controller.project_plan_view.evaluate_quality_file", side_effect=change),
              self.assertRaises(PlanViewError)):
            self.check(observation)

    def test_candidate_changed_during_evaluation_invalidates_the_result(self):
        observation = self.snapshot()
        from project_controller import project_plan_view

        actual = project_plan_view.evaluate_quality_file

        def change(*args, **kwargs):
            result = actual(*args, **kwargs)
            self.candidate.write_bytes(b"import pkg.ui # altered")
            return result

        with (patch("project_controller.project_plan_view.evaluate_quality_file", side_effect=change),
              self.assertRaises(PlanViewError)):
            self.check(observation)

    def test_renamed_parent_never_reads_replacement_candidate_bytes(self):
        observation = self.snapshot()
        from project_controller import project_plan_view

        real_read = project_plan_view.read_local_bytes
        initial = self.candidate.read_bytes()
        outside = self.other / "replacement"
        outside.mkdir()
        (outside / self.candidate.name).write_bytes(b"PRIVATE OUTSIDE SENTINEL")
        moved = self.other / "moved"
        attempted = []
        moved_parent = []

        def race(path, limit, **kwargs):
            if Path(path).name == self.candidate.name and not attempted:
                attempted.append(True)
                try:
                    self.candidate.parent.rename(moved)
                except OSError:
                    pass  # Windows holds read-only handles denying directory rename.
                else:
                    moved_parent.append(True)
                    try:
                        self.candidate.parent.symlink_to(outside, target_is_directory=True)
                    except (OSError, NotImplementedError):
                        self.candidate.parent.mkdir()
                        self.candidate.write_bytes(b"PRIVATE OUTSIDE SENTINEL")
                data = real_read(path, limit, **kwargs)
                self.assertEqual(data, initial)
                return data
            return real_read(path, limit, **kwargs)

        with patch("project_controller.project_plan_view.read_local_bytes", side_effect=race):
            try:
                result = self.check(observation)
            except PlanViewError:
                self.assertTrue(moved_parent)
            else:
                self.assertFalse(moved_parent)
                self.assertEqual(result.report["candidate_sha256"], digest(initial))
        self.assertEqual(attempted, [True])
        self.assertEqual((outside / self.candidate.name).read_bytes(), b"PRIVATE OUTSIDE SENTINEL")

    def test_unrenderable_plan_text_does_not_reach_widget_callbacks(self):
        self.plan["tasks"][0]["goal"] = "\ud800"
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf-8")
        with self.assertRaises(PlanViewError):
            self.snapshot()

    def test_hardlinked_plan_is_rejected_if_filesystem_supports_links(self):
        linked = self.folder / "link.json"
        try:
            os.link(self.plan_path, linked)
        except (OSError, NotImplementedError):
            linked.mkdir()  # Still exercise the non-regular file guard without skipping.
        with self.assertRaises(PlanViewError):
            self.snapshot() if linked.is_file() else load_plan(self.project, str(linked))

    def test_missing_plan_is_not_implicitly_discovered_or_created(self):
        absent = self.folder / "absent.json"
        with self.assertRaises(PlanViewError):
            load_plan(self.project, str(absent))
        self.assertFalse(absent.exists())
        self.assertEqual(self.store.conversations(self.project.id).items, ())
