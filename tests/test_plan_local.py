"""Public offline planner acceptance; checkpoints pin observed public revisions."""

import builtins
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from project_controller.__main__ import main


def task(task_id, *deps):
    return {"id": task_id, "goal": "PRIVATE imported goal", "criteria": ["Acceptance check"],
            "role": "engineer", "inputs": {"contract": "v1"}, "depends_on": list(deps),
            "scope": ["local/file.py"], "constraints": ["read only"]}


def graph():
    return {"schema_version": 1, "project": "PRIVATE-project",
            "tasks": [task("D"), task("C", "B"), task("A"), task("B", "A")]}


def run_cli(*flags):
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.argv", ["pc", *map(str, flags)]), redirect_stdout(out), redirect_stderr(err):
        try:
            code = main()
        except SystemExit as error:
            code = error.code
    return code, out.getvalue(), err.getvalue()


class PlanLocalTests(unittest.TestCase):
    def invoke(self, plan):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "explicit-snapshot.json"
            payload = plan if isinstance(plan, bytes) else json.dumps(plan).encode()
            path.write_bytes(payload)
            result = run_cli("plan", "--file", path)
            self.assertEqual(list(path.parent.iterdir()), [path], "planner created a file")
            self.assertEqual(path.read_bytes(), payload, "planner changed the imported snapshot")
            self.assertNotIn(str(path), result[1] + result[2])
            return result

    def inspect(self, plan):
        code, out, err = self.invoke(plan)
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("PRIVATE", out)
        report = json.loads(out)
        self.assertEqual(set(report), {"schema_version", "tasks"})
        self.assertEqual(report["schema_version"], 1)
        keys = [row["id"] for row in report["tasks"]]
        self.assertEqual(keys, sorted(item["id"] for item in plan["tasks"]))
        for row in report["tasks"]:
            self.assertEqual(set(row), {"id", "stage", "result_status", "definition_revision",
                                        "input_revision", "issues"})
            for field in ("definition_revision", "input_revision"):
                if row[field] is not None:
                    self.assertRegex(row[field], r"^[0-9a-f]{64}$")
        return {row["id"]: row for row in report["tasks"]}

    def item(self, plan, task_id):
        return next(item for item in plan["tasks"] if item["id"] == task_id)

    def pin_result(self, plan, task_id, pins, *, decision="accepted"):
        record = self.item(plan, task_id)
        self.assertIsNotNone(pins["definition_revision"])
        self.assertIsNotNone(pins["input_revision"])
        values = {"input_revision": pins["input_revision"], "assignment_id": record["assignment_id"],
                  "artifact_sha256": "a" * 64, "tree": "b" * 40}
        record["result"] = {**values, "definition_revision": pins["definition_revision"],
                            "author": "PRIVATE-author", "reference": "PRIVATE opaque reference"}
        if decision is not None:
            record["review"] = {**values, "reviewer": "PRIVATE-reviewer", "decision": decision}
        return record

    def stages(self, observed):
        return {key: row["stage"] for key, row in observed.items()}

    def fixture_after_a(self):
        plan = graph()
        for row in plan["tasks"]:
            row["assignment_id"] = f'{row["id"]}-assignment'
        pins = self.inspect(plan)
        self.pin_result(plan, "A", pins["A"])
        self.pin_result(plan, "D", pins["D"])
        return plan

    def test_graph_waits_for_acceptance_not_assignment_result_or_review(self):
        plan = graph()
        initial = self.inspect(plan)
        self.assertEqual(self.stages(initial), {"A": "ready", "B": "blocked",
                                               "C": "blocked", "D": "ready"})
        self.assertIsNone(initial["B"]["input_revision"])
        self.assertIn({"code": "dependency_unaccepted", "dependency": "A"}, initial["B"]["issues"])
        self.assertIn({"code": "dependency_unaccepted", "dependency": "B"}, initial["C"]["issues"])
        self.item(plan, "A")["assignment_id"] = "A-job"
        assigned = self.inspect(plan)
        self.assertEqual(assigned["A"]["stage"], "assigned")
        work = self.pin_result(plan, "A", assigned["A"], decision=None)
        for decision, stage in ((None, "produced"), ("reviewed", "reviewed"),
                                ("changes_requested", "changes_requested"), ("accepted", "accepted")):
            with self.subTest(decision=decision):
                if decision is not None:
                    work["review"] = {key: value for key, value in work["result"].items()
                                      if key in ("input_revision", "assignment_id", "artifact_sha256", "tree")}
                    work["review"].update(reviewer="PRIVATE-reviewer", decision=decision)
                observed = self.inspect(plan)
                self.assertEqual(observed["A"]["stage"], stage)
                self.assertEqual(observed["A"]["result_status"], "applicable")
                self.assertEqual(observed["B"]["stage"], "ready" if stage == "accepted" else "blocked")
                self.assertEqual(observed["C"]["stage"], "blocked")

    def test_late_result_and_review_do_not_survive_transitive_input_change(self):
        for already_reviewed in (False, True):
            with self.subTest(already_reviewed=already_reviewed):
                plan = self.fixture_after_a()
                before = self.inspect(plan)
                self.assertEqual(self.stages(before), {"A": "accepted", "B": "assigned",
                                                       "C": "blocked", "D": "accepted"})
                if already_reviewed:
                    late = self.pin_result(plan, "B", before["B"], decision="reviewed")
                    self.assertEqual(self.inspect(plan)["B"]["stage"], "reviewed")
                self.item(plan, "A")["inputs"]["contract"] = "v2"
                if already_reviewed:
                    late["review"]["decision"] = "accepted"
                else:
                    self.pin_result(plan, "B", before["B"])
                after = self.inspect(plan)
                self.assertEqual(after["B"]["stage"], "blocked")
                self.assertEqual(after["B"]["result_status"], "stale")
                self.assertIsNone(after["B"]["input_revision"])
                self.assertIn({"code": "stale_result"}, after["B"]["issues"])
                self.assertNotEqual(after["C"]["definition_revision"], before["C"]["definition_revision"])
                self.assertEqual(after["D"], before["D"])

    def test_independent_accepted_result_preserved_when_b_and_c_go_stale(self):
        plan = self.fixture_after_a()
        self.pin_result(plan, "B", self.inspect(plan)["B"])
        self.pin_result(plan, "C", self.inspect(plan)["C"])
        accepted = self.inspect(plan)
        self.assertTrue(all(row["stage"] == "accepted" for row in accepted.values()))
        self.item(plan, "A")["inputs"]["contract"] = "v2"
        stale = self.inspect(plan)
        for key in ("B", "C"):
            self.assertEqual((stale[key]["stage"], stale[key]["result_status"]), ("blocked", "stale"))
            self.assertNotEqual(stale[key]["definition_revision"], accepted[key]["definition_revision"])
        self.assertEqual(stale["D"], accepted["D"])
        for key in ("A", "B", "C"):
            self.pin_result(plan, key, self.inspect(plan)[key])
        recovered = self.inspect(plan)
        self.assertTrue(all(row["stage"] == "accepted" for row in recovered.values()))
        self.assertEqual(recovered["D"], accepted["D"])

    def test_structural_errors_and_graph_errors_fail_closed(self):
        missing = graph()
        self.item(missing, "B")["depends_on"] = ["missing"]
        self_cycle = graph()
        self.item(self_cycle, "A")["depends_on"] = ["A"]
        cycle = graph()
        self.item(cycle, "A")["depends_on"] = ["C"]
        duplicate_task = graph()
        duplicate_task["tasks"].append(deepcopy(self.item(duplicate_task, "A")))
        duplicate_edge = graph()
        self.item(duplicate_edge, "B")["depends_on"] = ["A", "A"]
        for label, rejected in (("missing", missing), ("self", self_cycle), ("cycle", cycle),
                                ("duplicate task", duplicate_task), ("duplicate edge", duplicate_edge),
                                ("malformed", b"{"), ("duplicate JSON", b'{"a":1,"a":2}'),
                                ("version", {**graph(), "schema_version": 2}),
                                ("bool version", {**graph(), "schema_version": True})):
            with self.subTest(case=label):
                code, out, err = self.invoke(rejected)
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err)
                self.assertNotIn("PRIVATE", err)

    def test_unknown_inputs_are_not_converted_to_accepted_or_known_stale(self):
        plan = self.fixture_after_a()
        self.pin_result(plan, "B", self.inspect(plan)["B"])
        self.pin_result(plan, "C", self.inspect(plan)["C"])
        known = self.inspect(plan)
        self.item(plan, "A")["inputs"]["contract"] = None
        observed = self.inspect(plan)
        for key in ("A", "B", "C"):
            record = observed[key]
            self.assertEqual((record["stage"], record["result_status"]), ("blocked", "unverified"))
            self.assertIsNone(record["definition_revision"])
            self.assertIsNone(record["input_revision"])
        self.assertIn({"code": "unknown_input"}, observed["A"]["issues"])
        self.assertEqual(observed["D"], known["D"])

    def test_review_pins_and_independence_cannot_be_substituted(self):
        plan = graph()
        self.item(plan, "A")["assignment_id"] = "A-job"
        pins = self.inspect(plan)
        self.pin_result(plan, "A", pins["A"])
        for field, value in (("input_revision", "c" * 64), ("artifact_sha256", "d" * 64),
                             ("tree", "e" * 40), ("assignment_id", "other-job"),
                             ("reviewer", "PRIVATE-author")):
            with self.subTest(field=field):
                changed = deepcopy(plan)
                self.item(changed, "A")["review"][field] = value
                observed = self.inspect(changed)
                self.assertEqual((observed["A"]["stage"], observed["A"]["result_status"]),
                                 ("produced", "applicable"))
                self.assertIn({"code": "review_mismatch"}, observed["A"]["issues"])
                self.assertEqual(observed["B"]["stage"], "blocked")

        for field, value in (("input_revision", "c" * 64), ("definition_revision", "d" * 64),
                             ("assignment_id", "other-job")):
            with self.subTest(result_field=field):
                changed = deepcopy(plan)
                self.item(changed, "A")["result"][field] = value
                observed = self.inspect(changed)
                self.assertEqual((observed["A"]["stage"], observed["A"]["result_status"]),
                                 ("assigned", "stale"))
                self.assertIn({"code": "stale_result"}, observed["A"]["issues"])
                self.assertEqual(observed["B"]["stage"], "blocked")

    def test_shape_and_spelling_are_strict_and_duplicate_keys_are_not_normalized(self):
        entries = (
            ("id", "invalid id"), ("id", "x" * 65), ("id", 1), ("assignment_id", None),
            ("inputs", {"contract": True}), ("inputs", {"contract": {"nested": "value"}}),
            ("inputs", {"contract": " "}), ("inputs", {"β": "v1"}), ("goal", "\n "),
            ("goal", 1), ("criteria", []), ("criteria", [None]), ("scope", "file.py"),
            ("constraints", [True]), ("depends_on", [None]), ("unknown_field", "PRIVATE")
        )
        for field, invalid in entries:
            with self.subTest(field=field, value=invalid):
                plan = graph()
                self.item(plan, "A")[field] = invalid
                self.assert_rejected(plan)
        for invalid in (
            b'{"schema_version":1,"schema_versi\\u006fn":1,"project":"P","tasks":[]}',
            b'{"schema_version":NaN,"project":"P","tasks":[]}',
            b'{"schema_version":1,"project":"\xff","tasks":[]}',
            b'[' * 65 + b'0' + b']' * 65,
        ):
            with self.subTest(invalid=invalid):
                self.assert_rejected(invalid)
        with_result = self.fixture_after_a()
        for field, value in (("tree", "b" * 39), ("artifact_sha256", "A" * 64),
                             ("input_revision", False), ("reference", None)):
            with self.subTest(result_field=field):
                changed = deepcopy(with_result)
                self.item(changed, "A")["result"][field] = value
                self.assert_rejected(changed)
        no_result = deepcopy(with_result)
        del self.item(no_result, "A")["result"]
        self.assert_rejected(no_result)

    def assert_rejected(self, payload):
        code, out, err = self.invoke(payload)
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertNotIn("PRIVATE", err)

    def test_bounds_apply_to_bytes_fields_collections_and_graph(self):
        max_bytes = 256 * 1024
        plan = {"schema_version": 1, "project": "boundary",
                "tasks": [task(f"A{i:03}") for i in range(128)]}
        for size in (127, 128, 129):
            with self.subTest(tasks=size):
                sized = {**plan, "tasks": (plan["tasks"] + [task("extra")])[:size]}
                if size <= 128:
                    self.assertEqual(len(self.inspect(sized)), size)
                else:
                    self.assert_rejected(sized)
        one = {**plan, "tasks": [task("A")]}
        for field, limit, value in (("goal", 512, "語"), ("criteria", 32, "check"),
                                    ("scope", 32, "file.py"), ("constraints", 32, "bounded"),
                                    ("inputs", 32, "v1"), ("input_version", 128, "é")):
            for size in (limit - 1, limit, limit + 1):
                with self.subTest(field=field, size=size):
                    sized = deepcopy(one)
                    first = sized["tasks"][0]
                    if field == "goal":
                        first[field] = value * size
                    elif field == "input_version":
                        first["inputs"]["contract"] = value * size
                    elif field == "inputs":
                        first[field] = {f"K{i}": value for i in range(size)}
                    else:
                        first[field] = [f"{value} {i}" for i in range(size)]
                    if size <= limit:
                        self.assertEqual(self.inspect(sized)["A"]["stage"], "ready")
                    else:
                        self.assert_rejected(sized)

        for count in (31, 32, 33):
            with self.subTest(dependencies=count):
                sized = deepcopy(plan)
                sized["tasks"][0]["depends_on"] = [f"A{i:03}" for i in range(1, count + 1)]
                if count <= 32:
                    result = self.inspect(sized)
                    self.assertEqual(result["A000"]["stage"], "blocked")
                    self.assertEqual(len(result["A000"]["issues"]), count)
                else:
                    self.assert_rejected(sized)
        raw = b"\xef\xbb\xbf" + json.dumps({**one, "project": "byte-limit",
                                              "tasks": [{**task("A"), "goal": "語" * 512}]},
                                             ensure_ascii=False).encode("utf-8")
        for size in (max_bytes - 1, max_bytes, max_bytes + 1):
            with self.subTest(bytes=size):
                padded = raw + b" " * (size - len(raw))
                if size <= max_bytes:
                    code, out, err = self.invoke(padded)
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(json.loads(out)["tasks"][0]["stage"], "ready")
                else:
                    self.assert_rejected(padded)

    def test_order_and_a_fresh_process_do_not_change_checkpoint_meaning(self):
        plan = graph()
        self.item(plan, "C")["depends_on"] = ["A", "B"]
        self.item(plan, "C")["inputs"]["renderer"] = "v2"
        self.item(plan, "A")["assignment_id"] = "A-job"
        self.item(plan, "D")["assignment_id"] = "D-job"
        pins = self.inspect(plan)
        self.pin_result(plan, "A", pins["A"], decision="reviewed")
        self.pin_result(plan, "D", pins["D"])
        expected = self.inspect(plan)
        self.assertEqual(self.stages(expected), {"A": "reviewed", "B": "blocked",
                                                "C": "blocked", "D": "accepted"})
        permuted = deepcopy(plan)
        permuted["tasks"].reverse()
        for row in permuted["tasks"]:
            row["depends_on"].reverse()
            row["inputs"] = dict(reversed(list(row["inputs"].items())))
        with tempfile.TemporaryDirectory() as directory:
            inputs = [Path(directory) / "one.json", Path(directory) / "two.json"]
            for path, snapshot in zip(inputs, (plan, permuted)):
                path.write_bytes(json.dumps(snapshot, sort_keys=path == inputs[0]).encode())
            before = {path: path.read_bytes() for path in inputs}
            seen = []
            for path in inputs:
                actual = subprocess.run(
                    [sys.executable, "-m", "project_controller", "plan", "--file", str(path)],
                    cwd=Path(__file__).resolve().parents[1], capture_output=True, check=False,
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=10,
                )
                self.assertEqual((actual.returncode, actual.stderr), (0, b""))
                seen.append(actual.stdout)
            self.assertEqual(seen[0], seen[1])
            self.assertEqual(json.loads(seen[0])["tasks"], list(expected.values()))
            self.assertEqual({path: path.read_bytes() for path in Path(directory).iterdir()}, before)

    def test_inspection_opens_only_explicit_file_read_only_without_process_or_network(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "only.json"
            original = json.dumps(graph()).encode()
            path.write_bytes(original)
            authorized_fds = set()
            real_builtin, real_io, real_os = builtins.open, io.open, os.open

            def check_file(file):
                self.assertTrue((isinstance(file, int) and file in authorized_fds)
                                or (not isinstance(file, int) and os.fsdecode(file) == str(path)),
                                f"unexpected planner file access: {file!r}")

            def gate(real):
                def checked(file, mode="r", *args, **kwargs):
                    check_file(file)
                    self.assertIn(mode, ("r", "rt", "rb"))
                    return real(file, mode, *args, **kwargs)
                return checked

            def checked_os_open(file, flags, *args, **kwargs):
                check_file(file)
                self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
                fd = real_os(file, flags, *args, **kwargs)
                authorized_fds.add(fd)
                return fd

            def forbidden(*args, **kwargs):
                raise AssertionError("offline planner attempted I/O outside the explicit snapshot")

            with ExitStack() as stack:
                for name, substitute in (
                    ("builtins.open", gate(real_builtin)), ("io.open", gate(real_io)),
                    ("os.open", checked_os_open), ("os.mkdir", forbidden), ("os.rename", forbidden),
                    ("os.replace", forbidden), ("os.unlink", forbidden), ("socket.socket", forbidden),
                    ("socket.create_connection", forbidden), ("socket.getaddrinfo", forbidden),
                    ("urllib.request.urlopen", forbidden), ("project_controller.github.urlopen", forbidden),
                    ("subprocess.Popen", forbidden), ("os.system", forbidden),
                ):
                    stack.enter_context(patch(name, substitute))
                code, out, err = run_cli("plan", "--file", path)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["tasks"][0]["stage"], "ready")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_bad_arguments_have_argparse_exit_status(self):
        code, out, err = run_cli("plan")
        self.assertEqual((code, out), (2, ""))
        self.assertTrue(err)
