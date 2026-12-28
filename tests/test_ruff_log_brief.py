"""Saved Ruff JSON briefs are bounded observations, never quality attestations."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli

from project_controller.json_input import decode_local_json

_PROFILE = "ruff-json-v1"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def diagnostic(code="F401", **changes):
    return {"cell": None, "code": code, "end_location": {"row": 7, "column": 5},
            "filename": "PRIVATE-имя.py", "fix": {"edits": [{"content": "PRIVATE-fix"}]},
            "location": {"row": 7, "column": 3}, "message": "PRIVATE-message\u001b[0m",
            "name": "PRIVATE-name", "noqa_row": 7, "severity": "error", "url": "PRIVATE-url", **changes}


def first(category, index, row=7, column=3):
    return {"category": category, "index": index, "row": row, "column": column}


class RuffLogBriefTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "PRIVATE-source.json"

    def args(self, value, *, source="0", capture="complete", pin=None, finding=None):
        data = value if isinstance(value, bytes) else encode(value)
        self.path.write_bytes(data)
        flags = ["log-brief", "--profile", _PROFILE, "--file", str(self.path),
                 "--sha256", pin or digest(data), "--source-exit", source, "--capture", capture]
        if finding is not None:
            flags.extend(("--finding", str(finding)))
        return flags

    def report(self, flags, code):
        rc, out, err = run_cli(*flags)
        self.assertEqual((rc, err), (code, ""), out)
        self.assertLessEqual(len(out.replace("\n", "\r\n").encode("utf-8")), 4096)
        self.assertNotIn("PRIVATE", out)
        self.assertNotIn(str(self.path), out)
        result = json.loads(out)
        self.assertEqual((result["kind"], result["profile"]), ("ruff_log_brief_v1", _PROFILE))
        for field in ("review", "authority", "acceptance", "authorization"):
            self.assertEqual(result[field], "not_evaluated")
        self.assertEqual(result["source"]["attestation"], "not_evaluated")
        scan = result["scan"]
        self.assertEqual(scan["recognized"] + scan["unknown"] + scan["unparsed"], scan["rows_seen"])
        self.assertEqual(sum(item["count"] for item in result["categories"]), scan["recognized"] + scan["unknown"])
        return result

    def test_empty_array_observation_distinguishes_capture_and_reported_exit(self):
        data = b"[ ]\r\n"
        flags = self.args(data)
        before = self.path.stat().st_mtime_ns
        result = self.report(flags, 0)
        self.assertEqual(result["source"], {"expected_sha256": digest(data), "sha256": digest(data),
                         "bytes": len(data), "reported_exit": 0, "capture": "complete", "attestation": "not_evaluated"})
        self.assertEqual(result["scan"], {"total_rows": 0, "rows_seen": 0, "recognized": 0, "unknown": 0,
                         "unparsed": 0, "omitted_rows": 0, "truncated": False})
        self.assertEqual((result["failure_signal"], result["incomplete"], result["conflict"], result["execution"]),
                         (False, False, False, "reported_not_attested"))
        self.assertEqual((result["categories"], result["first_finding"], result["finding"],
                          result["diagnostic_details_not_shown"]), ([], None, None, 0))
        actual = subprocess.run([sys.executable, "-B", "-m", "project_controller", *flags],
                                capture_output=True, timeout=15, check=False)
        self.assertEqual((actual.returncode, actual.stderr, json.loads(actual.stdout)), (0, b"", result))
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), (data, before))
        for source, capture, code, failure, incomplete, conflict, execution in (
                ("1", "complete", 3, True, True, True, "reported_not_attested"),
                ("2", "complete", 3, True, True, False, "not_confirmed"),
                ("-9", "complete", 3, True, True, False, "not_confirmed"),
                ("unknown", "complete", 4, False, True, False, "not_confirmed"),
                ("0", "truncated", 4, False, True, False, "reported_not_attested"),
                ("0", "interrupted", 4, False, True, False, "reported_not_attested"),
                ("0", "unknown", 4, False, True, False, "reported_not_attested")):
            with self.subTest(source=source, capture=capture):
                obs = self.report(self.args(data, source=source, capture=capture), code)
                self.assertEqual((obs["failure_signal"], obs["incomplete"], obs["conflict"], obs["execution"]),
                                 (failure, incomplete, conflict, execution))

    def test_all_fixed_categories_and_selected_original_row_without_raw_values(self):
        rules = ["E402", "E711", "E999", "F401", "I001", "B023", "SIM117", "TRY004", "RUF012", "C901", "invalid-syntax"]
        category = ["E4", "E7", "E9", "F", "I", "B023", "SIM117", "TRY004", "RUF012", "C901", "invalid-syntax"]
        values = [diagnostic(rule) for rule in rules] + [diagnostic("F811"), diagnostic("UP007"), diagnostic(None)]
        values[11]["location"] = {"row": 8, "column": 12}
        values[11]["end_location"] = {"row": 9, "column": 1}
        values[-1]["fix"] = None
        values[-1]["url"] = None
        values[-1]["noqa_row"] = None
        flags = self.args(values, source="1", finding=12)
        raw = self.path.read_bytes()
        result = self.report(flags, 3)
        self.assertEqual((result["scan"]["recognized"], result["scan"]["unknown"], result["scan"]["unparsed"]), (12, 2, 0))
        expected = {name: {"category": name, "count": 2 if name == "F" else 1,
                           "first": {"index": i, "row": 7, "column": 3}} for i, name in enumerate(category, 1)}
        expected["unknown"] = {"category": "unknown", "count": 2, "first": {"index": 13, "row": 7, "column": 3}}
        self.assertEqual(result["categories"], [expected[name] for name in sorted(expected)])
        self.assertEqual(result["first_finding"], first("E4", 1))
        self.assertEqual(result["finding"], {"requested": 12, "observed": {**first("F", 12, 8, 12),
                         "end_row": 9, "end_column": 1, "severity": "error"}})
        self.assertEqual(result["diagnostic_details_not_shown"], 1)
        self.assertTrue(result["failure_signal"] and result["incomplete"])
        self.assertFalse(result["conflict"])
        self.assertEqual(self.path.read_bytes(), raw)
        for value in ("F401", "F811", "UP007", "E402", "PRIVATE", "имя.py"):
            self.assertNotIn(value, json.dumps(result, ensure_ascii=False))
        no_selection = self.report(self.args(values, source="1"), 3)
        self.assertEqual(no_selection["diagnostic_details_not_shown"], 2)
        self.assertEqual(self.report(self.args(values, source="1", finding=1), 3)["diagnostic_details_not_shown"], 2)

    def test_known_failure_and_unknown_well_shaped_diagnostic_signals(self):
        for rule, unknown in (("F401", False), ("invalid-syntax", False), ("E101", True), ("UP007", True), (None, True)):
            for source in ("0", "1", "2", "unknown"):
                with self.subTest(rule=rule, source=source):
                    result = self.report(self.args([diagnostic(rule)], source=source), 3)
                    self.assertTrue(result["failure_signal"])
                    self.assertEqual(result["conflict"], source == "0")
                    self.assertEqual(result["incomplete"], unknown or source != "1")
                    self.assertEqual(result["scan"]["unknown"], int(unknown))
        data = [diagnostic("F401", end_location={"row": 7, "column": 3})]  # zero width is valid
        self.assertEqual(self.report(self.args(data, source="1"), 3)["scan"]["recognized"], 1)

    def test_malformed_rows_not_silently_discarded_or_reinterpreted_as_known_findings(self):
        malformed = [None, [], {}, {key: value for key, value in diagnostic().items() if key != "name"},
                     diagnostic(extra="PRIVATE"), diagnostic(cell=1), diagnostic(code="PRIVATE-message"),
                     diagnostic(code=True), diagnostic(severity="warning"), diagnostic(filename=[]),
                     diagnostic(message=None), diagnostic(name=2), diagnostic(fix=[]), diagnostic(url=1),
                     diagnostic(noqa_row=True), diagnostic(noqa_row=0), diagnostic(noqa_row=2147483648),
                     diagnostic(location={"row": True, "column": 3}), diagnostic(location={"row": 0, "column": 3}),
                     diagnostic(location={"row": 7, "column": 2147483648}),
                     diagnostic(location={"row": 7, "column": 3, "extra": 1}),
                     diagnostic(end_location={"row": 6, "column": 99}),
                     diagnostic(end_location={"row": 7, "column": 2})]
        result = self.report(self.args(malformed, finding=1), 4)
        self.assertEqual(result["scan"]["unparsed"], len(malformed))
        self.assertEqual(result["categories"], [])
        self.assertEqual(result["finding"], {"requested": 1, "observed": None})
        self.assertFalse(result["failure_signal"] or result["conflict"])
        self.assertTrue(result["incomplete"])
        result = self.report(self.args([*malformed, diagnostic()], source="1", finding=len(malformed) + 1), 3)
        self.assertEqual(result["first_finding"], first("F", len(malformed) + 1))
        self.assertTrue(result["incomplete"])
        self.assertEqual(result["scan"]["unparsed"], len(malformed))

    def test_invalid_whole_document_no_prefix_parse_even_with_diagnostic_and_nonzero_source(self):
        valid = encode([diagnostic()])
        bad = (b"", b"{}", b"null", b"[\xff]", valid[:-1], valid + b" PRIVATE",
               b"[[[" + b"[" * 30 + b"0" + b"]" * 33,
               valid.replace(b'"code":"F401"', b'"code":"F401","code":"F401"'),
               valid.replace(b'"content":"PRIVATE-fix"', b'"content":NaN'),
               valid.replace(b'"content":"PRIVATE-fix"', b'"content":"a","content":"b"'))
        for data in bad:
            with self.subTest(prefix=data[:12]):
                result = self.report(self.args(data, source="1", finding=1), 3)
                self.assertEqual(result["source"]["sha256"], digest(data))
                self.assertEqual((result["scan"]["total_rows"], result["scan"]["omitted_rows"], result["scan"]["rows_seen"]),
                                 (None, None, 0))
                self.assertEqual((result["categories"], result["first_finding"], result["finding"]),
                                 ([], None, {"requested": 1, "observed": None}))
                self.assertTrue(result["incomplete"])
                self.assertFalse(result["conflict"])
        self.assertFalse(self.report(self.args(valid[:-1]), 4)["failure_signal"])

    def test_large_json_integers_do_not_hide_other_or_opaque_fix_diagnostics(self):
        huge = b"9" * 5000
        normal = encode(diagnostic())
        invalid_coordinate = normal.replace(b'"location":{"row":7', b'"location":{"row":' + huge, 1)
        opaque_fix = normal.replace(b'"content":"PRIVATE-fix"', b'"content":' + huge, 1)
        # A sentinel must not become a valid null/string in any projected field.
        fields = ("cell", "code", "fix", "noqa_row", "url", "filename", "message", "name")
        bad_fields = [encode(diagnostic(**{key: "PRIVATE-number"})).replace(b'"PRIVATE-number"',
                      (b"-" if i % 2 else b"") + huge, 1) for i, key in enumerate(fields)]
        cases = (("top-level-row", b"[" + huge + b"," + normal + b"]", "0", 2, 1),
                 ("invalid-coordinate", b"[" + invalid_coordinate + b"," + normal + b"]", "0", 2, 1),
                 ("opaque-fix", b"[" + opaque_fix + b"]", "1", 1, 0),
                 ("projected-fields", b"[" + b",".join([*bad_fields, normal]) + b"]", "0", len(fields) + 1, len(fields)))
        for name, data, source, index, unparsed in cases:
            with self.subTest(case=name):
                flags = self.args(data, source=source, finding=index)
                actual = [subprocess.run([sys.executable, "-B", "-X", f"int_max_str_digits={limit}",
                                          "-m", "project_controller", *flags], capture_output=True, timeout=15,
                                         check=False) for limit in (640, 0)]
                self.assertEqual([(run.returncode, run.stderr) for run in actual], [(3, b""), (3, b"")])
                self.assertEqual(actual[0].stdout, actual[1].stdout)
                result = json.loads(actual[0].stdout)
                self.assertEqual(result["source"]["sha256"], digest(data))
                self.assertEqual(result["scan"], {"total_rows": index, "rows_seen": index, "recognized": 1,
                                 "unknown": 0, "unparsed": unparsed, "omitted_rows": 0, "truncated": False})
                self.assertEqual(result["first_finding"], first("F", index))
                self.assertEqual(result["finding"]["observed"]["index"], index)
                self.assertEqual((result["failure_signal"], result["incomplete"], result["conflict"]),
                                 (True, bool(unparsed), source == "0"))
                self.assertNotIn(huge, actual[0].stdout)
                self.assertNotIn(b"PRIVATE", actual[0].stdout)
                self.assertEqual(self.path.read_bytes(), data)
        self.assertEqual(decode_local_json(b'{"n":2147483648}', max_depth=2), {"n": 2147483648})

    def test_scan_cap_and_selection_availability_are_distinct_from_capture(self):
        result = self.report(self.args([None] * 20000 + [diagnostic()], finding=20001), 4)
        self.assertEqual(result["scan"], {"total_rows": 20001, "rows_seen": 20000, "recognized": 0, "unknown": 0,
                         "unparsed": 20000, "omitted_rows": 1, "truncated": True})
        self.assertEqual(result["finding"], {"requested": 20001, "observed": None})
        self.assertEqual(result["source"]["capture"], "complete")
        self.assertFalse(result["failure_signal"])
        result = self.report(self.args([diagnostic()] + [None] * 20000, source="1", finding=1), 3)
        self.assertTrue(result["failure_signal"] and result["incomplete"])
        self.assertEqual(result["scan"]["omitted_rows"], 1)
        self.assertEqual(result["first_finding"], first("F", 1))
        self.assertEqual(self.report(self.args([], finding=1), 4)["finding"], {"requested": 1, "observed": None})
        self.assertTrue(self.report(self.args([diagnostic()], source="1", finding=2), 3)["incomplete"])

    def test_all_twelve_categories_max_coordinates_and_duplicate_rows_fit_actual_cli_bytes(self):
        coordinate = {"row": 2147483647, "column": 2147483647}
        rules = ["E402", "E711", "E999", "F401", "I001", "B023", "SIM117", "TRY004", "RUF012", "C901",
                 "invalid-syntax", None, "F401"]
        values = [None] * (20000 - len(rules)) + [diagnostic(rule, location=coordinate, end_location=coordinate,
                                                              noqa_row=2147483647) for rule in rules] + [None] * 1000
        flags = self.args(values, source="4294967295", capture="interrupted", finding=20000)
        raw = self.path.read_bytes()
        actual = subprocess.run([sys.executable, "-B", "-m", "project_controller", *flags],
                                capture_output=True, timeout=15, check=False)
        self.assertEqual((actual.returncode, actual.stderr), (3, b""))
        crlf = actual.stdout.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        self.assertLessEqual(len(crlf), 4096)
        self.assertGreater(len(raw), len(crlf))
        for forbidden in (b"PRIVATE", b"F401", b"E402", b"I001", str(self.path).encode()):
            self.assertNotIn(forbidden, actual.stdout)
        result = json.loads(actual.stdout)
        self.assertEqual(result["source"]["sha256"], digest(raw))
        self.assertEqual(result["scan"], {"total_rows": 21000, "rows_seen": 20000, "recognized": 12,
                         "unknown": 1, "unparsed": 19987, "omitted_rows": 1000, "truncated": True})
        self.assertEqual(len(result["categories"]), 12)
        self.assertEqual(next(row["count"] for row in result["categories"] if row["category"] == "F"), 2)
        self.assertEqual(result["finding"]["observed"], {**first("F", 20000, 2147483647, 2147483647),
                         "end_row": 2147483647, "end_column": 2147483647, "severity": "error"})
        self.assertEqual(result["diagnostic_details_not_shown"], 0)
        self.assertEqual(self.path.read_bytes(), raw)

    def test_exact_pinned_source_unavailable_or_oversize_never_invents_rows(self):
        flags = self.args([diagnostic()], pin="0" * 64)
        result = self.report(flags, 4)
        self.assertIsNone(result["source"]["sha256"])
        self.assertIsNone(result["source"]["bytes"])
        self.assertIsNone(result["scan"]["total_rows"])
        flags = self.args([diagnostic()], source="1")
        self.path.unlink()
        result = self.report(flags, 3)
        self.assertIsNone(result["source"]["sha256"])
        self.assertEqual(result["categories"], [])
        result = self.report(self.args(b"x" * (2 * 1024 * 1024 + 1)), 4)
        self.assertIsNone(result["source"]["bytes"])

    def test_argument_validation_before_io_and_interruption(self):
        flags = self.args([])
        for extra in (("--profile", _PROFILE), ("--file", "PRIVATE-path"), ("--source-exit", "1"),
                      ("--sha256", "x"), ("--capture", "complete"), ("--finding", "0"),
                      ("--finding", "-1"), ("--finding", "01"), ("--finding", "2147483648"),
                      ("--finding", "PRIVATE-index"), ("--finding", "1", "--finding", "2"),
                      ("--unknown-option", "PRIVATE-value")):
            with self.subTest(extra=extra), patch("project_controller.log_brief.read_local_bytes", side_effect=AssertionError("IO")):
                rc, out, err = run_cli(*flags, *extra)
                self.assertEqual((rc, out), (2, ""))
                self.assertNotIn("PRIVATE", err)
        old = [*flags]
        old[old.index("--profile") + 1] = "unittest-text-v1"
        with patch("project_controller.log_brief.read_local_bytes", side_effect=AssertionError("IO")):
            self.assertEqual(run_cli(*old, "--finding", "1")[:2], (2, ""))
        with patch("project_controller.log_brief.read_local_bytes", side_effect=KeyboardInterrupt):
            rc, out, err = run_cli(*flags)
        self.assertEqual((rc, out), (130, ""))
        self.assertNotIn("PRIVATE", err)
