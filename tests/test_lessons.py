"""Owner-local immutable regression candidates: no approvals or execution."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import test_diff_coverage as inventory
from lesson_diagnostics_fixture import lesson_cli
from test_plan_local import run_cli

from project_controller import git_change_inventory, lesson_git_scope, project_plan_save
from project_controller.git_change_inventory import LocalGit

_ISOLATED_SUBPROCESS = """
import json, runpy, sys
from pathlib import Path
from project_controller import lesson_git_scope
outer = frozenset(Path(path) for path in json.loads(sys.argv[1]))
exists = lesson_git_scope._exists
lesson_git_scope._exists = lambda path: path not in outer and exists(path)
sys.argv = ["project_controller", *sys.argv[2:]]
runpy.run_module("project_controller", run_name="__main__", alter_sys=True)
"""

_REPO = "Example/Demo"


def canonical(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


@unittest.skipUnless(inventory.GIT, "Git is required for exact local lesson scope")
class LessonRegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        # Hosts can themselves be inside an infrastructure Git marker (e.g.
        # a sandbox's temporary root). Model a clean outside only for fixture
        # operations, never any marker created within a test or a Git boundary.
        exists = lesson_git_scope._exists
        self.outer_markers = frozenset(parent / marker for parent in self.root.parents
                                       for marker in lesson_git_scope._MARKERS if exists(parent / marker))
        if self.outer_markers:
            isolation = patch.object(lesson_git_scope, "_exists", new=lambda path: path not in self.outer_markers and exists(path))
            isolation.start()
            self.addCleanup(isolation.stop)
        self.state = self.root / "lesson-store"
        self.state.mkdir(mode=0o700)
        self.source = self.root / "received.json"
        self.repo = self.repository()
        self.commit = self.repo.commit()
        self.card = {"schema_version": 1, "kind": "regression_lesson_v1", "id": "read-boundary",
                     "proposer": "reviewer-a", "topic": "local-io", "subject": "exact-read",
                     "scope": ["pkg/change.py"], "fix_commit": self.commit,
                     "test_path": "tests/test_scope.py", "test_name": "ScopeTests.test_regression",
                     "condition": "Локальный файл изменён.", "before": "Старое чтение пропускало замену.",
                     "after": "Сверка закрепляет точные байты.", "action": "Перепроверить пин.",
                     "exception": "Нет.", "invalidate_on": "Изменение контракта чтения."}
        self.header = self.state / "lesson-project.json"
        self.stored = self.state / "lesson-read-boundary.json"

    def repository(self):
        repo = inventory.DiffCoverageTests()
        repo.setUp()
        self.addCleanup(repo.doCleanups)
        repo.put("pkg/change.py", b"def f(): return 1\n")
        repo.put("tests/test_scope.py", b"def test_regression(): pass\n")
        return repo

    def flags(self, *extra, state=None, repo=None, label=_REPO):
        return ["lessons", "--state-dir", str(state or self.state), "--repository", str(repo or self.repo.root),
                "--repo", label, *extra]

    def process(self, flags, *, isolate=True):
        if isolate and self.outer_markers:
            command = [sys.executable, "-B", "-c", _ISOLATED_SUBPROCESS,
                       json.dumps(sorted(map(str, self.outer_markers))), *flags]
        else:
            command = [sys.executable, "-B", "-m", "project_controller", *flags]
        return subprocess.run(command, capture_output=True, timeout=20, check=False)

    def call(self, operation, *extra, code=0, **kwargs):
        rc, out, err, self.last_diagnostics = lesson_cli(*self.flags(operation, *extra, **kwargs))
        self.assertEqual((rc, err), (code, ""), out + self.last_diagnostics)
        result = json.loads(out)
        self.assertEqual((result["kind"], result["operation"], result["evidence"], result["authority"]),
                         ("lesson_registry_v1", operation, "unverified", "not_evaluated"))
        self.assertNotIn(str(self.root), out)
        self.assertNotIn(str(self.repo.root), out)
        if operation != "show" or code != 0:
            self.assertNotIn("card", result)
            self.assertNotIn(self.card["condition"], out)
        return result

    def add_flags(self, value=None, *, source=None, data=None, pin=None):
        path = source or self.source
        payload = data if data is not None else canonical(self.card if value is None else value)
        path.write_bytes(payload)
        return ("--file", str(path), "--sha256", pin or sha(payload), "--confirm-sanitized")

    def test_fixture_failure_diagnostics_distinguish_identical_public_statuses(self):
        for error, expected in ((git_change_inventory.GitTimeout("PRIVATE_GIT_DETAIL"), "GitTimeout"),
                                (PermissionError(13, "PRIVATE_FILESYSTEM_DETAIL"), "PermissionError")):
            with self.subTest(error=expected):
                with (patch.object(git_change_inventory, "_run_git", side_effect=error),
                      self.assertRaises(AssertionError) as failure):
                    self.call("init")
                message = str(failure.exception)
                self.assertIn('"status":"unconfirmed"', message)
                self.assertIn('"type": "' + expected + '"', message)
                self.assertIn('"phase": "binding"', message)
                self.assertNotIn("PRIVATE_", message)
                self.assertNotIn(str(self.root), message)
                self.assertFalse(self.header.exists())
        self.assertEqual(self.call("init")["status"], "initialized")

    def test_fixture_failure_diagnostics_capture_actual_git_nonzero_exit(self):
        original = git_change_inventory._run_git
        def unreadable_object(executable, root, args, limit, deadline, **kwargs):
            return original(executable, root, ("cat-file", "blob", "0"*40), limit, deadline, **kwargs)
        with (patch.object(git_change_inventory, "_run_git", unreadable_object),
              self.assertRaises(AssertionError) as failure):
            self.call("init")
        message = str(failure.exception)
        self.assertIn('"status":"unconfirmed"', message)
        observations = json.loads(self.last_diagnostics)
        git_errors = [error for item in observations for error in item["exceptions"]
                      if error.get("process_returncode_after_cleanup") is not None]
        self.assertTrue(git_errors)
        self.assertTrue(all(error["process_returncode_after_cleanup"] != 0
                            and isinstance(error["deadline_remaining_ms_at_catch"], int) for error in git_errors))
        self.assertNotIn(str(self.repo.root), self.last_diagnostics)
        self.assertNotIn("cat-file", self.last_diagnostics)
        self.assertFalse(self.header.exists())

    def test_real_command_without_fixture_isolation_refuses_actual_ancestor_marker(self):
        marker = self.root / ".git"
        marker.write_bytes(b"corrupt gitdir reference\n")
        reported = self.process(self.flags("init"), isolate=False)
        self.assertEqual((reported.returncode, reported.stderr), (4, b""))
        self.assertFalse(self.header.exists())
        marker.unlink()
        reported = self.process(self.flags("init"), isolate=False)
        self.assertEqual((reported.returncode, reported.stderr), (4 if self.outer_markers else 0, b""))
        self.assertEqual(self.header.exists(), not self.outer_markers)

    def test_exact_published_card_and_reopened_process_are_candidate_only(self):
        init = self.call("init")
        header = self.header.read_bytes()
        self.assertEqual(init["project_sha256"], sha(header))
        self.assertEqual(json.loads(header)["repo"], "github.com/example/demo")
        raw = json.dumps(self.card, ensure_ascii=False, indent=2).encode("utf-8")
        args = self.add_flags(data=raw)
        with patch.object(LocalGit, "blob", side_effect=AssertionError("no source bytes")):
            added = self.call("add", *args)
        self.assertEqual(added["status"], "candidate")
        self.assertNotEqual(sha(raw), sha(canonical(self.card)))
        wrapper = json.loads(self.stored.read_bytes())
        self.assertEqual(wrapper, {"schema_version": 1, "kind": "lesson_candidate_v1", "status": "candidate",
                                   "project_sha256": sha(header), "card_sha256": sha(canonical(self.card)),
                                   "card": self.card})
        self.assertEqual(self.stored.read_bytes(), canonical(wrapper))
        result = self.process(self.flags("show", "--id", self.card["id"]))
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        shown = json.loads(result.stdout)
        self.assertEqual((shown["status"], shown["evidence"], shown["card"]), ("candidate", "unverified", self.card))
        self.assertEqual(shown["card_sha256"], wrapper["card_sha256"])
        self.assertEqual(self.source.read_bytes(), raw)
        self.assertEqual(self.header.read_bytes(), header)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["lesson-project.json", "lesson-read-boundary.json"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.header.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.stored.stat().st_mode), 0o600)

    def test_same_declared_label_isolated_by_physical_repository_and_state(self):
        self.call("init")
        self.call("add", *self.add_flags())
        other = self.repository()
        other.put("pkg/change.py", b"def f(): return 2\n")
        second = other.commit()
        other_state = self.root / "second-store"
        other_state.mkdir(mode=0o700)
        self.call("init", state=other_state, repo=other.root)
        self.call("add", *self.add_flags({**self.card, "fix_commit": second}), state=other_state, repo=other.root)
        self.call("show", "--id", self.card["id"], repo=other.root, code=4)
        self.call("show", "--id", self.card["id"], state=other_state, code=4)
        shown = self.call("show", "--id", self.card["id"], state=other_state, repo=other.root)
        self.assertEqual(shown["card"]["fix_commit"], second)
        self.assertEqual(self.call("show", "--id", self.card["id"])["card"], self.card)

    def test_state_outside_repo_existing_private_and_not_redirected(self):
        nested = self.repo.root / "nested-store"
        nested.mkdir(mode=0o700)
        in_state = self.state / "nested-repo"
        in_state.mkdir(mode=0o700)
        shutil.copytree(self.repo.root, in_state, dirs_exist_ok=True)
        self.call("init", state=nested, code=4)
        self.call("init", repo=in_state, code=4)
        self.call("init", state=self.root / "missing", code=4)
        self.call("init", repo=self.repo.root / "pkg", code=4)
        if os.name != "nt":
            self.state.chmod(0o755)
            self.call("init", code=4)
            self.state.chmod(0o700)
            alias = self.root / "alias"
            alias.symlink_to(self.state, target_is_directory=True)
            self.call("init", state=alias, code=4)
        self.assertFalse(self.header.exists())
        self.call("init")
        if os.name != "nt":
            self.header.chmod(0o644)
            self.call("add", *self.add_flags(), code=4)
            self.header.chmod(0o600)
        self.call("add", *self.add_flags())

    def test_binding_does_not_follow_moved_or_replaced_directories(self):
        self.call("init")
        self.call("add", *self.add_flags())
        moved = self.root / "moved-store"
        self.state.rename(moved)
        self.call("show", "--id", self.card["id"], state=moved, code=4)
        self.state.mkdir(mode=0o700)
        for path in moved.iterdir():
            shutil.copy2(path, self.state / path.name)
        self.call("show", "--id", self.card["id"], code=4)
        shutil.rmtree(self.state)
        moved.rename(self.state)
        original = self.repo.root
        parking = tempfile.TemporaryDirectory(dir=original.parent)
        self.addCleanup(parking.cleanup)
        renamed = Path(parking.name) / "moved-fixture"
        original.rename(renamed)
        self.call("show", "--id", self.card["id"], repo=renamed, code=4)
        shutil.copytree(renamed, original)
        self.call("show", "--id", self.card["id"], code=4)

    def test_strict_import_rejects_untrusted_labels_claims_untracked_paths_and_bad_pins(self):
        self.call("init")
        values = ({**self.card, "status": "approved"}, {**self.card, "approval": {"approved": True}},
                  {**self.card, "schema_version": True}, {**self.card, "id": "../../other"},
                  {**self.card, "id": "token"}, {**self.card, "id": "project"}, {**self.card, "proposer": "github_pat_fixture"},
                  {**self.card, "condition": "bad\nline"}, {**self.card, "before": "password=fixture"},
                  {**self.card, "after": "x" * 241}, {**self.card, "scope": ["../escape.py"]},
                  {**self.card, "scope": ["pkg/new.py"]}, {**self.card, "scope": ["pkg/change.py"] * 2},
                  {**self.card, "scope": ["private_keys/demo.py"]}, {**self.card, "test_path": "tests/missing.py"},
                  {**self.card, "test_name": "--not-a-test"}, {**self.card, "fix_commit": "HEAD"},
                  {**self.card, "fix_commit": "0" * 40}, {**self.card, "exception": {"approved": True}})
        for card in values:
            with self.subTest(keys=tuple(card)):
                self.call("add", *self.add_flags(card), code=4)
                self.assertFalse(self.stored.exists())
        duplicate = canonical(self.card)[:-2] + b',"id":"other"}\n'
        for raw in (duplicate, b" " * 4097, b"not json", b"{\xff}"):
            self.call("add", *self.add_flags(data=raw), code=4)
        self.call("add", *self.add_flags(pin="0" * 64), code=4)
        self.assertFalse(self.stored.exists())
        self.call("add", *self.add_flags())

    def test_duplicate_init_and_add_and_corrupt_header_or_card_never_reset_state(self):
        self.call("init")
        self.call("add", *self.add_flags())
        header, card = self.header.read_bytes(), self.stored.read_bytes()
        self.call("init", code=4)
        self.call("add", *self.add_flags({**self.card, "action": "Другой вариант."}), code=4)
        self.assertEqual(self.header.read_bytes(), header)
        self.assertEqual(self.stored.read_bytes(), card)
        for changed in ({**json.loads(card), "status": "approved"}, {**json.loads(card), "schema_version": 2},
                        {**json.loads(card), "card_sha256": "0" * 64}, {**json.loads(card), "project_sha256": "0" * 64}):
            corrupt = canonical(changed)
            self.stored.write_bytes(corrupt)
            self.call("show", "--id", self.card["id"], code=4)
            self.assertEqual(self.stored.read_bytes(), corrupt)
        for corrupt in (b"[]\n", b"null\n", b"1\n", b'"candidate"\n'):
            self.stored.write_bytes(corrupt)
            self.call("show", "--id", self.card["id"], code=4)
            self.assertEqual(self.stored.read_bytes(), corrupt)
        self.stored.write_bytes(card)
        self.header.write_bytes(b"{}")
        self.call("show", "--id", self.card["id"], code=4)
        self.call("init", code=4)
        self.assertEqual(self.header.read_bytes(), b"{}")

    def test_two_competing_adds_do_not_overwrite_or_retry(self):
        self.call("init")
        first = self.add_flags()
        second_card = {**self.card, "action": "Другой независимый вариант."}
        second = self.add_flags(second_card, source=self.root / "second.json")
        def process(extra):
            return self.process(self.flags("add", *extra))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(process, (first, second)))
        self.assertEqual(sorted(result.returncode for result in results), [0, 4])
        self.assertIn(self.call("show", "--id", self.card["id"])["card"], (self.card, second_card))
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["lesson-project.json", "lesson-read-boundary.json"])

    def test_inflight_header_and_source_replacement_invalidate_publication(self):
        self.call("init")
        write = project_plan_save._write_bytes
        for path in (self.header, self.source):
            args = self.add_flags()
            def replace(fd, data, selected=path):
                write(fd, data)
                replacement = selected.with_name("replacement.json")
                replacement.write_bytes(selected.read_bytes())
                if os.name != "nt":
                    replacement.chmod(0o600)
                replacement.replace(selected)
            with self.subTest(path=path.name), patch.object(project_plan_save, "_write_bytes", side_effect=replace):
                self.call("add", *args, code=4)
                self.assertFalse(self.stored.exists())
        self.call("add", *self.add_flags())

    def test_interruption_before_or_after_possible_publish_has_distinct_outcome_no_retry(self):
        self.call("init")
        args = self.add_flags()
        with patch.object(project_plan_save, "_write_bytes", side_effect=KeyboardInterrupt):
            self.assertEqual(run_cli(*self.flags("add", *args))[:2], (130, ""))
        self.assertFalse(self.stored.exists())
        publish = project_plan_save._publish
        def interrupted(*a):
            publish(*a)
            raise KeyboardInterrupt
        with patch.object(project_plan_save, "_publish", side_effect=interrupted) as writes:
            report = self.call("add", *args, code=4)
            writes.assert_called_once()
        self.assertEqual(report["status"], "publication_unconfirmed")
        self.assertEqual(self.call("show", "--id", self.card["id"])["card"], self.card)
        before = self.stored.read_bytes()
        self.call("add", *args, code=4)
        self.assertEqual(before, self.stored.read_bytes())

    def test_invalid_args_and_no_sanitization_confirmation_are_rejected_before_io(self):
        self.call("init")
        flags = self.flags("add", *self.add_flags())
        for bad in (flags[:-1], [*flags, "--confirm-sanitized"], [*flags, "--sha256", "0" * 64],
                    [*flags, "--approval", "PRIVATE-claim"], self.flags("show", "--id", "../PRIVATE-claim"), self.flags("show", "--id", "project")):
            with patch.object(LocalGit, "_check_root", side_effect=AssertionError("unexpected IO")):
                rc, out, err = run_cli(*bad)
            self.assertEqual((rc, out), (2, ""))
            self.assertNotIn("PRIVATE-claim", err)
        self.assertFalse(self.stored.exists())

    def git_at(self, path, *args):
        return subprocess.check_output((inventory.GIT, "-C", str(path), *args), timeout=15).decode().strip()

    def test_each_scope_observation_batches_paths_but_reads_live_worktrees(self):
        repo = LocalGit(str(self.repo.root))
        with patch.object(repo, "_read", wraps=repo._read) as live:
            before = repo.repository_locations()
            linked = self.root / "added-after-binding"
            self.repo.git("worktree", "add", "--detach", str(linked))
            after = repo.repository_locations()
        self.assertEqual(before[:2], after[:2])
        self.assertNotIn(linked, before[2])
        self.assertIn(linked, after[2])
        self.assertEqual([call.args[0][0] for call in live.call_args_list],
                         ["rev-parse", "worktree", "rev-parse", "worktree"])

    def test_bound_repository_checks_real_selected_root_after_core_worktree_changes(self):
        repo = LocalGit(str(self.repo.root))
        repo.repository_locations()
        other = self.root / "other-root"
        other.mkdir()
        self.repo.git("config", "core.worktree", str(other))
        with self.assertRaises(git_change_inventory.InventoryError):
            repo.repository_locations()

    def test_location_records_allow_crlf_but_reject_wrong_shape_type_or_path(self):
        repo = LocalGit(str(self.repo.root))
        expected = repo.repository_locations()
        admin, common, _ = expected
        rows = [b"false", str(admin).encode(), str(common).encode(), str(repo.root).encode()]

        def observe(records, ending=b"\n"):
            live_read = repo._read
            def return_paths(args, limit, **kwargs):
                if "--git-common-dir" in args:
                    return ending.join([*records, b""])
                return live_read(args, limit, **kwargs)
            with patch.object(repo, "_read", side_effect=return_paths):
                return repo.repository_locations()

        self.assertEqual(observe(rows, b"\r\n"), expected)
        for malformed in (rows[:-1], [*rows, b"extra"], [b"true", *rows[1:]], [*rows[:-1], b"relative"],
                          [*rows[:-1], b"/" + b"x"*4096], [*rows[:-1], b""]):
            with self.subTest(path_bytes=len(malformed[-1])), self.assertRaises(git_change_inventory.InventoryError):
                observe(malformed)

    def test_bare_repository_observation_does_not_require_a_working_root(self):
        bare = self.root / "bare-fixture"
        self.repo.git("clone", "--bare", str(self.repo.root), str(bare))
        repo = LocalGit(str(bare))
        with patch.object(repo, "_read", wraps=repo._read) as live:
            self.assertEqual(repo.repository_locations(), (bare, bare, (bare,)))
        self.assertEqual([call.args[0][0] for call in live.call_args_list], ["rev-parse", "worktree"])
        self.assertNotIn("--show-toplevel", live.call_args_list[0].args[0])

    def test_state_cannot_enter_any_git_worktree_or_admin_boundary(self):
        linked, alternate = self.root / "linked", self.root / "alternate"
        self.repo.git("worktree", "add", "--detach", str(linked))
        self.repo.git("worktree", "add", "--detach", str(alternate))
        linked_admin = Path(self.git_at(linked, "rev-parse", "--absolute-git-dir"))
        common_admin = Path(self.git_at(linked, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        separate_parent = self.root / "separate-parent"
        separate_parent.mkdir(mode=0o700)
        separate_admin = separate_parent / "external-git-dir"
        external = self.root / "external-worktree"
        external.mkdir()
        self.git_at(external, "init", "-q", "--separate-git-dir", str(separate_admin))
        for name in ("pkg/change.py", "tests/test_scope.py"):
            path = external / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"pass\n")
        self.git_at(external, "add", "-A")
        self.git_at(external, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "fixture")
        external_commit = self.git_at(external, "rev-parse", "HEAD")
        bare = self.root / "bare.git"
        self.repo.git("clone", "--bare", str(self.repo.root), str(bare))
        from_bare = self.root / "from-bare"
        self.git_at(bare, "worktree", "add", "--detach", str(from_bare))
        unrelated = self.repository()
        unrelated.commit()
        holder = self.root / "contains-linked"
        holder.mkdir(mode=0o700)
        self.repo.git("worktree", "add", "--detach", str(holder / "nested-worktree"))
        cases = ((linked, self.repo.root / "registry-one", self.commit),
                 (linked, alternate / "registry-two", self.commit),
                 (linked, linked_admin / "registry-three", self.commit),
                 (linked, common_admin / "registry-four", self.commit),
                 (external, separate_admin / "registry-five", external_commit),
                 (external, separate_parent, external_commit),
                 (from_bare, bare / "registry-six", self.commit),
                 (linked, unrelated.root / "registry-seven", self.commit),
                 (linked, bare / "registry-eight", self.commit),
                 (self.repo.root, holder, self.commit))
        for repo, state, commit in cases:
            with self.subTest(state=state.name):
                state.mkdir(mode=0o700, exist_ok=True)
                self.call("init", state=state, repo=repo, code=4)
                self.assertFalse((state / "lesson-project.json").exists())
                def physical(path):
                    info = path.stat()
                    return {"path": str(path), "device": str(info.st_dev), "inode": str(info.st_ino)}
                header = state / "lesson-project.json"
                data = canonical({"schema_version": 1, "kind": "lesson_project_v1", "repo": "github.com/example/demo",
                                  "repository": physical(repo), "state": physical(state)})
                header.write_bytes(data)
                if os.name != "nt":
                    header.chmod(0o600)
                self.call("add", *self.add_flags({**self.card, "fix_commit": commit}), state=state, repo=repo, code=4)
                self.assertEqual(header.read_bytes(), data)
                self.assertFalse((state / "lesson-read-boundary.json").exists())
                header.unlink()
        for number, (repo, fix) in enumerate(((linked, self.commit), (external, external_commit), (from_bare, self.commit))):
            with self.subTest(safe_repository=repo.name):
                state = self.root / f"safe-store-{number}"
                state.mkdir(mode=0o700)
                card = {**self.card, "fix_commit": fix}
                self.call("init", state=state, repo=repo)
                self.call("add", *self.add_flags(card), state=state, repo=repo)
                self.assertEqual(self.call("show", "--id", card["id"], state=state, repo=repo)["card"], card)

    def test_unrelated_or_corrupt_git_markers_and_new_selected_worktree_invalidate_fresh_bindings(self):
        marker = self.root / ".git"
        marker.write_bytes(b"corrupt gitdir reference\n")
        self.call("init", code=4)
        marker.unlink()
        head = self.root / "HEAD"
        head.write_bytes(b"corrupt bare marker\n")
        self.call("init", code=4)
        head.unlink()
        self.call("init")
        marker.write_bytes(b"corrupt gitdir reference\n")
        self.call("add", *self.add_flags(), code=4)
        self.assertFalse(self.stored.exists())
        marker.unlink()
        write = project_plan_save._write_bytes
        def changed_ancestor(fd, data):
            write(fd, data)
            marker.write_bytes(b"corrupt gitdir reference\n")
        with patch.object(project_plan_save, "_write_bytes", side_effect=changed_ancestor):
            self.call("add", *self.add_flags(), code=4)
        self.assertFalse(self.stored.exists())
        marker.unlink()
        def changed_worktrees(fd, data):
            write(fd, data)
            self.repo.git("worktree", "add", "--detach", str(self.state / "new-linked"))
        with patch.object(project_plan_save, "_write_bytes", side_effect=changed_worktrees):
            self.call("add", *self.add_flags(), code=4)
        self.assertFalse(self.stored.exists())

    def test_unconfirmed_selected_git_locations_fail_closed_and_ambient_git_is_not_used(self):
        read = LocalGit._read
        for command in ("--git-common-dir", "worktree"):
            def damaged(repo, args, limit, *, input_data=None, selected=command):
                if selected in args:
                    return b"malformed location data\n"
                return read(repo, args, limit, input_data=input_data)
            with self.subTest(command=command), patch.object(LocalGit, "_read", damaged):
                self.call("init", code=4)
            self.assertFalse(self.header.exists())
        with patch.dict(os.environ, {"GIT_DIR": str(self.root / "not-git"), "GIT_WORK_TREE": str(self.state),
                                     "GIT_COMMON_DIR": str(self.root / "bad-common")}):
            self.call("init")
            self.call("add", *self.add_flags())
            self.assertEqual(self.call("show", "--id", self.card["id"])["card"], self.card)
