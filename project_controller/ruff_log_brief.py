"""Bounded observations of saved Ruff 0.17.8 check JSON diagnostics."""

import re
from collections import Counter
from dataclasses import dataclass, field

from .json_input import decode_local_json

PROFILE = "ruff-json-v1"
MAX_NUMBER = 2147483647
_MAX_ROWS = 20000
_MAX_DEPTH = 8
_OUT_OF_RANGE_INTEGER = object()
_ROW_KEYS = frozenset({"cell", "code", "end_location", "filename", "fix", "location", "message", "name",
                       "noqa_row", "severity", "url"})
_RULE = re.compile(r"[A-Z]{1,6}[0-9]{1,4}")
_FAMILY = re.compile(r"E[479][0-9]{2}|[FI][0-9]{3}")
_EXACT = frozenset({"B023", "SIM117", "TRY004", "RUF012", "C901", "invalid-syntax"})


def _bounded_integer(token: str) -> object:
    # The JSON decoder has already recognized an integer token. Avoid ambient
    # Python decimal-digit limits and expensive conversion of long literals.
    if len(token) - int(token.startswith("-")) > 10:
        return _OUT_OF_RANGE_INTEGER
    value = int(token)
    return value if -MAX_NUMBER - 1 <= value <= MAX_NUMBER else _OUT_OF_RANGE_INTEGER


def _positive(value: object) -> bool:
    return type(value) is int and 0 < value <= MAX_NUMBER


def _position(value: object) -> tuple[int, int] | None:
    if (not isinstance(value, dict) or set(value) != {"row", "column"}
            or not _positive(value["row"]) or not _positive(value["column"])):
        return None
    return value["row"], value["column"]


def _valid_code(code: object) -> bool:
    return code is None or (isinstance(code, str) and (code == "invalid-syntax" or _RULE.fullmatch(code) is not None))


def _valid_metadata(row: dict) -> bool:
    return (row["cell"] is None and _valid_code(row["code"]) and row["severity"] == "error"
            and all(isinstance(row[key], str) for key in ("filename", "message", "name"))
            and (row["fix"] is None or isinstance(row["fix"], dict))
            and (row["noqa_row"] is None or _positive(row["noqa_row"]))
            and (row["url"] is None or isinstance(row["url"], str)))


def _category(code: str | None) -> str:
    if code is None:
        return "unknown"
    if code in _EXACT:
        return code
    if _FAMILY.fullmatch(code):
        return code[:2] if code.startswith("E") else code[0]
    return "unknown"


@dataclass(frozen=True)
class _Finding:
    category: str
    index: int
    start: tuple[int, int]
    end: tuple[int, int]

    def locator(self) -> dict:
        return {"category": self.category, "index": self.index, "row": self.start[0], "column": self.start[1]}

    def detail(self) -> dict:
        return {**self.locator(), "end_row": self.end[0], "end_column": self.end[1], "severity": "error"}


def _finding(value: object, index: int) -> _Finding | None:
    if not isinstance(value, dict) or set(value) != _ROW_KEYS or not _valid_metadata(value):
        return None
    start, end = _position(value["location"]), _position(value["end_location"])
    if start is None or end is None or end < start:
        return None
    return _Finding(_category(value["code"]), index, start, end)


@dataclass
class _Scan:
    total_rows: int | None = None
    rows_seen: int = 0
    unparsed: int = 0
    categories: Counter[str] = field(default_factory=Counter)
    first: dict[str, _Finding] = field(default_factory=dict)
    first_finding: _Finding | None = None
    selected: _Finding | None = None

    @property
    def parsed(self) -> int:
        return self.rows_seen - self.unparsed

    @property
    def omitted(self) -> int | None:
        return None if self.total_rows is None else self.total_rows - self.rows_seen

    def record(self, finding: _Finding | None, requested: int | None) -> None:
        self.rows_seen += 1
        if finding is None:
            self.unparsed += 1
            return
        self.categories[finding.category] += 1
        self.first.setdefault(finding.category, finding)
        if self.first_finding is None:
            self.first_finding = finding
        if requested == finding.index:
            self.selected = finding


def _scan(data: bytes | None, requested: int | None) -> _Scan:
    if data is None:
        return _Scan()
    try:
        rows = decode_local_json(data, max_depth=_MAX_DEPTH, parse_int=_bounded_integer)
    except ValueError:
        return _Scan()
    if not isinstance(rows, list):
        return _Scan()
    scan = _Scan(total_rows=len(rows))
    for index, row in enumerate(rows[:_MAX_ROWS], 1):
        scan.record(_finding(row, index), requested)
    return scan


def _scan_summary(scan: _Scan) -> dict:
    unknown = scan.categories["unknown"]
    return {"total_rows": scan.total_rows, "rows_seen": scan.rows_seen, "recognized": scan.parsed - unknown,
            "unknown": unknown, "unparsed": scan.unparsed, "omitted_rows": scan.omitted, "truncated": bool(scan.omitted)}


def _presentation(scan: _Scan, requested: int | None) -> dict:
    categories = [{"category": name, "count": scan.categories[name],
                   "first": {"index": item.index, "row": item.start[0], "column": item.start[1]}}
                  for name, item in sorted(scan.first.items())]
    displayed = {item.index for item in scan.first.values()}
    if scan.selected is not None:
        displayed.add(scan.selected.index)
    # The global first diagnostic is also the first of its category; it adds no
    # unique displayed row. Every fixed category fits within the output budget.
    return {"categories": categories, "first_finding": scan.first_finding.locator() if scan.first_finding else None,
            "finding": {"requested": requested, "observed": scan.selected.detail() if scan.selected else None}
            if requested is not None else None, "diagnostic_details_not_shown": scan.parsed - len(displayed)}


def ruff_json_report(data: bytes | None, expected: str, source_exit: int | None, capture: str,
                     finding: int | None) -> dict:
    scan = _scan(data, finding)
    conflict = (source_exit == 0 and scan.parsed > 0) or (source_exit == 1 and scan.total_rows == 0)
    incomplete = bool(conflict or source_exit not in (0, 1) or capture != "complete" or scan.total_rows is None
                      or scan.omitted or scan.unparsed or scan.categories["unknown"]
                      or (finding is not None and scan.selected is None))
    return {"kind": "ruff_log_brief_v1", "profile": PROFILE,
            "source": {"expected_sha256": expected, "sha256": expected if data is not None else None,
                       "bytes": len(data) if data is not None else None, "reported_exit": source_exit,
                       "capture": capture, "attestation": "not_evaluated"},
            "scan": _scan_summary(scan), **_presentation(scan, finding),
            "failure_signal": source_exit not in (0, None) or scan.parsed > 0,
            "incomplete": incomplete, "conflict": conflict,
            "execution": "reported_not_attested" if source_exit in (0, 1) else "not_confirmed",
            "review": "not_evaluated", "authority": "not_evaluated", "acceptance": "not_evaluated",
            "authorization": "not_evaluated"}
