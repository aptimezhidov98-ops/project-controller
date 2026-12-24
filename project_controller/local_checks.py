"""Describe the trusted controller suite or inspect its bounded, non-attested receipt."""

from collections import Counter
from dataclasses import dataclass
from enum import Enum

from .json_input import decode_local_json
from .local_file import read_local_bytes

PROFILE = "controller-unittest"
_SCHEMA = "local_unittest/v1"
MAX_BYTES = 16 * 1024
_MAX_TESTS = 1_000_000
_HISTORY = "test_history_freshness_properties.HistoryFreshnessProperties."
_SNAPSHOT = "test_reservation_snapshot_properties.SnapshotCapacityProperties."
REQUIRED_PROPERTIES = frozenset({
    _HISTORY + "test_number_loss_or_rollback_blocks_a_current_same_sha_update",
    _HISTORY + "test_lower_attempt_cannot_pass_after_arbitrary_unknown_and_absent_observations",
    _HISTORY + "test_wait_history_is_independent_of_nonterminal_order",
    _SNAPSHOT + "test_exact_capacity_follows_distinct_scope_limits_and_holds",
})


class Event(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"
    EXPECTED_FAILURE = "expected_failure"
    UNEXPECTED_SUCCESS = "unexpected_success"
    MISSING = "missing"
    UNVERIFIED = "unverified"
    NOT_OBSERVED = "not_observed"


TERMINAL = frozenset({Event.PASSED, Event.FAILED, Event.ERROR, Event.SKIPPED,
                      Event.EXPECTED_FAILURE, Event.UNEXPECTED_SUCCESS})


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("Invalid controller unittest report.")


@dataclass(frozen=True)
class LocalRun:
    """Counts are exact terminal test outcomes, not a reconstruction from test IDs."""

    tool: str
    suite: str
    counts: dict[str, int] | None
    properties: dict[str, Event]

    @classmethod
    def unfinished(cls, *, unavailable: bool = False) -> "LocalRun":
        return cls("tool_unavailable" if unavailable else "discoverable",
                   "not_started" if unavailable else "unverified", None,
                   dict.fromkeys(sorted(REQUIRED_PROPERTIES), Event.NOT_OBSERVED if unavailable else Event.UNVERIFIED))

    def validate(self) -> None:
        _require(set(self.properties) == REQUIRED_PROPERTIES)
        if self.suite != "completed":
            _require(self == self.unfinished(unavailable=self.suite == "not_started"))
            return
        _require(self.tool == "discoverable")
        if self.counts is None:
            raise ValueError("Missing counts.")
        _require(set(self.counts) == {"run", *(s.value for s in TERMINAL)})
        _require(all(type(n) is int and 0 <= n <= _MAX_TESTS for n in self.counts.values()))
        _require(sum(self.counts[s.value] for s in TERMINAL) == self.counts["run"])
        rows = Counter(self.properties.values())
        _require(Event.NOT_OBSERVED not in rows)
        _require(sum(rows.values()) - rows[Event.MISSING] <= self.counts["run"])
        _require(all(rows[s] <= self.counts[s.value] for s in TERMINAL))

    def document(self) -> dict[str, object]:
        return {"schema": _SCHEMA, "profile": PROFILE, "tool": self.tool, "suite": self.suite,
                "counts": self.counts, "properties": self.properties}

    def verdict(self) -> tuple[str, int]:
        if self.counts is None:
            return ("incomplete" if self.suite == "not_started" else "unverified"), 4
        if Event.UNVERIFIED in self.properties.values():
            return "unverified", 4
        if any(self.counts[s.value] for s in (Event.FAILED, Event.ERROR, Event.UNEXPECTED_SUCCESS)):
            return "failed", 3
        if (self.counts[Event.SKIPPED.value] or self.counts[Event.EXPECTED_FAILURE.value]
                or set(self.properties.values()) != {Event.PASSED}):
            return "incomplete", 4
        return "passed", 0


def _read_receipt(path: str, pin: str) -> LocalRun:
    raw = read_local_bytes(path, MAX_BYTES, expected_sha256=pin)
    doc = decode_local_json(raw, max_depth=3)
    _require(isinstance(doc, dict) and set(doc) == {"schema", "profile", "tool", "suite", "counts", "properties"})
    _require(doc["schema"] == _SCHEMA and doc["profile"] == PROFILE)
    _require(isinstance(doc["properties"], dict) and set(doc["properties"]) == REQUIRED_PROPERTIES)
    _require(doc["counts"] is None or isinstance(doc["counts"], dict))
    _require(isinstance(doc["tool"], str) and isinstance(doc["suite"], str))
    rows = {name: Event(doc["properties"][name]) for name in sorted(REQUIRED_PROPERTIES)}
    result = LocalRun(doc["tool"], doc["suite"], doc["counts"], rows)
    result.validate()
    return result


def inspect_local_checks(path: str | None, pin: str | None) -> tuple[dict[str, object], int]:
    view: dict[str, object] = {
        "schema": "local_checks/v1", "profile": PROFILE, "requirement": "full_unittest_and_four_properties",
        "source": "none", "result": "not_observed", "tool": "not_observed", "suite": "not_observed",
        "counts": None, "properties": dict.fromkeys(sorted(REQUIRED_PROPERTIES), Event.NOT_OBSERVED),
        "attestation": "not_attested", "acceptance": "not_evaluated",
    }
    if path is None and pin is None:
        return view, 0
    try:
        if path is None or pin is None:
            raise ValueError("Expected file and pin.")
        receipt = _read_receipt(path, pin)
    except (OSError, ValueError):
        view.update(source="unverified", result="unverified")
        return view, 4
    verdict, code = receipt.verdict()
    view.update(source="reported_from_local_run", result=verdict, tool=receipt.tool, suite=receipt.suite,
                counts=receipt.counts, properties=receipt.properties)
    return view, code
