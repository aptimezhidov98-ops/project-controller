"""Describe fixed trusted controller checks or inspect a bounded non-attested declaration."""

from collections import Counter
from dataclasses import asdict, dataclass
from enum import Enum

from .git_blob_batch import exact_oid
from .handoff import looks_sensitive
from .json_input import decode_local_json
from .local_file import read_local_bytes
from .task_plan import is_input_revision, is_task_id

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
# The explicit v2 profile and current developer/CI guard require these seven
# exact names. Do not silently reinterpret the historical v1 four-name receipt.
V2_REQUIRED_PROPERTIES = REQUIRED_PROPERTIES | frozenset(
    "test_protocol_traces_properties.ProtocolTraceProperties." + name for name in (
        "test_budgeted_restart_trace", "test_reassigned_late_receipt_trace", "test_claim_bound_credit_trace"))
CURRENT_REQUIRED_PROPERTIES = V2_REQUIRED_PROPERTIES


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


def _validate_terminal_counts(counts: dict[str, int], properties: dict[str, Event]) -> None:
    _require(set(counts) == {"run", *(s.value for s in TERMINAL)})
    _require(all(type(n) is int and 0 <= n <= _MAX_TESTS for n in counts.values()))
    _require(sum(counts[s.value] for s in TERMINAL) == counts["run"])
    rows = Counter(properties.values())
    _require(Event.NOT_OBSERVED not in rows)
    _require(sum(rows.values()) - rows[Event.MISSING] <= counts["run"])
    _require(all(rows[s] <= counts[s.value] for s in TERMINAL))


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
        _validate_terminal_counts(self.counts, self.properties)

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


STRICT_PROFILE = "controller-strict-quality-v2"
_STRICT_SCHEMA = "local_quality/v2"
_STATIC_CHECKS = ("ruff_lint", "ruff_complexity", "mypy")
STRICT_CHECKS = (*_STATIC_CHECKS, "unittest_strict")
_STATIC_STATES = {"passed", "failed", "unavailable", "unverified", "not_observed"}


@dataclass(frozen=True)
class LocalQualityBinding:
    """Independent expected logical identity, not a physical checkout observation."""

    project: str
    commit: str
    tree: str
    input_revision: str

    def __post_init__(self) -> None:
        _require(is_task_id(self.project) and not looks_sensitive(self.project)
                 and exact_oid(self.commit) and exact_oid(self.tree)
                 and is_input_revision(self.input_revision) and self.input_revision != "0" * 64)


def _shape(value: object, fields: set[str]) -> dict:
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("Invalid controller quality declaration.")
    return value


def _suite_declaration(value: object) -> tuple[dict | None, str]:
    if value is None:
        return None, "not_observed"
    suite = _shape(value, {"planned", "unique", "counts", "properties"})
    counts = _shape(suite["counts"], {"run", *(event.value for event in TERMINAL)})
    rows = _shape(suite["properties"], set(V2_REQUIRED_PROPERTIES))
    properties = {name: Event(rows[name]) for name in sorted(V2_REQUIRED_PROPERTIES)}
    _validate_terminal_counts(counts, properties)
    planned, unique = suite["planned"], suite["unique"]
    _require(type(planned) is int and 1 <= planned <= _MAX_TESTS and counts["run"] <= planned
             and type(unique) is int and 0 <= unique <= counts["run"])
    # Every recorded required name (even an unverified outcome) accounts for
    # one distinct ID. Zero distinct IDs cannot account for a nonempty run.
    _require((unique == 0) == (counts["run"] == 0)
             and sum(event != Event.MISSING for event in properties.values()) <= unique)
    # The counts and uniqueness are supplied assertions, not a discovery or
    # measurement. A repeated ID, omitted outcome or partial run cannot pass.
    if any(counts[event.value] for event in (Event.FAILED, Event.ERROR, Event.UNEXPECTED_SUCCESS)):
        status = "failed"
    elif unique != counts["run"] or Event.UNVERIFIED in properties.values():
        status = "unverified"
    elif planned != unique or counts["passed"] != planned or set(properties.values()) != {Event.PASSED}:
        status = "incomplete"
    else:
        status = "passed"
    return {"planned": planned, "unique": unique, "counts": counts, "properties": properties}, status


def _strict_view(binding: LocalQualityBinding | None) -> dict[str, object]:
    return {"schema": "local_checks/v2", "profile": STRICT_PROFILE, "report_schema": _STRICT_SCHEMA,
            "scope": "controller_or_synthetic_fixture_only", "binding_fields": list(LocalQualityBinding.__annotations__),
            "required_checks": list(STRICT_CHECKS), "required_properties": sorted(V2_REQUIRED_PROPERTIES),
            "binding": asdict(binding) if binding is not None else None,
            "binding_status": "not_checked" if binding is not None else "not_selected",
            "source": "none", "result": "not_observed", "checks": dict.fromkeys(STRICT_CHECKS, "not_observed"),
            "suite": None, "execution": "not_observed", "attestation": "not_attested",
            "acceptance": "not_evaluated", "authorization": "not_evaluated", "github_parity": "not_evaluated"}


def inspect_strict_quality(path: str | None, pin: str | None,
                           binding: LocalQualityBinding | None) -> tuple[dict[str, object], int]:
    """Compare a pinned declaration with independent expectations; never run it."""
    view = _strict_view(binding)
    if path is None and pin is None:
        return view, 0 if binding is None else 4  # description versus missing evidence
    try:
        if path is None or pin is None or binding is None or not is_input_revision(pin):
            raise ValueError("Missing expected binding or report pin.")
        document = _shape(decode_local_json(read_local_bytes(path, MAX_BYTES, expected_sha256=pin), max_depth=3),
                          {"schema", "profile", "binding", "checks", "suite"})
        _require(document["schema"] == _STRICT_SCHEMA and document["profile"] == STRICT_PROFILE)
        observed = LocalQualityBinding(**_shape(document["binding"], set(LocalQualityBinding.__annotations__)))
        if observed != binding:
            view.update(source="unverified", result="unverified", binding_status="mismatch")
            return view, 4
        checks = _shape(document["checks"], set(_STATIC_CHECKS))
        _require(all(isinstance(value, str) and value in _STATIC_STATES for value in checks.values()))
        suite, status = _suite_declaration(document["suite"])
    except (OSError, ValueError):
        view.update(source="unverified", result="unverified")
        return view, 4
    outcomes = {**checks, "unittest_strict": status}
    if "failed" in outcomes.values():
        result, code = "reported_failure", 3
    elif set(outcomes.values()) == {"passed"}:
        result, code = "reported_complete", 0
    else:
        result, code = "incomplete", 4
    view.update(source="pinned_declaration", result=result, binding_status="matches_expected", checks=outcomes, suite=suite)
    return view, code
