"""Bounded, redacted observations of a saved unittest verbosity-1 text log."""

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import NoReturn, TypedDict

from .local_file import read_local_bytes
from .ruff_log_brief import MAX_NUMBER, ruff_json_report
from .ruff_log_brief import PROFILE as RUFF_PROFILE
from .task_plan import is_input_revision

PROFILE = "unittest-text-v1"
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_LINES = 20000
MAX_LINE_BYTES = 4096
MAX_OUTPUT_BYTES = 4096
_SYMBOLS = {".": "dots", "F": "failures", "E": "errors", "s": "skipped", "x": "expected_failures",
            "u": "unexpected_successes"}
_FOOTER_KEYS = {"failures": "failures", "errors": "errors", "skipped": "skipped",
                "expected failures": "expected_failures", "unexpected successes": "unexpected_successes"}
_NEGATIVE = ("failures", "errors", "unexpected_successes")
_CAUTION = ("skipped", "expected_failures")
_RUN = re.compile(r"Ran (0|[1-9][0-9]{0,8}) (test|tests) in [0-9]{1,9}\.[0-9]{1,9}s")
_POSITIVE = re.compile(r"[1-9][0-9]{0,8}")
_MARKERS = {"FAIL: ": "failure", "ERROR: ": "error", "UNEXPECTED SUCCESS: ": "unexpected_success"}
_PRE_SUMMARY = frozenset({"progress", "failure", "error", "unexpected_success", "traceback", "separator"})
_FIXED = {"": "blank", "=" * 70: "separator", "-" * 70: "separator",
          "Traceback (most recent call last):": "traceback"}


class Locator(TypedDict):
    line: int
    category: str


class Group(TypedDict):
    category: str
    first: int
    last: int
    count: int


@dataclass(frozen=True)
class _Line:
    category: str
    symbols: str = ""
    ran: int | None = None
    summary: dict[str, int] | None = None
    malformed_marker: str | None = None

    @property
    def negative(self) -> bool:
        negative_categories = ("failure", "error", "unexpected_success", "failed")
        return (self.category in negative_categories or self.malformed_marker in negative_categories
                or any(symbol in self.symbols for symbol in "FEu")
                or (self.summary is not None and any(self.summary[key] for key in _NEGATIVE)))


def _status(text: str) -> _Line | None:
    word, separator, body = text.partition(" (")
    if word not in ("OK", "FAILED"):
        return None
    counts = dict.fromkeys(_FOOTER_KEYS.values(), 0)
    if separator:
        if not body.endswith(")"):
            return None
        for item in body[:-1].split(", "):
            name, equals, value = item.partition("=")
            key = _FOOTER_KEYS.get(name)
            if key is None or not equals or counts[key] or _POSITIVE.fullmatch(value) is None:
                return None
            counts[key] = int(value)
    return _Line(word.lower(), summary=counts)


def _classify_text(text: str) -> _Line:
    if text in _FIXED:
        return _Line(_FIXED[text])
    if all(symbol in _SYMBOLS for symbol in text):
        return _Line("progress", symbols=text)
    run = _RUN.fullmatch(text)
    if run is not None:
        total = int(run[1])
        if (total == 1) == (run[2] == "test"):
            return _Line("ran", ran=total)
    status = _status(text)
    if status is not None:
        return status
    for prefix, category in _MARKERS.items():
        if text.startswith(prefix) and len(text) > len(prefix):
            return _Line(category)
    return _Line("opaque")


def _damaged_boundary(data: bytes) -> bool:
    # The caller supplies at most four bytes: only the first UTF-8 character
    # matters, not later corruption following an unrelated printable suffix.
    for size in range(1, len(data) + 1):
        try:
            char = data[:size].decode("utf-8")
        except UnicodeError:
            continue
        return not char.isprintable()
    return bool(data)


def _opaque(data: bytes) -> _Line:
    # Only the exact ASCII prefixes of standard markers are recognized; the
    # malformed line itself supplies no parseable details or trusted counters.
    for prefix, category in (*_MARKERS.items(), ("FAILED (", "failed"), ("OK (", "ok")):
        if data.startswith(prefix.encode("ascii")):
            return _Line("opaque", malformed_marker=category)
    for word, category in ((b"FAILED", "failed"), (b"OK", "ok")):
        if data.startswith(word) and _damaged_boundary(data[len(word):len(word) + 4]):
            return _Line("opaque", malformed_marker=category)
    return _Line("opaque")


def _classify(data: bytes) -> _Line:
    if len(data) > MAX_LINE_BYTES:
        return _opaque(data)
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        return _opaque(data)
    if text and not text.isprintable():
        return _opaque(data)
    parsed = _classify_text(text)
    return _opaque(data) if parsed.category == "opaque" else parsed


