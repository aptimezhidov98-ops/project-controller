"""Bounded same-revision evidence kept separately from accepted report contents."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import NamedTuple

from .github import positive_integer

ATTEMPT_REGRESSION = "attempt_regression"
ATTEMPT_UNKNOWN = "attempt_unknown"
ATTEMPT_CONFLICT = "attempt_conflict"
ATTEMPT_EVIDENCE_ERROR = "attempt_evidence_unavailable"
HISTORY_SIZE_LIMIT = "history_size_limit"
ATTEMPT_DETAILS = {
    ATTEMPT_REGRESSION: "The observation contains an older attempt than local history records for the same run.",
    ATTEMPT_UNKNOWN: "GitHub omitted an attempt number already established by local history.",
    ATTEMPT_CONFLICT: "GitHub returned contradictory outcomes for the same attempt; confirm a newer completed attempt.",
    ATTEMPT_EVIDENCE_ERROR: "Local attempt evidence could not be verified.",
    HISTORY_SIZE_LIMIT: "Local history exceeded the supported snapshot size limit; existing data was not replaced.",
}
_MAX_TRACKED = 4096


class TerminalObservation(NamedTuple):
    """A linked terminal answer for a numbered attempt on the report's pinned SHA."""

    run_id: int
    attempt: int
    conclusion: str


class AttemptEvidenceError(ValueError):
    """Stored attempt evidence is invalid or exceeds its bound."""


def _terminal(run: dict) -> str | None:
    return run["conclusion"] if run["status"] == "completed" else None


@dataclass
class AttemptMemory:
    known: dict[int, tuple[int, str | None]] = field(default_factory=dict)
    conflicts: dict[int, int] = field(default_factory=dict)

    @classmethod
    def from_runs(cls, runs: list[dict]) -> "AttemptMemory":
        return cls({run["id"]: (run["run_attempt"], _terminal(run))
                    for run in runs if positive_integer(run["run_attempt"])})

    def decode(self, raw: object) -> None:
        if not isinstance(raw, dict) or set(raw) != {"known", "conflicts"}:
            raise AttemptEvidenceError()
        for key, size in (("known", 3), ("conflicts", 2)):
            rows = _validated(raw[key], size)
            if key == "known":
                for identifier, attempt, conclusion in rows:
                    previous = self.known.get(identifier)
                    if (previous is not None
                            and (attempt < previous[0]
                                 or (attempt == previous[0] and previous[1] not in (None, conclusion)))):
                        raise AttemptEvidenceError()
                    self.known[identifier] = attempt, conclusion
            else:
                self.conflicts = dict(rows)
        if len(self.known) > _MAX_TRACKED or any(
                identifier not in self.known or attempt > self.known[identifier][0]
                for identifier, attempt in self.conflicts.items()):
            raise AttemptEvidenceError()

    def payload(self, snapshot: dict | None) -> dict | None:
        baseline = self.from_runs(snapshot["workflow_runs"]) if snapshot is not None else self.from_runs([])
        if self == baseline:
            return None
        if len(self.known) > _MAX_TRACKED:
            raise AttemptEvidenceError()
        return {"known": [[identifier, *self.known[identifier]] for identifier in sorted(self.known)],
                "conflicts": [[identifier, self.conflicts[identifier]] for identifier in sorted(self.conflicts)]}

    def conflict_rows(self) -> list[list[int]]:
        return [[identifier, self.conflicts[identifier]] for identifier in sorted(self.conflicts)]

    def restore_conflicts(self, raw: object) -> None:
        self.conflicts = dict(_validated(raw, 2))
        self.known = {identifier: (attempt, None) for identifier, attempt in self.conflicts.items()}

    def note_conflicts(self, report: dict, terminal_observations: Iterable[TerminalObservation] = ()) -> None:
        for conflict in report.get("attempt_conflicts", []):
            identifier, attempt = conflict["run_id"], conflict["attempt"]
            highest, _ = self.known.get(identifier, (0, None))
            if attempt > highest:
                self.known[identifier] = (attempt, None)
            self.conflicts[identifier] = max(attempt, self.conflicts.get(identifier, 0))
        for observation in terminal_observations:
            self._compare_terminal(*observation)
        for run in report["workflow_runs"]:
            self._compare_terminal(run["id"], run["run_attempt"], _terminal(run))

    def _compare_terminal(self, run_id: int, attempt: int | None, conclusion: str | None) -> None:
        old, prior = self.known.get(run_id, (None, None))
        if attempt is not None and attempt == old and prior is not None and conclusion not in (None, prior):
            self.conflicts[run_id] = max(attempt, self.conflicts.get(run_id, 0))

    def blocking_reason(self, report: dict) -> str | None:
        rows = {run["id"]: run for run in report["workflow_runs"]}
        if self.conflicts and (report.get("wait_reason") != "completed" or not all(
                key in rows and positive_integer(rows[key]["run_attempt"])
                and rows[key]["run_attempt"] > attempt and _terminal(rows[key]) is not None
                for key, attempt in self.conflicts.items())):
            return ATTEMPT_CONFLICT
        unknown = False
        for key, (floor, _) in self.known.items():
            if key in rows:
                attempt = rows[key]["run_attempt"]
                if attempt is None:
                    unknown = True
                elif attempt < floor:
                    return ATTEMPT_REGRESSION
        return ATTEMPT_UNKNOWN if unknown else None

    def accept(self, runs: list[dict]) -> None:
        for identifier, (attempt, terminal) in self.from_runs(runs).known.items():
            before = self.known.get(identifier)
            if before is None or attempt != before[0] or terminal is not None:
                self.known[identifier] = attempt, terminal
        self.conflicts.clear()


def _validated(rows, width: int) -> list:
    if not isinstance(rows, list) or len(rows) > _MAX_TRACKED:
        raise AttemptEvidenceError()
    seen = set()
    for row in rows:
        if (not isinstance(row, list) or len(row) != width or not positive_integer(row[0])
                or not positive_integer(row[1]) or row[0] in seen
                or (width == 3 and row[2] is not None and not isinstance(row[2], str))):
            raise AttemptEvidenceError()
        seen.add(row[0])
    return rows
