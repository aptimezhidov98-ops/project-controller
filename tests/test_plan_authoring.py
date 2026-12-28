"""Author definitions through the real v1 contract; publish only explicit new plans."""

import hashlib
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from workspace_sqlite_fixture import require_explicit_sqlite_close

from project_controller import project_plan_view
from project_controller.plan_authoring import (
    PlanDraft,
    TaskDefinition,
    copy_plan,
    serialize_plan,
)
from project_controller.project_plan_save import save_plan
from project_controller.project_plan_view import PlanViewError, load_plan
from project_controller.task_plan import inspect_plan, read_snapshot
from project_controller.workspace_store import WorkspaceStore


class PlanAuthoringTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        require_explicit_sqlite_close(self)
        root = Path(temporary.name).resolve()
        self.folder = root / 'Проект A'
        self.folder.mkdir()
        self.other = root / 'Проект B'
        self.other.mkdir()
        self.store = WorkspaceStore(root / 'data')
        self.project = self.store.add_project(str(self.folder))
        self.target = self.folder / 'Новый план.json'
        self.a = TaskDefinition('T1', 'Написать тест\nСохранить смысл', 'engineer', ('Критерий А',),
                                scope=('pkg/core.py',), constraints=('Только локально',))
        self.b = TaskDefinition('T2', 'Проверить', 'qa', ('Проверка',), depends_on=('T1',))
        self.draft = PlanDraft(self.project.id, (self.a, self.b))

    def save(self, draft=None, path=None, **kwargs):
        return save_plan(self.project, draft or self.draft, str(path or self.target), **kwargs)

    def test_explicit_new_plan_reopens_with_existing_v1_graph_and_exact_unicode(self):
        with (patch('subprocess.Popen', side_effect=AssertionError('unexpected process')),
              patch('socket.create_connection', side_effect=AssertionError('unexpected network')),
              patch('pathlib.Path.iterdir', side_effect=AssertionError('unexpected scan'))):
            snapshot = self.save()
        self.assertEqual(self.target.read_bytes(), serialize_plan(self.draft))
        self.assertEqual(snapshot.digest, hashlib.sha256(self.target.read_bytes()).hexdigest())
        self.assertEqual(snapshot.project_id, self.project.id)
        self.assertEqual(snapshot.relative_path, self.target.name)
        self.assertEqual(snapshot.logical_project, self.project.id)
        self.assertEqual([task.action for task in snapshot.tasks], ['prepare', 'wait'])
        inspected = inspect_plan(read_snapshot(str(self.target)))
        self.assertEqual([row['stage'] for row in inspected['tasks']], ['ready', 'blocked'])
        self.assertEqual(read_snapshot(str(self.target))['tasks'][0]['goal'], self.a.goal)
        self.assertEqual(load_plan(self.project, str(self.target)).digest, snapshot.digest)
        self.assertEqual(self.store.conversations(self.project.id).items, ())
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def test_declared_unknown_input_and_versions_are_preserved(self):
        draft = replace(self.draft, tasks=(replace(self.a, inputs=(('quality_policy', 'a' * 64), ('input', None))), self.b))
        snapshot = self.save(draft)
        self.assertEqual(snapshot.tasks[0].reason, 'unknown_input')
        self.assertEqual(snapshot.tasks[0].policy_pin, 'a' * 64)
        self.assertEqual(read_snapshot(str(self.target))['tasks'][0]['inputs'], {'input': None, 'quality_policy': 'a' * 64})

    def test_ci_declaration_adds_only_three_inputs_and_preserves_old_quality_and_multiline(self):
        from project_controller.plan_authoring import declare_ci_requirements

        old = replace(self.a, inputs=(("quality_policy", "a"*64), ("quality_mode", "python_regular_change_set_v1"),
                                      ("quality_base_commit", None), ("declared", "one=version\ncontinued"), ("unknown", None)))
        ids = ("workflow / test", "Build", "build", "тест")
        expected_policy = hashlib.sha256(
            b'["Build","build","workflow / test","\\u0442\\u0435\\u0441\\u0442"]').hexdigest()
        with (patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
              patch("socket.create_connection", side_effect=AssertionError("unexpected network"))):
            amended = declare_ci_requirements(old, "owner/repo", "release/main", ids)
        self.assertEqual(amended, replace(old, inputs=old.inputs + (
            ("ci_repository", "owner/repo"), ("ci_branch", "release/main"), ("ci_policy", expected_policy))))
        self.assertEqual(amended.inputs[:len(old.inputs)], old.inputs)
        self.assertFalse(self.target.exists())
        self.save(replace(self.draft, tasks=(amended, self.b)))
        self.assertEqual(read_snapshot(str(self.target))["tasks"], [amended.document(), self.b.document()])

    def test_ci_declaration_refuses_conflicts_limits_and_invalid_target(self):
        from project_controller.plan_authoring import declare_ci_requirements

        for key in ("ci_repository", "ci_branch", "ci_policy", "ci_future"):
            old = replace(self.a, inputs=((key, None),))
            with self.subTest(key=key), self.assertRaises(PlanViewError):
                declare_ci_requirements(old, "owner/repo", "main", ("tests",))
            self.assertEqual(old.inputs, ((key, None),))
        last = replace(self.a, inputs=tuple((f"v{i}", "known") for i in range(29)))
        self.assertEqual(len(declare_ci_requirements(last, "owner/repo", "main", ("tests",)).inputs), 32)
        old = replace(self.a, inputs=tuple((f"v{i}", "known") for i in range(30)))
        with self.assertRaises(PlanViewError):
            declare_ci_requirements(old, "owner/repo", "main", ("tests",))
        for repo, branch, ids in (("bad", "main", ("tests",)), (" owner/repo", "main", ("tests",)),
                                  ("owner/repo", "", ("tests",)), ("owner/repo", "refs/../alias", ("tests",)),
                                  ("owner/repo", "main ", ("tests",)), ("owner/repo", "x"*129, ("tests",)),
                                  ("owner/repo", "main", ("tests", "tests")), ("owner/repo", "main", ("",))):
            with self.subTest(repo=repo, branch=branch, ids=ids), self.assertRaises(PlanViewError):
                declare_ci_requirements(self.a, repo, branch, ids)
        self.assertEqual(self.a.inputs, ())
        self.assertFalse(self.target.exists())

    def test_manual_review_options_exact_limits_and_reserved_keys_preserve_definitions(self):
        from project_controller.plan_authoring import configure_manual_review_options
        from project_controller.task_plan import repair_budget

        open_task = replace(self.a, inputs=(("quality_mode", "python_regular_change_set_v1"),
                                            ("declared", "version=one\ncontinued"), ("unknown", None)))
        zero = configure_manual_review_options(open_task, 0, True)
        self.assertEqual(zero, replace(open_task, inputs=open_task.inputs + (
            ("manual_repair_limit_v1", "0"), ("manual_criteria_review_v1", "all"))))
        eight = configure_manual_review_options(zero, 8, True)
        self.assertEqual(eight.inputs, open_task.inputs + (("manual_repair_limit_v1", "8"), ("manual_criteria_review_v1", "all")))
        self.assertEqual(configure_manual_review_options(eight, None, False), open_task)
        self.assertEqual(configure_manual_review_options(open_task, None, False), open_task)
        interleaved = replace(open_task, inputs=(("manual_repair_limit_v1", "1"), open_task.inputs[0],
                                                 ("manual_criteria_review_v1", "all"), *open_task.inputs[1:]))
        self.assertEqual(configure_manual_review_options(interleaved, 8, True).inputs,
                         (("manual_repair_limit_v1", "8"), open_task.inputs[0], ("manual_criteria_review_v1", "all"), *open_task.inputs[1:]))
        self.assertEqual(configure_manual_review_options(interleaved, None, False), open_task)
        self.assertEqual(open_task.inputs, (("quality_mode", "python_regular_change_set_v1"),
                                            ("declared", "version=one\ncontinued"), ("unknown", None)))
        for amended, limit in ((zero, 0), (eight, 8)):
            document = json.loads(serialize_plan(replace(self.draft, tasks=(amended, self.b))))
            inspect_plan(document)
            self.assertEqual(document["tasks"][0], amended.document())
            self.assertEqual(repair_budget(document["tasks"][0]), {"limit": limit, "used": 0, "remaining": limit,
                             "scope": "selected_plan_lineage_only", "global_attempts": "not_evaluated"})
        ordinary = configure_manual_review_options(self.a, 0, False)
        self.assertEqual(ordinary.inputs, (("manual_repair_limit_v1", "0"),))
        inspect_plan(json.loads(serialize_plan(replace(self.draft, tasks=(ordinary, self.b)))))
        self.assertFalse(self.target.exists())

    def test_manual_review_options_refuse_invalid_values_quality_prerequisite_and_full_inputs(self):
        from project_controller.plan_authoring import configure_manual_review_options
        from project_controller.task_plan import MAX_ENTRIES

        regular = replace(self.a, inputs=(("quality_mode", "python_regular_change_set_v1"),))
        for limit in (-1, 9, True, 1.0, "1"):
            with self.subTest(limit=limit), self.assertRaises(PlanViewError):
                configure_manual_review_options(regular, limit, False)
        for all_criteria in (None, "all", 1):
            with self.subTest(all_criteria=all_criteria), self.assertRaises(PlanViewError):
                configure_manual_review_options(regular, None, all_criteria)
        for task in (self.a, replace(self.a, inputs=(("quality_mode", "legacy"),)), replace(regular, criteria=()),
                     replace(regular, inputs=regular.inputs + regular.inputs)):
            with self.subTest(task=task), self.assertRaises(PlanViewError):
                configure_manual_review_options(task, 1, True)
        full = replace(regular, inputs=regular.inputs + tuple((f"v{i}", "known") for i in range(MAX_ENTRIES - 1)))
        self.assertEqual(configure_manual_review_options(full, None, False), full)
        with self.assertRaises(PlanViewError):
            configure_manual_review_options(full, 0, False)
        room = replace(full, inputs=full.inputs[:-1])
        with self.assertRaises(PlanViewError):
            configure_manual_review_options(room, 0, True)
        limited = configure_manual_review_options(room, 0, False)
        self.assertEqual(len(limited.inputs), MAX_ENTRIES)
        self.assertEqual(configure_manual_review_options(limited, 8, False).inputs,
                         room.inputs + (("manual_repair_limit_v1", "8"),))
        self.assertEqual(configure_manual_review_options(limited, None, True).inputs,
                         room.inputs + (("manual_criteria_review_v1", "all"),))
        self.assertEqual(full.inputs[-1], (f"v{MAX_ENTRIES - 2}", "known"))
        self.assertFalse(self.target.exists())

    def test_invalid_definitions_rejected_before_temp_or_target_write(self):
        cases = (
            replace(self.draft, tasks=()), replace(self.draft, logical_project='не ASCII'),
            replace(self.draft, tasks=(replace(self.a, criteria=()),)),
            replace(self.draft, tasks=(replace(self.a, id='invalid id'),)),
            replace(self.draft, tasks=(self.a, self.a)),
            replace(self.draft, tasks=(replace(self.a, depends_on=('T2',)), self.b)),
            replace(self.draft, tasks=(replace(self.a, depends_on=('missing',)),)),
            replace(self.draft, tasks=(replace(self.a, inputs=(('one', 'a'), ('one', None))),)),
            replace(self.draft, tasks=(replace(self.a, goal='\ud800'),)),
            replace(self.draft, tasks=(replace(self.a, goal='x' * 513),)),
            replace(self.draft, tasks=tuple(replace(self.a, id=f'T{i}', criteria=('я' * 512,) * 32)
                                           for i in range(1, 129))),
        )
        for draft in cases:
            with self.subTest(draft=str(draft)[:100]), self.assertRaises(PlanViewError):
                self.save(draft)
            self.assertEqual(list(self.folder.iterdir()), [])

    def source(self):
        source = self.folder / 'Исходный план.json'
        document = json.loads(serialize_plan(replace(self.draft, tasks=(replace(self.a, inputs=(('pin', 'rev-1'),)), self.b))))
        a, b = document['tasks']
        a['assignment_id'] = 'attempt-a'
        row = inspect_plan(document)['tasks'][0]
        a['result'] = {'assignment_id': 'attempt-a', 'definition_revision': row['definition_revision'],
                       'input_revision': row['input_revision'], 'artifact_sha256': 'a' * 64, 'tree': 'b' * 40,
                       'author': 'builder', 'reference': 'not opened'}
        a['review'] = {key: a['result'][key] for key in ('assignment_id', 'input_revision', 'artifact_sha256', 'tree')}
        a['review'].update(reviewer='reviewer', decision='accepted')
        b['assignment_id'] = 'attempt-b'
        source.write_bytes(json.dumps(document, ensure_ascii=False).encode('utf-8'))
        return source, load_plan(self.project, str(source)), document

    def test_edit_copy_strips_every_assignment_result_and_review_without_changing_original(self):
        source, observation, original = self.source()
        before = source.read_bytes()
        with patch('project_controller.project_plan_view.read_local_bytes', wraps=project_plan_view.read_local_bytes) as reader:
            draft = copy_plan(self.project, observation)
        self.assertEqual(reader.call_count, 1)
        self.assertEqual(draft.tasks[0].inputs, (('pin', 'rev-1'),))
        snapshot = self.save(draft, source=observation)
        copied = read_snapshot(str(self.target))
        for old, new in zip(original['tasks'], copied['tasks']):
            self.assertEqual(new, {k: v for k, v in old.items() if k not in ('assignment_id', 'result', 'review')})
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([task.action for task in snapshot.tasks], ['prepare', 'wait'])
        self.assertEqual(snapshot.tasks[0].claimed_artifact, None)

    def test_changed_source_before_copy_or_save_requires_refresh(self):
        source, observation, _ = self.source()
        draft = copy_plan(self.project, observation)
        source.write_bytes(source.read_bytes() + b' ')
        with self.assertRaises(PlanViewError):
            copy_plan(self.project, observation)
        with self.assertRaises(PlanViewError):
            self.save(draft, source=observation)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.folder.iterdir()), [source])

    def test_filename_collision_and_outside_or_subdirectory_are_refused(self):
        self.target.write_bytes(b'old file')
        child = self.folder / 'child'
        child.mkdir()
        for path in (self.target, self.other / 'new.json', child / 'new.json', self.folder / 'wrong.py'):
            with self.subTest(path=path), self.assertRaises(PlanViewError):
                self.save(path=path)
        self.assertEqual(self.target.read_bytes(), b'old file')
        self.assertEqual(set(self.folder.iterdir()), {child, self.target})
        self.assertEqual(list(child.iterdir()), [])
        self.assertEqual(list(self.other.iterdir()), [])

    def test_failed_flush_removes_only_created_temp_and_reports_no_success(self):
        sibling = self.folder / 'keep.txt'
        sibling.write_bytes(b'leave unchanged')
        with (patch('project_controller.project_plan_save.os.fsync', side_effect=OSError('ordinary disk failure')),
              self.assertRaises(PlanViewError)):
            self.save()
        self.assertEqual(list(self.folder.iterdir()), [sibling])
        self.assertEqual(sibling.read_bytes(), b'leave unchanged')

    def test_uncertain_after_publication_keeps_file_and_collision_refuses_retry(self):
        with (patch('project_controller.project_plan_save.load_plan', side_effect=PlanViewError('unconfirmed read')),
              self.assertRaisesRegex(PlanViewError, 'не подтверждено')):
            self.save()
        data = self.target.read_bytes()
        self.assertEqual(data, serialize_plan(self.draft))
        self.assertEqual(list(self.folder.iterdir()), [self.target])
        with self.assertRaises(PlanViewError):
            self.save()
        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(load_plan(self.project, str(self.target)).digest, hashlib.sha256(data).hexdigest())

    def test_source_edit_during_save_is_observed_before_publication(self):
        source, observation, _ = self.source()
        draft = copy_plan(self.project, observation)
        sync = os.fsync

        def changed(fd):
            sync(fd)
            source.write_bytes(source.read_bytes() + b" ")

        with (patch('project_controller.project_plan_save.os.fsync', side_effect=changed),
              self.assertRaises(PlanViewError)):
            self.save(draft, source=observation)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.folder.iterdir()), [source])

    def test_filename_created_while_writing_never_gets_overwritten(self):
        sync = os.fsync

        def created(fd):
            sync(fd)
            self.target.write_bytes(b'other newly saved file')

        with (patch('project_controller.project_plan_save.os.fsync', side_effect=created),
              self.assertRaisesRegex(PlanViewError, 'существует')):
            self.save()
        self.assertEqual(self.target.read_bytes(), b'other newly saved file')
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def test_partial_write_failure_cleans_own_temp(self):
        real_write = os.write
        writes = []

        def incomplete(fd, data):
            if writes:
                raise OSError('disk error')
            writes.append(True)
            return real_write(fd, data[:7])

        with (patch('project_controller.project_plan_save.os.write', side_effect=incomplete),
              self.assertRaises(PlanViewError)):
            self.save()
        self.assertEqual(writes, [True])
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_same_bytes_but_unconfirmed_published_identity_is_not_success(self):
        real_load = load_plan

        def changed(project, path):
            observation = real_load(project, path)
            return replace(observation, stamp=replace(observation.stamp, inode=observation.stamp.inode + 1))

        with (patch('project_controller.project_plan_save.load_plan', side_effect=changed),
              self.assertRaisesRegex(PlanViewError, 'не подтверждено')):
            self.save()
        self.assertEqual(self.target.read_bytes(), serialize_plan(self.draft))
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def test_unexpected_post_publish_verification_failure_is_explicitly_uncertain(self):
        with (patch('project_controller.project_plan_save.load_plan', side_effect=RuntimeError('observer stopped')),
              self.assertRaisesRegex(PlanViewError, 'не подтверждено')):
            self.save()
        self.assertEqual(self.target.read_bytes(), serialize_plan(self.draft))
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def test_no_clobber_publication_failure_has_no_automatic_fallback(self):
        operation = 'rename' if os.name == 'nt' else 'link'
        with (patch('project_controller.project_plan_save.os.' + operation, side_effect=PermissionError('not permitted')),
              self.assertRaises(PlanViewError)):
            self.save()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_removed_project_does_not_create_new_directory_or_plan(self):
        self.folder.rename(self.folder.with_name('Moved'))
        with self.assertRaises(PlanViewError):
            self.save()
        self.assertFalse(self.folder.exists())