@dataclass
class _Scan:
    counts: Counter[str] = field(default_factory=Counter)
    progress: Counter[str] = field(default_factory=Counter)
    groups: list[Group] = field(default_factory=list)
    runs: list[tuple[int, int]] = field(default_factory=list)
    statuses: list[tuple[Locator, dict[str, int] | None]] = field(default_factory=list)
    first_failure: Locator | None = None
    last_pre_summary_line: int = 0
    lines_seen: int = 0
    total_lines: int | None = None
    truncated: bool = False
    unterminated: bool = False

    def record(self, line: int, parsed: _Line) -> None:
        category = parsed.category
        self.counts[category] += 1
        self.progress.update(_SYMBOLS[symbol] for symbol in parsed.symbols)
        if parsed.ran is not None:
            self.runs.append((line, parsed.ran))
        locator = Locator(line=line, category=parsed.malformed_marker or category)
        if locator["category"] in _PRE_SUMMARY:
            self.last_pre_summary_line = line
        if locator["category"] in ("ok", "failed"):
            self.statuses.append((locator, parsed.summary))
        if self.first_failure is None and parsed.negative:
            self.first_failure = locator

    @property
    def ran(self) -> tuple[int, int] | None:
        return self.runs[0] if len(self.runs) == 1 else None

    @property
    def status(self) -> tuple[Locator, dict[str, int]] | None:
        if len(self.statuses) != 1:
            return None
        marker, counts = self.statuses[0]
        return (marker, counts) if counts is not None else None


def _scan(data: bytes) -> _Scan:
    parts = data.split(b"\n", MAX_LINES)
    truncated = len(parts) == MAX_LINES + 1 and bool(parts[-1])
    if len(parts) == MAX_LINES + 1 or parts[-1] == b"":
        parts.pop()
    result = _Scan(lines_seen=len(parts), total_lines=None if truncated else len(parts), truncated=truncated,
                   unterminated=bool(data and not data.endswith(b"\n")))
    prior: tuple[bytes, bool] | None = None
    for number, raw in enumerate(parts, 1):
        eol = number < len(parts) or truncated or not result.unterminated
        body = raw[:-1] if eol and raw.endswith(b"\r") else raw
        parsed = _classify(body)
        result.record(number, parsed)
        key = (raw, eol)
        if key == prior:
            group = result.groups[-1]
            group["count"] += 1
            group["last"] = number
        else:
            result.groups.append(Group(category=parsed.category, first=number, last=number, count=1))
        prior = key
    return result


def _position_conflict(scan: _Scan) -> bool:
    run = scan.ran
    status_line = scan.statuses[0][0]["line"] if len(scan.statuses) == 1 else None
    if run is not None and status_line is not None and status_line <= run[0]:
        return True
    boundary = run[0] if run is not None else status_line
    # Known test details belong before the summary; an opaque tail alone is unknown.
    return boundary is not None and scan.last_pre_summary_line > boundary


def _summary_conflict(scan: _Scan, capture: str) -> bool:
    run, status = scan.ran, scan.status
    # Visible symbols are lower bounds, even if the remaining log is unavailable.
    if run is not None and scan.progress["dots"] > run[1]:
        return True
    if status is None:
        return False
    marker, counts = status
    if marker["category"] == "failed" and not any(counts[key] for key in _NEGATIVE):
        return True
    if (any(scan.progress[key] > count for key, count in counts.items())
            or any(scan.counts[category] > counts[key] for category, key in
                   (("failure", "failures"), ("error", "errors"), ("unexpected_success", "unexpected_successes")))):
        return True
    if (capture != "complete" or scan.truncated or scan.unterminated or scan.counts["opaque"] or run is None):
        return False
    # Fixture/subtest events can add several non-dot symbols without increasing
    # testsRun. Only a clean OK with no such counters establishes dot equality.
    return (any(scan.progress[key] != count for key, count in counts.items())
            or (marker["category"] == "ok" and not any(counts.values()) and scan.progress["dots"] != run[1]))


def _conflict(scan: _Scan, source_exit: int | None, capture: str) -> bool:
    known_ok = any(marker["category"] == "ok" for marker, _ in scan.statuses)
    return (len(scan.runs) > 1 or len(scan.statuses) > 1
            or (scan.first_failure is not None and (source_exit == 0 or known_ok))
            or (source_exit not in (0, None) and known_ok)
            or _position_conflict(scan) or _summary_conflict(scan, capture))


def _incomplete(scan: _Scan, source_exit: int | None, capture: str, conflict: bool) -> bool:
    run, status = scan.ran, scan.status
    caution = any(scan.progress[key] or any(counts is not None and counts[key] for _, counts in scan.statuses) for key in _CAUTION)
    return bool(conflict or source_exit is None or capture != "complete" or scan.truncated or scan.unterminated
                or scan.counts["opaque"] or run is None or run[1] == 0 or status is None or caution
                or (scan.counts["traceback"] and scan.first_failure is None))


