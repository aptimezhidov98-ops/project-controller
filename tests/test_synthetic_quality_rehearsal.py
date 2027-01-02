"""One fixed synthetic run, immutable local evidence, never actual project quality."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_quality_python import run_cli


class SyntheticRehearsalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name).resolve()
        self.directory = self.parent / "run"

    def call(self, operation, *args, code=0):
        rc, output, error = run_cli("synthetic-quality", operation, "--directory", self.directory, *args)
        self.assertEqual((rc, error), (code, ""), output)
        result = json.loads(output)
        self.assertEqual((result["controller_quality"], result["github_parity"], result["authorization"], result["acceptance"]),
                         ("not_evaluated",) * 4)
        self.assertNotIn(str(self.parent), output)
        return result

    def prepare(self):
        expected = 0 if sys.platform == "linux" else 4
        report = self.call("prepare", "--project", "fixture-project", code=expected)
        if expected:
            self.assertEqual(report["reason"], "unsupported_containment")
            self.assertFalse(self.directory.exists())
            return None
        self.assertEqual(report["status"], "fixture_prepared")
        self.assertEqual(set(p.name for p in self.directory.iterdir()), {"request.json", "fixture", "home"})
        return report

    def selection(self, prepared):
        return ["--request-sha256", prepared["request_sha256"], "--run-id", prepared["run_id"],
                *[item for key, value in prepared["binding"].items() for item in ("--" + key.replace("_", "-"), value)]]

    def test_actual_fixed_fixture_and_fresh_process_reopen(self):
        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        result = self.call("run", *args)
        self.assertEqual(result["status"], "fixture_completed")
        self.assertEqual(result["cleanup"], "confirmed")
        self.assertEqual(result["steps"], [{"id": "read_fixture", "status": "passed"},
                                           {"id": "sum_values", "status": "passed"}])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["current_source"], "matched")
        records = {name: (self.directory / name).read_bytes() for name in ("request.json", "started.json", "terminal.json")}
        child = subprocess.run([sys.executable, "-B", "-m", "project_controller", "synthetic-quality", "inspect",
                                "--directory", str(self.directory), *args, "--terminal-sha256", result["terminal_sha256"]],
                               capture_output=True, timeout=15, check=False)
        self.assertEqual((child.returncode, child.stderr), (0, b""))
        reopened = json.loads(child.stdout)
        self.assertEqual((reopened["status"], reopened["cleanup"], reopened["current_source"]),
                         ("fixture_completed", "confirmed", "matched"))
        self.assertEqual(reopened["steps"], result["steps"])
        self.assertEqual(reopened["execution"], "recorded_synthetic_only")
        again = self.call("run", *args, code=4)
        self.assertEqual(again["reason"], "start_already_exists")
        self.assertEqual({name: (self.directory / name).read_bytes() for name in records}, records)

    def select_object(self, prepared):
        from project_controller.local_checks import LocalQualityBinding
        from project_controller.synthetic_quality import Selection

        return Selection(str(self.directory), LocalQualityBinding(**prepared["binding"]),
                         prepared["run_id"], prepared["request_sha256"])

    def test_actual_bounded_failure_timeout_and_output_limit(self):
        from unittest.mock import patch

        from project_controller import synthetic_quality as q

        failure = 'import sys; print(\'{"steps":[{"id":"read_fixture","status":"passed"},{"id":"sum_values","status":"failed"}]}\'); sys.exit(1)'
        recipes = (("failure", failure, 5000, "fixture_failed", "fixture_assertion_failed", 3),
                   ("timeout", "import time; time.sleep(20)", 100, "fixture_incomplete", "timeout", 4),
                   ("oversize", "print('x' * 8192, flush=True)", 5000, "fixture_incomplete", "output_limit", 4))
        for name, worker, timeout, status, reason, code in recipes:
            with self.subTest(name=name), patch.object(q, "_WORKER", worker), patch.object(q, "_TIMEOUT_MS", timeout):
                self.directory = self.parent / name
                prepared = self.prepare()
                if prepared is None:
                    continue
                args = self.selection(prepared)
                report = self.call("run", *args, code=code)
                self.assertEqual((report["status"], report["reason"], report["cleanup"]), (status, reason, "confirmed"))
                if name == "oversize":
                    self.assertEqual(report["output_bytes"], q._OUTPUT_LIMIT)
                if name == "timeout":
                    self.assertGreaterEqual(report["elapsed_ms"], timeout - 1)
                    self.assertLess(report["elapsed_ms"], 5000)
                restored = self.call("inspect", *args, "--terminal-sha256", report["terminal_sha256"], code=code)
                self.assertEqual((restored["status"], restored["reason"]), (status, reason))

    def test_cancel_before_start_and_during_actual_worker(self):
        from threading import Event, Timer
        from unittest.mock import patch

        from project_controller import synthetic_process as transport
        from project_controller import synthetic_quality as q

        with patch.object(q, "_WORKER", "import time; print('started', flush=True); time.sleep(20)"):
            prepared = self.prepare()
            if prepared is None:
                return
            selected = self.select_object(prepared)
            cancel = Event()
            cancel.set()
            with patch.object(q, "_run_fixed", side_effect=AssertionError("must not launch")):
                before, code = q.execute(selected, cancel)
            self.assertEqual((code, before["reason"]), (130, "cancelled_before_start"))
            self.assertFalse((self.directory / "started.json").exists())
            cancel.clear()
            saved = subprocess.Popen
            timers = []
            processes = []

            def child(*args, **kwargs):
                process = saved(*args, **kwargs)
                processes.append(process)
                timer = Timer(0.15, cancel.set)
                timers.append(timer)
                timer.start()
                return process

            with patch.object(transport.subprocess, "Popen", side_effect=child):
                report, code = q.execute(selected, cancel)
            for timer in timers:
                timer.join(1)
            self.assertEqual(len(processes), 1)
            self.assertIsNotNone(processes[0].returncode)
            self.assertEqual((code, report["reason"], report["cleanup"]), (4, "cancelled", "confirmed"))
            observed = self.call("inspect", *self.selection(prepared), "--terminal-sha256", report["terminal_sha256"], code=4)
            self.assertEqual(observed["reason"], "cancelled")

    def test_request_or_input_replacement_before_start_does_not_launch(self):
        from unittest.mock import patch

        from project_controller import synthetic_quality as q

        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        file = self.directory / "fixture" / "fixture.json"
        replacement = file.with_name("replacement.json")
        replacement.write_bytes(file.read_bytes())
        replacement.replace(file)  # same bytes, foreign inode
        with patch.object(q, "_run_fixed", side_effect=AssertionError("stale source must not launch")):
            self.assertEqual(self.call("run", *args, code=4)["reason"], "start_unconfirmed")
        self.assertFalse((self.directory / "started.json").exists())
        self.assertFalse((self.directory / "terminal.json").exists())

    def test_same_tree_new_commit_is_historical_and_foreign_run_cannot_replay(self):
        import os
        import shutil
        from unittest.mock import patch

        from project_controller import synthetic_quality as q
        from project_controller.git_change_inventory import _environment, _find_git

        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        completed = self.call("run", *args)
        source = self.directory / "fixture"
        git = _find_git(self.directory)
        def local(*command):
            return subprocess.check_output([git, "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
                                            "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *command],
                                           cwd=source, env=_environment(), timeout=10).strip().decode("ascii")
        local("commit", "--allow-empty", "--no-gpg-sign", "-qm", "next fixture revision")
        self.assertEqual(local("rev-parse", "HEAD^{tree}"), prepared["binding"]["tree"])
        self.assertNotEqual(local("rev-parse", "HEAD"), prepared["binding"]["commit"])
        with patch.object(q, "_run_fixed", side_effect=AssertionError("historical read must not execute")):
            observed = self.call("inspect", *args, "--terminal-sha256", completed["terminal_sha256"], code=4)
        self.assertEqual((observed["current_source"], observed["recorded_status"]), ("historical", "fixture_completed"))
        original = self.directory
        self.directory = self.parent / "foreign"
        shutil.copytree(original, self.directory)
        with patch.object(q, "_run_fixed", side_effect=AssertionError("foreign run must not execute")):
            self.assertEqual(self.call("run", *args, code=4)["reason"], "start_unconfirmed")
            self.assertEqual(self.call("inspect", *args, "--terminal-sha256", completed["terminal_sha256"], code=4)["reason"],
                             "evidence_unconfirmed")

    def test_missing_and_corrupt_terminal_and_start_never_self_attest(self):
        from test_quality_python import sha

        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        self.assertEqual(self.call("inspect", *args, code=4)["reason"], "not_started")
        completed = self.call("run", *args)
        terminal = self.directory / "terminal.json"
        actual = terminal.read_bytes()
        self.assertEqual(self.call("inspect", *args, code=4)["reason"], "terminal_not_pinned")
        self.assertEqual(self.call("inspect", *args, "--terminal-sha256", "0" * 64, code=4)["reason"], "evidence_unconfirmed")
        damaged = json.loads(actual)
        damaged["process"]["output_sha256"] = "0" * 64
        terminal.write_text(json.dumps(damaged), encoding="ascii")
        self.assertEqual(self.call("inspect", *args, "--terminal-sha256", sha(terminal.read_bytes()), code=4)["reason"],
                         "evidence_unconfirmed")
        terminal.write_bytes(actual)
        start = self.directory / "started.json"
        start.write_bytes(b"corrupt")
        self.assertEqual(self.call("inspect", *args, "--terminal-sha256", completed["terminal_sha256"], code=4)["reason"],
                         "evidence_unconfirmed")
        terminal.unlink()
        self.assertEqual(self.call("run", *args, code=4)["reason"], "start_already_exists")
        self.assertFalse(terminal.exists())

    def test_uncertain_publication_never_relaunches_and_terminal_can_be_reconciled(self):
        from unittest.mock import patch

        from project_controller import synthetic_quality as q
        from project_controller.project_plan_save import PublicationUnconfirmed

        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        publish = q._publish

        def lost(root, name, data, current, **kwargs):
            observed = publish(root, name, data, current, **kwargs)
            if name == "terminal.json":
                raise PublicationUnconfirmed("synthetic lost terminal acknowledgement")
            return observed

        with patch.object(q, "_publish", side_effect=lost):
            report = self.call("run", *args, code=4)
        self.assertEqual((report["reason"], report["cleanup"]), ("terminal_publication_unconfirmed", "confirmed"))
        completed = self.call("inspect", *args, "--terminal-sha256", report["terminal_sha256"])
        self.assertEqual(completed["status"], "fixture_completed")
        self.assertEqual(self.call("run", *args, code=4)["reason"], "start_already_exists")

    def test_actual_crash_after_start_leaves_unknown_without_replay(self):
        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        script = '''import os,sys
from project_controller import synthetic_quality as q
original = q._publish

def crash(root,name,data,current,**kwargs):
    value = original(root,name,data,current,**kwargs)
    if name == "started.json": os._exit(75)
    return value

q._publish=crash
sys.exit(q.synthetic_quality_command(sys.argv[1:]))
'''
        child = subprocess.run([sys.executable, "-B", "-c", script, "run", "--directory", str(self.directory), *args],
                               capture_output=True, timeout=15, check=False)
        self.assertEqual((child.returncode, child.stdout, child.stderr), (75, b"", b""))
        start = self.directory / "started.json"
        before = start.read_bytes()
        self.assertFalse((self.directory / "terminal.json").exists())
        self.assertEqual(self.call("inspect", *args, code=4)["reason"], "terminal_not_pinned")
        self.assertEqual(self.call("run", *args, code=4)["reason"], "start_already_exists")
        self.assertEqual(start.read_bytes(), before)

    def test_unsupported_or_missing_git_does_not_launch_or_write_request(self):
        from unittest.mock import patch

        from project_controller import synthetic_quality as q

        with patch.object(q, "supported", return_value=False), patch.object(q, "_run_fixed", side_effect=AssertionError):
            self.assertEqual(self.call("prepare", "--project", "fixture-project", code=4)["reason"], "unsupported_containment")
        self.assertFalse(self.directory.exists())
        if sys.platform != "linux":
            return
        with patch.object(q, "_SYSTEM_GIT", self.parent / "absent-git"), patch.object(q, "_run_fixed", side_effect=AssertionError):
            self.assertEqual(self.call("prepare", "--project", "fixture-project", code=4)["reason"], "request_unconfirmed")
        self.assertFalse((self.directory / "request.json").exists())
        self.assertFalse((self.directory / "started.json").exists())

    def test_source_change_after_real_worker_never_becomes_current_success(self):
        from unittest.mock import patch

        from project_controller import synthetic_quality as q

        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        worker = q._run_fixed

        def changed(*call_args, **kwargs):
            value = worker(*call_args, **kwargs)
            path = self.directory / "fixture" / "fixture.json"
            path.write_bytes(b'{"values":[3,3,5]}\n')
            return value

        with patch.object(q, "_run_fixed", side_effect=changed):
            result = self.call("run", *args, code=4)
        self.assertEqual((result["status"], result["reason"], result["process_reason"], result["cleanup"]),
                         ("fixture_incomplete", "source_changed", "exited", "confirmed"))
        self.assertEqual(self.call("inspect", *args, "--terminal-sha256", result["terminal_sha256"], code=4)["current_source"],
                         "historical")

    def test_actual_crashes_before_request_and_on_both_terminal_boundaries(self):
        from test_quality_python import sha

        if sys.platform != "linux":
            self.assertIsNone(self.prepare())
            return
        script = '''import os,sys,hashlib
from pathlib import Path
from project_controller import synthetic_quality as q
original=q._publish
name_to_stop,when,witness=sys.argv[1:4]
def crash(root,name,data,current,**kwargs):
    if name==name_to_stop:
        Path(witness).write_text(hashlib.sha256(data).hexdigest(),encoding="ascii")
        if when=="before": os._exit(76)
    observed=original(root,name,data,current,**kwargs)
    if name==name_to_stop: os._exit(76)
    return observed
q._publish=crash
sys.exit(q.synthetic_quality_command(sys.argv[4:]))
'''
        witness = self.parent / "expected-pin.txt"
        for name, when in (("request.json", "before"), ("request.json", "after"), ("started.json", "before"),
                           ("terminal.json", "before"), ("terminal.json", "after")):
            with self.subTest(name=name, when=when):
                self.directory = self.parent / f"crash-{name.split('.')[0]}-{when}"
                if name == "request.json":
                    flags = ["prepare", "--directory", str(self.directory), "--project", "fixture-project"]
                else:
                    prepared = self.prepare()
                    flags = ["run", "--directory", str(self.directory), *self.selection(prepared)]
                child = subprocess.run([sys.executable, "-B", "-c", script, name, when, str(witness), *flags],
                                       capture_output=True, timeout=15, check=False)
                self.assertEqual((child.returncode, child.stdout, child.stderr), (76, b"", b""))
                record = self.directory / name
                self.assertEqual(record.exists(), when == "after")
                if when == "after":
                    self.assertEqual(sha(record.read_bytes()), witness.read_text())
                if name == "request.json":
                    self.assertFalse((self.directory / "started.json").exists())
                    self.assertEqual(self.call("prepare", "--project", "fixture-project", code=4)["reason"], "request_unconfirmed")
                elif name == "started.json":
                    args = self.selection(prepared)
                    self.assertFalse((self.directory / "terminal.json").exists())
                    self.assertEqual(self.call("inspect", *args, code=4)["reason"], "not_started")
                    # No previous start record: only an explicit new command can run it.
                    self.assertEqual(self.call("run", *args)["status"], "fixture_completed")
                else:
                    self.assertTrue((self.directory / "started.json").exists())
                    args = self.selection(prepared)
                    if when == "after":
                        reopened = self.call("inspect", *args, "--terminal-sha256", witness.read_text())
                        self.assertEqual(reopened["status"], "fixture_completed")
                    else:
                        self.assertEqual(self.call("inspect", *args, code=4)["reason"], "terminal_not_pinned")
                    self.assertEqual(self.call("run", *args, code=4)["reason"], "start_already_exists")

    def test_uncertain_start_publication_and_concurrent_duplicate(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        from project_controller import synthetic_quality as q
        from project_controller.project_plan_save import PublicationUnconfirmed

        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        publish = q._publish

        def lost(root, name, data, current, **kwargs):
            observed = publish(root, name, data, current, **kwargs)
            if name == "started.json":
                raise PublicationUnconfirmed("synthetic lost start acknowledgement")
            return observed

        with patch.object(q, "_publish", side_effect=lost), patch.object(q, "_run_fixed", side_effect=AssertionError("uncertain start")):
            ambiguous = self.call("run", *args, code=4)
        self.assertEqual(ambiguous["reason"], "start_publication_unconfirmed")
        self.assertTrue((self.directory / "started.json").exists())
        self.assertFalse((self.directory / "terminal.json").exists())
        self.assertEqual(self.call("run", *args, code=4)["reason"], "start_already_exists")
        self.directory = self.parent / "contended"
        selected = self.select_object(self.prepare())
        with patch.object(q, "_run_fixed", wraps=q._run_fixed) as run, ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: q.execute(selected), range(2)))
        self.assertEqual(sorted(code for _, code in results), [0, 4])
        self.assertEqual(run.call_count, 1)

    def test_fixed_environment_does_not_inherit_alternate_git_or_credential_values(self):
        import os
        from unittest.mock import patch

        from project_controller import synthetic_quality as q

        if sys.platform != "linux":
            self.assertIsNone(self.prepare())
            return
        other = self.parent / "other"
        other.mkdir()
        marker = other / "marker"
        marker.write_bytes(b"not a fixture")
        script = '''import os,json
assert "PC_SYNTHETIC_SECRET" not in os.environ and "GIT_DIR" not in os.environ and "PYTHONPATH" not in os.environ
print(json.dumps({"steps":[{"id":"read_fixture","status":"passed"},{"id":"sum_values","status":"passed"}]}))
'''
        with patch.dict(os.environ, {"GIT_DIR": str(other), "GIT_WORK_TREE": str(other), "PC_SYNTHETIC_SECRET": "dummy",
                                    "PYTHONPATH": str(other)}), patch.object(q, "_WORKER", script):
            prepared = self.prepare()
            self.assertEqual(self.call("run", *self.selection(prepared))["status"], "fixture_completed")
        self.assertEqual({p.name: p.read_bytes() for p in other.iterdir()}, {"marker": b"not a fixture"})

    def test_controlled_group_with_child_cannot_claim_clean_if_group_remains(self):
        import os
        from threading import Event, Thread
        from time import monotonic, sleep

        from project_controller.synthetic_process import _run_fixed, supported

        if not supported():
            self.assertIsNone(self.prepare())
            return
        # A test-only parent spawns a sleeping child in its process group.
        # Production fixture never spawns children. The proof checks a real
        # kill/reap; an orphan zombie is not treated as an empty process group.
        worker = '''import os, signal, subprocess, sys, time
child=subprocess.Popen([sys.executable,"-I","-S","-B","-c","import time; time.sleep(20)"])
def stop(*args):
    child.wait(timeout=2)
    sys.exit(0)
signal.signal(signal.SIGTERM,stop)
with open("ready", "x", encoding="ascii") as stream:
    print(os.getpid(), child.pid, file=stream)
time.sleep(20)
'''
        cancel = Event()
        marker = self.parent / "ready"
        def cancel_after_ready():
            deadline = monotonic() + 4
            while monotonic() < deadline:
                if marker.exists() and marker.stat().st_size:
                    cancel.set()
                    return
                sleep(0.02)
        watcher = Thread(target=cancel_after_ready)
        fd = os.open(self.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            watcher.start()
            result = _run_fixed([sys.executable, "-I", "-S", "-B", "-c", worker], fd,
                                {"HOME": str(self.parent), "PATH": os.defpath}, limit=128, timeout=5, cancel=cancel)
        finally:
            watcher.join(5)
            os.close(fd)
        self.assertEqual(result.reason, "cancelled")
        leader, descendant = map(int, marker.read_text().split())
        self.assertIsNotNone(result.exit_code)
        try:
            status = Path(f"/proc/{descendant}/stat").read_text().split(") ", 1)[1].split()[0]
        except FileNotFoundError:
            status = None
        self.assertIn(status, (None, "Z", "X"))
        if result.cleanup == "confirmed":
            self.assertIsNone(status)
            with self.assertRaises(ProcessLookupError):
                os.killpg(leader, 0)
        else:
            self.assertEqual(result.cleanup, "unconfirmed")

    def test_partial_cleanup_or_disk_fault_cannot_claim_completion(self):
        import errno
        from unittest.mock import patch

        from project_controller import synthetic_process as transport
        from project_controller import synthetic_quality as q

        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        with patch.object(transport, "_group_gone", return_value=False):
            incomplete = self.call("run", *args, code=4)
        self.assertEqual((incomplete["reason"], incomplete["cleanup"], incomplete["exit_code"]),
                         ("cleanup_unconfirmed", "unconfirmed", 0))
        self.assertEqual(self.call("inspect", *args, "--terminal-sha256", incomplete["terminal_sha256"], code=4)["reason"],
                         "cleanup_unconfirmed")
        publish = q._publish
        for stage in ("started.json", "terminal.json"):
            with self.subTest(stage=stage):
                self.directory = self.parent / stage.split(".")[0]
                prepared = self.prepare()
                args = self.selection(prepared)
                def no_space(root, name, data, current, *, stopped_stage=stage, **kwargs):
                    if name == stopped_stage:
                        raise OSError(errno.ENOSPC, "synthetic publication disk full")
                    return publish(root, name, data, current, **kwargs)
                with patch.object(q, "_publish", side_effect=no_space), patch.object(q, "_run_fixed", wraps=q._run_fixed) as run:
                    report = self.call("run", *args, code=4)
                self.assertEqual(run.call_count, int(stage == "terminal.json"))
                self.assertEqual((self.directory / "started.json").exists(), stage == "terminal.json")
                self.assertFalse((self.directory / "terminal.json").exists())
                if stage == "terminal.json":
                    self.assertEqual(report["reason"], "terminal_publication_unconfirmed")
                    self.assertEqual(self.call("run", *args, code=4)["reason"], "start_already_exists")

    def test_start_same_bytes_replacement_and_tampered_request_never_launch(self):
        from unittest.mock import patch

        from test_quality_python import sha

        from project_controller import synthetic_quality as q

        prepared = self.prepare()
        if prepared is None:
            return
        args = self.selection(prepared)
        request = self.directory / "request.json"
        old = request.read_bytes()
        tampered = json.loads(old)
        tampered["command"] = "not part of the fixed contract"
        request.write_text(json.dumps(tampered), encoding="ascii")
        altered = args.copy()
        altered[altered.index("--request-sha256") + 1] = sha(request.read_bytes())
        with patch.object(q, "_run_fixed", side_effect=AssertionError("no launch")):
            self.assertEqual(self.call("run", *altered, code=4)["reason"], "start_unconfirmed")
        self.assertFalse((self.directory / "started.json").exists())
        request.write_bytes(old)
        publish = q._publish
        def changed(root, name, data, current, **kwargs):
            observed = publish(root, name, data, current, **kwargs)
            if name == "started.json":
                replacement = self.directory / "replacement.json"
                replacement.write_bytes(data)
                replacement.chmod(0o600)
                replacement.replace(self.directory / name)
            return observed
        with patch.object(q, "_publish", side_effect=changed), patch.object(q, "_run_fixed", side_effect=AssertionError("no launch")):
            result = self.call("run", *args, code=4)
        self.assertEqual(result["reason"], "terminal_publication_unconfirmed")
        self.assertFalse((self.directory / "terminal.json").exists())
        self.assertEqual(self.call("run", *args, code=4)["reason"], "start_already_exists")

    def test_directory_sync_confirms_publication_before_launch_and_return(self):
        import os
        import stat
        from unittest.mock import patch

        from project_controller import synthetic_quality as q

        if sys.platform != "linux":
            self.assertIsNone(self.prepare())
            return
        events = []
        sync, run = os.fsync, q._run_fixed

        def observe_sync(fd):
            sync(fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                events.append(("sync", os.readlink(f"/proc/self/fd/{fd}"), frozenset(os.listdir(fd))))

        def observe_run(args, *rest, **kwargs):
            events.append(("worker" if args[-1] == q._WORKER else "git",))
            return run(args, *rest, **kwargs)

        def synced(directory, name, before):
            return any(event[0] == "sync" and event[1] == str(directory) and name in event[2]
                       for event in events[:before])

        with patch.object(q.os, "fsync", side_effect=observe_sync), patch.object(q, "_run_fixed", side_effect=observe_run):
            prepared = self.prepare()
            prepared_at = len(events)
            self.assertEqual(prepared["record_directory_sync"], "confirmed")
            report = self.call("run", *self.selection(prepared))
        boundaries = ((self.parent, "run", events.index(("git",))),
                      (self.directory, "request.json", prepared_at),
                      (self.directory, "started.json", events.index(("worker",))),
                      (self.directory, "terminal.json", len(events)))
        for directory, name, before in boundaries:
            with self.subTest(name=name):
                self.assertTrue(synced(directory, name, before))
        self.assertEqual((report["status"], report["record_directory_sync"]), ("fixture_completed", "confirmed"))

    def test_directory_sync_failure_leaves_uncertain_publication_without_retry(self):
        import errno
        import os
        import stat
        from unittest.mock import patch

        from project_controller import synthetic_quality as q

        if sys.platform != "linux":
            self.assertIsNone(self.prepare())
            return
        sync = os.fsync

        def fail_sync(directory, name):
            def sync_selected(fd):
                if (stat.S_ISDIR(os.fstat(fd).st_mode) and os.readlink(f"/proc/self/fd/{fd}") == str(directory)
                        and name in os.listdir(fd)):
                    raise OSError(errno.EIO, "synthetic directory synchronization failure")
                sync(fd)
            return sync_selected

        with self.subTest(stage="parent"):
            with patch.object(q.os, "fsync", side_effect=fail_sync(self.parent, "run")), patch.object(q, "_run_fixed", wraps=q._run_fixed) as run:
                report = self.call("prepare", "--project", "fixture-project", code=4)
            self.assertEqual(report["reason"], "request_unconfirmed")
            self.assertEqual(run.call_count, 0)
            self.assertTrue(self.directory.is_dir())
            self.assertFalse((self.directory / "request.json").exists())
            self.assertEqual(self.call("prepare", "--project", "fixture-project", code=4)["reason"], "request_unconfirmed")

        with self.subTest(stage="request"):
            self.directory = self.parent / "request-failure"
            with patch.object(q.os, "fsync", side_effect=fail_sync(self.directory, "request.json")):
                report = self.call("prepare", "--project", "fixture-project", code=4)
            self.assertEqual((report["reason"], report["record_directory_sync"]), ("request_publication_unconfirmed", "unconfirmed"))
            self.assertTrue((self.directory / "request.json").is_file())
            self.assertFalse((self.directory / "started.json").exists())
            self.assertEqual(self.call("prepare", "--project", "fixture-project", code=4)["reason"], "request_unconfirmed")

        for stage in ("started", "terminal"):
            with self.subTest(stage=stage):
                self.directory = self.parent / stage
                prepared = self.prepare()
                args = self.selection(prepared)
                with patch.object(q.os, "fsync", side_effect=fail_sync(self.directory, stage + ".json")), patch.object(q, "_run_fixed", wraps=q._run_fixed) as run:
                    report = self.call("run", *args, code=4)
                self.assertEqual(report["reason"], ("start" if stage == "started" else "terminal") + "_publication_unconfirmed")
                self.assertEqual(report["record_directory_sync"], "unconfirmed")
                self.assertEqual(run.call_count, int(stage == "terminal"))
                self.assertTrue((self.directory / "started.json").is_file())
                self.assertEqual((self.directory / "terminal.json").is_file(), stage == "terminal")
                with patch.object(q, "_run_fixed", side_effect=AssertionError("must not launch twice")):
                    self.assertEqual(self.call("run", *args, code=4)["reason"], "start_already_exists")
                if stage == "terminal":
                    # Presence of pinned bytes is observable, not a proof of prior directory sync.
                    with patch.object(q.os, "fsync", side_effect=AssertionError("inspection does not resynchronize")):
                        reopened = self.call("inspect", *args, "--terminal-sha256", report["terminal_sha256"])
                    self.assertEqual((reopened["execution"], reopened["record_directory_sync"]),
                                     ("recorded_synthetic_only", "not_evaluated"))

    def test_preparation_does_not_select_git_from_inherited_path(self):
        import os
        from unittest.mock import patch

        from project_controller import synthetic_quality as q

        if sys.platform != "linux":
            self.assertIsNone(self.prepare())
            return
        other = self.parent / "other-tools"
        other.mkdir()
        fake = other / "git"
        fake.write_text("#!/bin/sh\nprintf unexpected > unexpected-git\nexit 71\n", encoding="ascii")
        fake.chmod(0o700)
        with patch.dict(os.environ, {"PATH": str(other) + os.pathsep + os.defpath}):
            rc, output, error = run_cli("synthetic-quality", "prepare", "--directory", self.directory,
                                         "--project", "fixture-project")
        self.assertFalse((self.directory / "fixture" / "unexpected-git").exists())
        self.assertEqual((rc, error), (0, ""), output)
        self.assertEqual(json.loads(output)["status"], "fixture_prepared")
        self.directory = self.parent / "redirected-system-path"
        redirected = other / "redirected"
        redirected.symlink_to(fake)
        with patch.object(q, "_SYSTEM_GIT", redirected), patch.object(q, "_run_fixed", side_effect=AssertionError("no launch")):
            self.assertEqual(self.call("prepare", "--project", "fixture-project", code=4)["reason"], "request_unconfirmed")
        self.assertFalse((self.directory / "request.json").exists())
