"""Run the trusted controller unittest suite once; optionally save a bounded local receipt."""

import importlib.util
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

# Direct script invocation previously worked without an installed controller package.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from project_controller.local_checks import (
    REQUIRED_PROPERTIES,
    TERMINAL,
    Event,
    LocalRun,
)
from project_controller.local_file import validate_local_path

# The current developer/CI gate has additional cases. The public v1 report
# still describes precisely its original four named properties.
CURRENT_REQUIRED_PROPERTIES = REQUIRED_PROPERTIES | frozenset(
    "test_protocol_traces_properties.ProtocolTraceProperties." + name for name in (
        "test_budgeted_restart_trace", "test_reassigned_late_receipt_trace", "test_claim_bound_credit_trace"))


class PropertyResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed_properties: set[str] = set()

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        if test.id() in REQUIRED_PROPERTIES:
            self.passed_properties.add(test.id())


class LocalPropertyResult(PropertyResult):
    """Count complete test lifecycles; project the original four names into a v1 receipt."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.active: unittest.TestCase | None = None
        self.terminal_events = 0
        self.consistent = True
        self.counts = {event.value: 0 for event in TERMINAL}
        self.states: dict[str, Event] = {}

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self.consistent &= self.active is None
        self.active, self.terminal_events = test, 0
        if test.id() in CURRENT_REQUIRED_PROPERTIES:
            self.states[test.id()] = Event.UNVERIFIED if test.id() in self.states else Event.NOT_OBSERVED

    def stopTest(self, test: unittest.TestCase) -> None:
        self.consistent &= test is self.active and self.terminal_events == 1
        self.active = None
        super().stopTest(test)

    def _record(self, test: unittest.TestCase, outcome: Event) -> None:
        self.consistent &= test is self.active
        self.terminal_events += 1
        self.counts[outcome.value] += 1
        if test.id() in self.states:
            self.states[test.id()] = outcome if self.states[test.id()] == Event.NOT_OBSERVED else Event.UNVERIFIED

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self._record(test, Event.PASSED)

    def addError(self, test: unittest.TestCase, err) -> None:
        super().addError(test, err)
        self._record(test, Event.ERROR)

    def addFailure(self, test: unittest.TestCase, err) -> None:
        super().addFailure(test, err)
        self._record(test, Event.FAILED)

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self._record(test, Event.SKIPPED)

    def addExpectedFailure(self, test: unittest.TestCase, err) -> None:
        super().addExpectedFailure(test, err)
        self._record(test, Event.EXPECTED_FAILURE)

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self._record(test, Event.UNEXPECTED_SUCCESS)

    def addSubTest(self, test: unittest.TestCase, subtest, err) -> None:
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._record(test, Event.FAILED if issubclass(err[0], test.failureException) else Event.ERROR)

    def receipt(self, planned: int) -> LocalRun:
        unsuccessful = any(self.counts[event.value] for event in (Event.FAILED, Event.ERROR, Event.UNEXPECTED_SUCCESS))
        if (not self.consistent or self.active is not None or self.shouldStop or self.testsRun != planned
                or self.wasSuccessful() == unsuccessful):
            return LocalRun.unfinished()
        return LocalRun("discoverable", "completed", {"run": self.testsRun, **self.counts},
                        {name: self.states.get(name, Event.MISSING) for name in sorted(REQUIRED_PROPERTIES)})

    def current_passed(self) -> set[str]:
        return {name for name, state in self.states.items() if state == Event.PASSED}

    def current_complete(self, planned: int) -> bool:
        return (self.receipt(planned).verdict()[1] == 0
                and CURRENT_REQUIRED_PROPERTIES <= self.current_passed())


def _run(*, local: bool = False) -> tuple[PropertyResult, int | None]:
    suite = unittest.defaultTestLoader.discover("tests")
    planned = suite.countTestCases() if local else None
    result_class = LocalPropertyResult if local else PropertyResult
    result = unittest.TextTestRunner(verbosity=2, resultclass=result_class).run(suite)
    assert isinstance(result, PropertyResult)
    return result, planned


def main() -> int:
    if importlib.util.find_spec("hypothesis") is None:
        print("Hypothesis is required in this CI job.", file=sys.stderr)
        return 1
    result, planned = _run(local=True)
    assert isinstance(result, LocalPropertyResult) and isinstance(planned, int)
    passed = result.current_passed()
    missing = CURRENT_REQUIRED_PROPERTIES - passed
    print(f"Required Hypothesis tests passed: {len(passed)}/{len(CURRENT_REQUIRED_PROPERTIES)}.",
          file=sys.stderr)
    for name in sorted(missing):
        print(f"Not passed: {name}", file=sys.stderr)
    return 0 if result.current_complete(planned) else 1


def _observe_once() -> tuple[LocalRun, int]:
    try:
        if importlib.util.find_spec("hypothesis") is None:
            return LocalRun.unfinished(unavailable=True), 1
        # Keep test names, tracebacks, messages and source out of the receipt and console.
        with open(os.devnull, "w", encoding="utf-8") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
            result, planned = _run(local=True)
        assert isinstance(result, LocalPropertyResult) and isinstance(planned, int)
        report = result.receipt(planned)
        report.validate()
        return report, int(report.verdict()[1] != 0)
    except KeyboardInterrupt:
        return LocalRun.unfinished(), 130
    except Exception:
        return LocalRun.unfinished(), 1


def cli(argv: list[str]) -> int:
    if not argv:
        return main()
    if len(argv) != 2 or argv[0] != "--local-report":
        print("Expected --local-report NEW_LOCAL_FILE.", file=sys.stderr)
        return 2
    root = Path(__file__).resolve().parents[1]
    if Path.cwd().resolve() != root or (root / "tests").is_symlink() or not (root / "tests").is_dir():
        print("Local reports require the trusted Project Controller checkout as the working directory.", file=sys.stderr)
        return 2
    try:
        validate_local_path(argv[1])
        if Path(argv[1]).resolve().is_relative_to(root / "tests"):
            print("Choose a report destination outside the discovered tests.", file=sys.stderr)
            return 2
        # Exclusive creation: never overwrite/follow an existing report or modify a project file.
        with open(argv[1], "x", encoding="ascii", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            report, code = _observe_once()
            json.dump(report.document(), stream, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            stream.write("\n")
    except (OSError, ValueError):
        print("Cannot create the selected local report.", file=sys.stderr)
        return 1
    print("Local unittest report written; it is not an attestation.", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(cli(sys.argv[1:]))