def _report(scan: _Scan, size: int | None, expected: str, source_exit: int | None, capture: str) -> dict:
    run, status = scan.ran, scan.status
    conflict = _conflict(scan, source_exit, capture)
    return {"kind": "unittest_log_brief_v1", "profile": PROFILE,
            "source": {"expected_sha256": expected, "sha256": expected if size is not None else None,
                       "bytes": size, "reported_exit": source_exit, "capture": capture, "attestation": "not_evaluated"},
            "scan": {"lines_seen": scan.lines_seen, "total_lines": scan.total_lines, "truncated": scan.truncated,
                     "unterminated": scan.unterminated},
            "counts": dict(scan.counts),
            "progress": {key: scan.progress[key] for key in _SYMBOLS.values()} if size is not None else None,
            "footer": {"ran": run[1] if run is not None else None,
                       "status": status[0]["category"] if status is not None else None,
                       "counts": status[1] if status is not None else None},
            "first_failure": scan.first_failure, "last_status": scan.statuses[-1][0] if scan.statuses else None,
            "failure_signal": source_exit not in (None, 0) or scan.first_failure is not None,
            "incomplete": _incomplete(scan, source_exit, capture, conflict), "conflict": conflict,
            "review": "not_evaluated", "acceptance": "not_evaluated", "authorization": "not_evaluated"}


def _compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def render_log_brief(report: dict, groups: list[Group]) -> str:
    included: list[Group] = []
    omitted_lines = sum(group["count"] for group in groups)
    view = {**report, "groups": included, "omitted_groups": len(groups), "omitted_lines": omitted_lines}
    # All labels are ASCII; reserve CRLF and the original omission-counter widths.
    remaining = MAX_OUTPUT_BYTES - 2 - len(_compact(view))
    for group in groups:
        cost = len(_compact(group)) + bool(included)
        if cost > remaining:
            break
        included.append(group)
        remaining -= cost
        omitted_lines -= group["count"]
    view.update(omitted_groups=len(groups) - len(included), omitted_lines=omitted_lines)
    return _compact(view)


def observe_log_brief(path: str, expected: str, source_exit: int | None, capture: str) -> tuple[str, int]:
    try:
        data = read_local_bytes(path, MAX_SOURCE_BYTES, expected_sha256=expected)
    except (OSError, ValueError):
        scan, size = _Scan(), None
    else:
        scan, size = _scan(data), len(data)
    report = _report(scan, size, expected, source_exit, capture)
    code = 3 if report["failure_signal"] else 4 if report["incomplete"] else 0
    return render_log_brief(report, scan.groups), code


def observe_ruff_log_brief(path: str, expected: str, source_exit: int | None, capture: str,
                           finding: int | None) -> tuple[str, int]:
    try:
        data: bytes | None = read_local_bytes(path, MAX_SOURCE_BYTES, expected_sha256=expected)
    except (OSError, ValueError):
        data = None
    report = ruff_json_report(data, expected, source_exit, capture, finding)
    code = 3 if report["failure_signal"] else 4 if report["incomplete"] else 0
    return _compact(report), code


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error("Invalid log-brief arguments; see log-brief --help.")


def _source_exit(text: str) -> int | None:
    if text == "unknown":
        return None
    digits = text.removeprefix("-")
    if digits.isascii() and digits.isdecimal() and len(digits) <= 10:
        code = int(text)
        if -2147483648 <= code <= 4294967295:
            return code
    raise argparse.ArgumentTypeError("Expected a process exit code or unknown.")


def _ruff_index(text: str) -> int:
    if re.fullmatch(r"[1-9][0-9]{0,9}", text) and int(text) <= MAX_NUMBER:
        return int(text)
    raise argparse.ArgumentTypeError("Expected a positive finding index.")


def log_brief_command(argv: list[str]) -> int:
    parser = _Parser(prog="project_controller log-brief", allow_abbrev=False,
                     description="Observe a pinned local unittest or Ruff log without exposing its text.")
    parser.add_argument("--profile", choices=(PROFILE, RUFF_PROFILE), required=True, action="append")
    parser.add_argument("--file", metavar="PATH", required=True, action="append")
    parser.add_argument("--sha256", metavar="HASH", required=True, action="append")
    parser.add_argument("--source-exit", metavar="CODE|unknown", required=True, action="append", type=_source_exit)
    parser.add_argument("--capture", choices=("complete", "truncated", "interrupted", "unknown"), required=True,
                        action="append")
    parser.add_argument("--finding", metavar="N", action="append", type=_ruff_index,
                        help="Select one original Ruff JSON array row (one-based).")
    args = parser.parse_args(argv)
    if (any(len(value) != 1 for value in (args.profile, args.file, args.sha256, args.source_exit, args.capture))
            or not args.file[0] or not is_input_revision(args.sha256[0])):
        parser.error("Expected one explicit value for each input.")
    if args.finding is not None and (len(args.finding) != 1 or args.profile[0] != RUFF_PROFILE):
        parser.error("Expected at most one finding index for the Ruff profile only.")
    try:
        if args.profile[0] == RUFF_PROFILE:
            text, code = observe_ruff_log_brief(args.file[0], args.sha256[0], args.source_exit[0], args.capture[0],
                                                args.finding[0] if args.finding else None)
        else:
            text, code = observe_log_brief(args.file[0], args.sha256[0], args.source_exit[0], args.capture[0])
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(text)
    return code
