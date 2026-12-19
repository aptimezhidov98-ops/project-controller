"""Public contract for a bounded, read-only snapshot of observed task activity."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from project_controller.__main__ import main


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.argv", ["pc", *map(str, args)]), redirect_stdout(out), redirect_stderr(err):
        try:
            code = main()
        except SystemExit as error:
            code = error.code
    return code, out.getvalue(), err.getvalue()


def observation(kind, at, revision="private-revision"):
    return {"kind": kind, "revision": revision, "at": at}


def task(task_id, *observations):
    return {"id": task_id, "revision": "private-revision", "observations": list(observations)}


def snapshot(*tasks):
    return {"schema_version": 1, "project": "private-project", "tasks": list(tasks)}


class ActivityLocalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "private-file.json"

    def invoke(self, contents, *, as_of=1000):
        raw = contents if isinstance(contents, bytes) else json.dumps(contents).encode()
        self.path.write_bytes(raw)
        result = run_cli("activity", "--file", self.path, "--as-of", as_of)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        return result

    def assertReport(self, source, expected, *, as_of=1000):
        code, out, err = self.invoke(source, as_of=as_of)
        self.assertEqual((code, err), (0, ""))
        rows = [{"id": key, "status": state, "reason": reason} for key, state, reason in expected]
        report = json.loads(out)
        self.assertEqual(report, {"schema_version": 1, "as_of": as_of,
                                  "evidence_source": "caller_supplied", "tasks": rows})
        self.assertIs(type(report["as_of"]), int)
        return report

    def test_equal_status_reports_keep_distinct_reference_times_and_caller_provenance(self):
        source = snapshot(task("A", observation("active", 1000)), task("B"))
        expected = [("A", "active", None), ("B", "unknown", "no_status_evidence")]
        first = self.assertReport(source, expected, as_of=1000)
        later = self.assertReport(source, expected, as_of=1300)
        self.assertEqual(first["tasks"], later["tasks"])
        self.assertEqual((first["as_of"], later["as_of"]), (1000, 1300))
        self.assertEqual((first["evidence_source"], later["evidence_source"]),
                         ("caller_supplied", "caller_supplied"))

    def test_assignment_is_not_observed_work_and_other_task_remains_active(self):
        source = snapshot(task("B", observation("assigned", 1000), observation("scheduled", 1001)),
                          task("A", observation("active", 1000)))
        self.assertReport(source, [("A", "active", None), ("B", "unknown", "no_status_evidence")])

    def test_latest_status_of_current_revision_wins_regardless_of_order(self):
        observations = [observation("inactive", 700), observation("active", 799),
                        observation("waiting_ci", 799), observation("waiting_approval", 800),
                        observation("waiting_approval", 800), observation("active", 1001, "old"),
                        observation("scheduled", 1001)]
        for sequence in (observations, list(reversed(observations))):
            with self.subTest(first=sequence[0]):
                self.assertReport(snapshot(task("x", *sequence)), [("x", "waiting_approval", None)])

    def test_reasons_and_inclusive_freshness_boundary_are_per_task(self):
        source = snapshot(
            task("I", observation("inactive", 700), observation("active", 699)),
            task("F", observation("active", 1000), observation("waiting_ci", 1001)),
            task("C", observation("active", 1000), observation("waiting_ci", 1000)),
            task("S", observation("waiting_approval", 699), observation("assigned", 1000)),
            task("E", observation("inactive", 1000, "old")),
            task("B", observation("waiting_ci", 700), observation("waiting_ci", 700)),
            task("N"),
        )
        expected = [("B", "waiting_ci", None), ("C", "unknown", "conflicting_observation"),
                    ("E", "unknown", "no_status_evidence"), ("F", "unknown", "future_observation"),
                    ("I", "unknown", "inactive_observed"), ("N", "unknown", "no_status_evidence"),
                    ("S", "unknown", "stale_observation")]
        self.assertReport(source, expected)
        source["tasks"].reverse()
        for row in source["tasks"]:
            row["observations"].reverse()
        self.assertReport(source, expected)

    def test_future_and_stale_precedence_over_disagreement(self):
        source = snapshot(task("A", observation("active", 900), observation("inactive", 900),
                               observation("inactive", 1001)),
                          task("B", observation("active", 699), observation("waiting_ci", 699)))
        self.assertReport(source, [("A", "unknown", "future_observation"),
                                   ("B", "unknown", "stale_observation")])

    def test_timestamp_endpoints_and_max_identifier(self):
        key = "0Aa._-" + "x" * 58
        for now in (0, 253402300799):
            with self.subTest(now=now):
                row = task(key, {**observation("active", now), "revision": key})
                row["revision"] = key
                self.assertReport({**snapshot(row), "project": key}, [(key, "active", None)], as_of=now)

    def assertRejected(self, payload):
        code, out, err = self.invoke(payload)
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertNotIn("private", err)
        self.assertNotIn("Traceback", err)

    def test_unknown_fields_missing_fields_and_types_never_give_partial_reports(self):
        good = task("A", observation("active", 999))
        invalid_obs = ({"kind": "active", "revision": "old"}, observation("private-unknown", 999),
                       {**observation("scheduled", 999), "private-extra": True},
                       observation("assigned", True, "old"), observation("active", 2.0),
                       observation("inactive", None), observation("active", -1),
                       observation("active", 253402300800), observation("active", 999, 13))
        invalid_tasks = [task("B", obs) for obs in invalid_obs] + [
            task("A"), task(""), task("_first"), task("A\n"), task("x" * 65), task("abc/def"),
            {**task("B"), "revision": "é"}, {"id": "B", "revision": "v1"},
            {**task("B"), "observations": {}}, {**task("B"), "private-extra": 42}]
        inputs = [snapshot(good, other) for other in invalid_tasks] + [
            [], {**snapshot(good), "schema_version": True}, {**snapshot(good), "schema_version": 1.0},
            {**snapshot(good), "schema_version": 2}, {**snapshot(good), "project": " private"},
            {**snapshot(good), "private-extra": []}, {"project": "p", "tasks": []},
            {**snapshot(), "tasks": {}},
        ]
        for value in inputs:
            with self.subTest(value=value):
                self.assertRejected(value)

    def test_raw_json_must_be_unambiguous_and_valid_utf8(self):
        payload = json.dumps(snapshot(task("A", observation("active", 999)))).encode()
        duplicate_variants = [
            (b'"schema_version": 1', b'"schema_version": 1, "schema_version": 1'),
            (b'"id": "A"', br'"id": "A", "\u0069d": "B"'),
            (b'"at": 999', b'"at": 998, "at": 999'),
        ]
        for original, duplicate in duplicate_variants:
            self.assertIn(original, payload)
            sample = payload.replace(original, duplicate)
            with self.subTest(duplicate=duplicate):
                self.assertRejected(sample)
        for label, raw in (("bad encoding", b'{"project":"\xff"}'),
                           ("nonfinite", payload.replace(b'999', b'NaN')),
                           ("trailing input", payload + b'{}'),
                           ("deep nesting", b"[" * 65 + b"]" * 65)):
            with self.subTest(case=label):
                self.assertRejected(raw)

    def test_exact_file_limit_including_bom(self):
        prefix = b"\xef\xbb\xbf" + json.dumps(snapshot()).encode()
        boundary = prefix.ljust(256 * 1024, b" ")
        self.assertReport(boundary, [])
        self.assertRejected(boundary + b" ")

    def test_raw_row_and_observation_limits_are_inclusive_before_deduplication(self):
        rows = [task(f"A{i:03}") for i in range(128)]
        rows[-1]["observations"] = [observation("assigned", 900)] * 32
        self.assertReport(snapshot(*rows), [(r["id"], "unknown", "no_status_evidence") for r in rows])
        self.assertRejected(snapshot(*rows, task("extra")))
        rows[-1]["observations"].append(observation("assigned", 900))
        self.assertRejected(snapshot(*rows))

    def test_invalid_args_are_usage_errors_not_snapshot_errors(self):
        for args in (("--file", self.path), ("--as-of", "1000"),
                     ("--file", self.path, "--as-of", "1.5"),
                     ("--file", self.path, "--as-of", "-1"),
                     ("--file", self.path, "--as-of", "253402300800")):
            with self.subTest(args=args):
                code, out, err = run_cli("activity", *args)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err)

    def test_unreadable_file_has_no_partial_output_or_path_disclosure(self):
        code, out, err = run_cli("activity", "--file", self.path, "--as-of", 1000)
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertNotIn(str(self.path), err)
        self.assertNotIn(self.path.name, err)

    def test_interrupt_during_input_exits_130_without_report(self):
        self.path.write_bytes(b"{}")
        with patch("os.lstat", side_effect=KeyboardInterrupt):
            code, out, err = run_cli("activity", "--file", self.path, "--as-of", 1000)
        self.assertEqual((code, out), (130, ""))
        self.assertNotIn(str(self.path), err)

    def test_report_does_not_consult_external_services_launch_processes_or_read_the_clock(self):
        forbidden = AssertionError("activity must depend only on the supplied file and --as-of")
        with (patch("socket.socket.connect", side_effect=forbidden),
              patch("socket.getaddrinfo", side_effect=forbidden),
              patch("subprocess.Popen", side_effect=forbidden),
              patch("os.system", side_effect=forbidden),
              patch("time.time", side_effect=forbidden)):
            self.assertReport(snapshot(task("T", observation("active", 700))), [("T", "active", None)])
