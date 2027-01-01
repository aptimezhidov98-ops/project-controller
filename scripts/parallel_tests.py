"""Run the full controller unittest suite in spawned workers, one module per task."""

import argparse
import importlib.util
import io
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from functools import lru_cache

from scripts.check_ci_properties import CURRENT_REQUIRED_PROPERTIES, LocalPropertyResult

Group = unittest.TestCase | unittest.TestSuite


def test_ids(group: Group) -> Iterator[str]:
    if isinstance(group, unittest.TestSuite):
        for child in group:
            yield from test_ids(child)
    else:
        yield group.id()


def plan(groups: list[Group]) -> list[tuple[str, ...]]:
    batches = [tuple(test_ids(group)) for group in groups]
    counts = Counter(name for batch in batches for name in batch)
    if not counts or any(count != 1 for count in counts.values()):
        raise ValueError("Empty discovery or duplicate test IDs.")
    return batches


def expected_skips(*, windows: bool, properties: bool) -> dict[str, str]:
    allowed = {}
    if windows:
        allowed["test_diff_change_context.DiffChangeContextTests.test_control_characters_cannot_inject_lines"] = (
            "Line breaks are not legal in Windows path components")
    if not properties:
        prefix = "unittest.loader.ModuleSkipped."
        allowed[prefix + "test_history_freshness_properties"] = "install Hypothesis to run generated history checks"
        allowed[prefix + "test_reservation_snapshot_properties"] = (
            "install Hypothesis to run generated reservation snapshot checks")
        allowed[prefix + "test_protocol_traces_properties"] = "install Hypothesis to run generated protocol traces"
    return allowed


def complete(passed: set[str], skipped: dict[str, str], *, properties: bool, windows: bool,
             strict_local: bool = False) -> bool:
    if strict_local:
        # The local developer gate requires Hypothesis and a complete,
        # skip-free run even on a platform where CI allows named skips.
        return bool(passed) and properties and not skipped and CURRENT_REQUIRED_PROPERTIES <= passed
    return (bool(passed) and skipped == expected_skips(windows=windows, properties=properties)
            and (not properties or CURRENT_REQUIRED_PROPERTIES <= passed))


class ObservedResult(LocalPropertyResult):
    """Keep per-test IDs alongside the local check's active-case validation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started: list[str] = []
        self.passed: list[str] = []
        self.stopped: list[str] = []

    def startTest(self, test: unittest.TestCase) -> None:
        self.started.append(test.id())
        super().startTest(test)

    def stopTest(self, test: unittest.TestCase) -> None:
        self.stopped.append(test.id())
        super().stopTest(test)

    def addSuccess(self, test: unittest.TestCase) -> None:
        self.passed.append(test.id())
        super().addSuccess(test)


@dataclass
class BatchResult:
    started: tuple[str, ...]
    passed: tuple[str, ...]
    skipped: tuple[tuple[str, str], ...]
    ok: bool
    elapsed: float
    log: str

    def matches(self, expected: tuple[str, ...]) -> bool:
        terminal = self.passed + tuple(name for name, _ in self.skipped)
        return self.ok and self.started == expected and Counter(terminal) == Counter(expected)


def run_group(group: Group) -> BatchResult:
    stream = io.StringIO()
    runner = unittest.TextTestRunner(stream=stream, verbosity=2, resultclass=ObservedResult)
    start = time.perf_counter()
    result = runner.run(group)
    elapsed = time.perf_counter() - start
    if not isinstance(result, ObservedResult):
        raise TypeError("Unexpected unittest result.")
    return BatchResult(tuple(result.started), tuple(result.passed),
                       tuple((case.id(), reason) for case, reason in result.skipped),
                       result.consistent and result.active is None
                       and result.wasSuccessful() and not result.shouldStop and not result.expectedFailures
                       and result.started == result.stopped and result.testsRun == len(result.started),
                       elapsed, stream.getvalue())


def discover() -> list[Group]:
    # Preserve the loader's module suites so setUpClass and module fixtures stay together.
    return list(unittest.TestLoader().discover("tests"))


@lru_cache(maxsize=1)
def worker_groups() -> list[Group]:
    return discover()


def isolate(root: str) -> None:
    folder = tempfile.mkdtemp(dir=root)
    tempfile.tempdir = folder
    for name in ("TMPDIR", "TMP", "TEMP"):
        os.environ[name] = folder


def execute(index: int, expected: tuple[str, ...]) -> BatchResult:
    # Each spawned interpreter discovers once. Even dynamically generated SkipTest
    # cases remain in that interpreter and never have to be pickled.
    group = worker_groups()[index]
    if tuple(test_ids(group)) != expected:
        raise ValueError(f"Worker discovery changed for group {index}.")
    return run_group(group)


def run(workers: int, *, strict_local: bool = False) -> bool:
    if strict_local and importlib.util.find_spec("hypothesis") is None:
        print("INCOMPLETE: Hypothesis is required in strict local mode.", file=sys.stderr)
        return False
    started = time.perf_counter()
    batches = plan(discover())
    order = sorted(range(len(batches)), key=lambda index: -len(batches[index]))
    passed: set[str] = set()
    skipped: dict[str, str] = {}
    valid = True
    with (tempfile.TemporaryDirectory(prefix="pc-") as root,
          ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
                              initializer=isolate, initargs=(root,)) as pool):
        tasks = {pool.submit(execute, index, batches[index]): index for index in order if batches[index]}
        for task in as_completed(tasks):
            expected = batches[tasks[task]]
            result = task.result()
            if not result.matches(expected):
                valid = False
                print(f"Failed or incomplete group starting with {expected[0]}", result.log, file=sys.stderr)
                continue
            passed.update(result.passed)
            skipped.update(result.skipped)
            for name in result.passed:
                print("PASS", name)
            for name, reason in result.skipped:
                print("SKIP", name, reason)
            print(f"TIME {expected[0].split('.')[0]} {result.elapsed:.3f}s", flush=True)

    properties = importlib.util.find_spec("hypothesis") is not None
    observed = len(passed) + len(skipped)
    planned = sum(map(len, batches))
    ok = (valid and observed == planned and
          complete(passed, skipped, properties=properties, windows=os.name == "nt", strict_local=strict_local))
    print(f"workers={workers} planned={planned} passed={len(passed)} skipped={len(skipped)} "
          f"seconds={time.perf_counter() - started:.3f} result={'OK' if ok else 'FAILED'}")
    if not ok:
        print("Check failures, test IDs, required properties and unexpected skips.", file=sys.stderr)
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, required=True, choices=(1, 2, 3))
    parser.add_argument("--strict-local", action="store_true",
                        help="require Hypothesis and a skip-free full local suite")
    args = parser.parse_args()
    return int(not run(args.workers, strict_local=args.strict_local))


if __name__ == "__main__":
    sys.exit(main())
