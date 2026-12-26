"""Lossless, opt-in presentation of one observed quality report."""

import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_quality_python as quality_fixture

from project_controller import quality


def expanded(document):
    """Independent decoder: expand lists in order, never sort or deduplicate."""
    return {
        ("findings" if key == "finding_groups" else key): (
            [{"rule": row["rule"], "file": row["file"], "line": line,
              "seen_in_original": row["seen_in_original"]}
             for row in value for line in row["lines"]] if key == "finding_groups" else value
        )
        for key, value in document.items() if key != "display"
    }


class QualityDisplayTests(unittest.TestCase):
    def setUp(self):
        self.cli = quality_fixture.QualityPythonTests()
        self.cli.setUp()
        self.addCleanup(self.cli.doCleanups)

    def test_legacy_bytes_and_explicit_full_match_golden_shape_order_and_newline(self):
        self.cli.fixture(candidate=b"import pkg.ui\n")
        expected = {"schema_version": 1, "task": quality_fixture.TASK, "input_revision": self.cli.input_revision,
                    "policy_sha256": quality_fixture.sha(self.cli.payloads["policy"]),
                    "original_sha256": quality_fixture.sha(self.cli.payloads["original"]),
                    "candidate_sha256": quality_fixture.sha(b"import pkg.ui\n"), "file": "pkg/logic.py",
                    "rule": "no-ui", "verdict": "rejected",
                    "findings": [{"rule": "no-ui", "file": "pkg/logic.py", "line": 1, "seen_in_original": False}],
                    "issues": [], "acceptance": "not_evaluated"}
        self.assertEqual(self.cli.invoke(), (3, json.dumps(expected, indent=2) + "\n", ""))
        self.assertEqual(self.cli.invoke(extra=("--display", "full")),
                         (3, (json.dumps(expected, indent=2) + "\n").replace("\n", os.linesep), ""))

    def test_bytes_are_measured_against_actual_cli_stream_including_terminators(self):
        self.cli.fixture(candidate=b"import pkg.ui\n" * 100 + b"# gap\n" + b"import pkg.ui\n" * 100)
        argv = [sys.executable, "-B", "-m", "project_controller", "quality",
                *(str(part) for pair in self.cli.flags.items() for part in pair)]
        outputs = []
        for flags in ([], ["--display", "full"], ["--display", "grouped"], ["--display", "compare"]):
            run = subprocess.run(argv + flags, capture_output=True, check=False, timeout=10)
            self.assertEqual((run.returncode, run.stderr), (3, b""))
            self.assertTrue(run.stdout.endswith(os.linesep.encode()))
            outputs.append(run.stdout)
        legacy, full, grouped, compared = outputs
        self.assertEqual(full, legacy)
        group = json.loads(grouped)
        self.assertEqual(group.pop("display"), "grouped")
        self.assertEqual(expanded(group), json.loads(full))
        self.assertEqual(group["finding_groups"][0]["lines"], [*range(1, 101), *range(102, 202)])
        comparison = json.loads(compared)
        self.assertEqual(comparison.pop("comparison"), {"full_utf8_bytes": len(full),
                         "grouped_utf8_bytes": len(grouped), "saved_utf8_bytes": len(full)-len(grouped)})
        self.assertEqual(comparison, json.loads(grouped))
        self.assertLess(len(grouped), len(full))

    def test_comparison_counts_lf_and_crlf_serializations_exactly(self):
        from project_controller.quality_report import quality_display_bytes

        self.cli.fixture(candidate=b"import pkg.ui")
        full = json.loads(self.cli.invoke()[1])
        for eol in ("\n", "\r\n"):
            with self.subTest(eol=repr(eol)):
                standard = quality_display_bytes(full, "full", eol)
                grouped = quality_display_bytes(full, "grouped", eol)
                stats = json.loads(quality_display_bytes(full, "compare", eol))["comparison"]
                self.assertEqual(standard, (json.dumps(full, indent=2) + "\n").replace("\n", eol).encode("utf-8"))
                self.assertEqual(standard.count(b"\r"), standard.count(b"\n") if eol == "\r\n" else 0)
                self.assertEqual(stats, {"full_utf8_bytes": len(standard), "grouped_utf8_bytes": len(grouped),
                                         "saved_utf8_bytes": len(standard) - len(grouped)})

    def test_empty_single_incomplete_and_mixed_issues_are_not_hidden(self):
        for original, candidate, status in (
            (b"", b"pass", 0), (b"", b"import pkg.ui", 3), (b"", b"def (", 4),
            (b"def (", b"from pkg import *\nimport pkg.ui", 3),
        ):
            with self.subTest(candidate=candidate):
                self.cli.fixture(original=original, candidate=candidate)
                full = self.cli.invoke()
                with patch.object(quality, "evaluate_pinned_file", wraps=quality.evaluate_pinned_file) as observe:
                    code, text, errors = self.cli.invoke(extra=("--display", "compare"))
                observe.assert_called_once()
                self.assertEqual((code, errors), (status, ""))
                result = json.loads(text)
                stats = result.pop("comparison")
                self.assertEqual(expanded(result), json.loads(full[1]))
                if not json.loads(full[1])["findings"]:
                    self.assertLessEqual(stats["saved_utf8_bytes"], 0)

    def test_ordered_groups_differ_on_all_identity_fields_keep_duplicates_unknowns_and_gaps(self):
        self.cli.fixture(candidate=b"import pkg.ui")
        full = json.loads(self.cli.invoke()[1])

        def finding(rule, file, seen, line):
            return {"rule": rule, "file": file, "seen_in_original": seen, "line": line}

        full["findings"] = [
            finding("a", "pkg/x.py", True, 8), finding("a", "pkg/x.py", True, 8),
            finding("a", "pkg/x.py", True, 23), finding("a", "pkg/x.py", False, 2),
            finding("a", "pkg/x.py", None, 4), finding("b", "pkg/x.py", None, 5),
            finding("b", "pkg/y.py", None, 7), finding("a", "pkg/x.py", True, 1),
        ]
        with patch.object(quality, "_report", return_value=full):
            code, out, err = self.cli.invoke(extra=("--display", "grouped"))
        self.assertEqual((code, err), (3, ""))
        grouped = json.loads(out)
        self.assertEqual([g["lines"] for g in grouped["finding_groups"]], [[8, 8, 23], [2], [4], [5], [7], [1]])
        self.assertEqual(expanded(grouped), full)

    def test_unsupported_layout_never_publishes_partial_group_or_unknown_text(self):
        self.cli.fixture(candidate=b"import pkg.ui")
        valid = json.loads(self.cli.invoke()[1])
        finding, = valid["findings"]
        for invalid in (
            {"schema_version": 2}, {"newfield": "PRIVATE"}, {"verdict": "PRIVATE"}, {"acceptance": "PRIVATE"},
            {"findings": [finding, {**finding, "newfield": "PRIVATE"}]},
            {"findings": [{**finding, "line": True}]}, {"findings": [{**finding, "seen_in_original": 1}]},
            {"issues": [{"side": "candidate", "code": "PRIVATE"}]},
        ):
            for mode in ("full", "grouped", "compare"):
                with self.subTest(invalid=invalid, mode=mode), patch.object(
                    quality, "_report", return_value={**valid, **invalid}
                ):
                    code, out, err = self.cli.invoke(extra=("--display", mode))
                    self.assertEqual((code, out), (4, ""))
                    self.assertTrue(err)

    def test_invalid_args_before_reads_and_bad_pins_return_original_error(self):
        self.cli.fixture()
        for flags in (("--display",), ("--display", "PRIVATE"), ("--display", "grouped", "--display", "compare")):
            with self.subTest(flags=flags), patch.object(quality, "read_snapshot") as inputs:
                self.cli.assert_error(self.cli.invoke(extra=flags), code=2)
                inputs.assert_not_called()
        for mode in ("grouped", "compare"):
            self.assertEqual(self.cli.invoke(candidate_sha256="b" * 64, extra=("--display", mode)),
                             self.cli.invoke(candidate_sha256="b" * 64))
