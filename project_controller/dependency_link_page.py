"""Stateless bounded pages of one already verified dependency report."""

from collections import Counter

from .dependency_metadata import Record, canonical, sha
from .task_plan import is_input_revision

_MAX_REPLY = 4096
_MAX_ROWS = 12
_MAX_OFFSET = 65536
_CATEGORIES = ("lexical", "candidate_context", "suggested", "stale_context", "historical")
_ORDER = "dependency-link-page-v1"


def fits(value: Record) -> bool:
    return len(canonical(value)) + 1 <= _MAX_REPLY  # reserve the single translated CRLF


def _parts(token: str) -> tuple[int, str] | None:
    fields = token.split(".")
    if len(fields) != 3 or fields[0] != "1" or not is_input_revision(fields[2]):
        return None
    number = fields[1]
    if not number or len(number) > 5 or not number.isascii() or not number.isdecimal() or number[0] == "0":
        return None
    offset = int(number)
    return (offset, fields[2]) if 0 < offset <= _MAX_OFFSET else None


def valid_continuation(token: object) -> bool:
    return token is None or (isinstance(token, str) and len(token) <= 73 and _parts(token) is not None)


def _token(scope: str, offset: int) -> str:
    return f"1.{offset}.{sha(canonical([_ORDER, scope, offset]))}"


def _offset(token: str | None, scope: str, total: int) -> int:
    if token is None:
        return 0
    parts = _parts(token)
    if parts is None or parts[0] >= total or token != _token(scope, parts[0]):
        raise ValueError("Continuation scope or position unconfirmed.")
    return parts[0]


def _response(base: Record, totals: Counter[str], total: int, scope: str, offset: int,
              visible: list[Record], *, oversized: Record | None = None) -> Record:
    shown = Counter(row["category"] for row in visible)
    categories = (*_CATEGORIES, "refuted") if "proof" in base else _CATEGORIES
    counts = {key: {"total": totals[key], "shown": shown[key]} for key in categories}
    end = offset + len(visible) + int(oversized is not None)
    remaining = total - end
    # Refuted rows explain exclusions; they count for pagination, not connection presence.
    connections = total - totals["refuted"]
    result = dict(base, counts=counts, links=visible, omitted_rows=total-len(visible),
                  connection_status="recorded_in_scope" if connections else "no_recorded_connections_in_scope")
    if result["omitted_rows"] and result["status"] == "observed":
        result.update(status="incomplete", reason="bounded_output")
    if offset or remaining or oversized is not None:
        page: Record = {"offset": offset, "remaining": remaining, "next": _token(scope, end) if remaining and end else None}
        if oversized is not None:
            page["oversized"] = {"ordinal": offset+1, "category": oversized["category"]}
        result["page"] = page
    return result


def bounded_links(base: Record, rows: list[Record], scope: str, token: str | None) -> Record | None:
    """Retain the old row/byte bounds and exact per-response omission accounting.

    Offsets locate rows in this report only. Every caller must independently
    verify the pinned report/companion/binding before asking for a page.
    """
    total = len(rows)
    if total > _MAX_OFFSET:
        raise ValueError("Link count exceeds continuation scope.")
    offset = _offset(token, scope, total)
    totals = Counter(row["category"] for row in rows)
    visible: list[Record] = []
    best = _response(base, totals, total, scope, offset, visible)
    for row in rows[offset:offset+_MAX_ROWS]:
        candidate = _response(base, totals, total, scope, offset, visible+[row])
        if not fits(candidate):
            break
        visible = candidate["links"]
        best = candidate
    if not visible and offset < total:
        # One row cannot fit the page envelope by itself. Point to its exact
        # ordinal/category in the trusted report and advance by one, without
        # claiming the full edge was shown or silently omitting later rows.
        best = _response(base, totals, total, scope, offset, visible, oversized=rows[offset])
    return best if fits(best) else None
