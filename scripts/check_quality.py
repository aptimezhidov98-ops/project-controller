"""Run reproducible developer checks without adding application dependencies."""

import argparse
import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_REQUIRED = ("ruff", "mypy", "hypothesis")
_LINT = "E4,E7,E9,F,I,B023,SIM117,TRY004,RUF012"


def _statics() -> bool:
    commands = (
        ("ruff", "check", "--isolated", "--no-cache", "--target-version", "py310",
         "--select", _LINT, "project_controller", "tests", "examples", "scripts"),
        ("ruff", "check", "--isolated", "--no-cache", "--target-version", "py310",
         "--select", "C901", "project_controller"),
        ("mypy", "--no-incremental", "--config-file=", "--python-version", "3.10",
         "--check-untyped-defs", "project_controller"),
    )
    ok = True
    for command in commands:
        print("+ python -m " + " ".join(command), flush=True)
        status = subprocess.run([sys.executable, "-B", "-m", *command], cwd=_ROOT, check=False).returncode
        ok = status == 0 and ok
    return ok


def _suite(pattern: str) -> bool:
    print(f"+ unittest discover -s tests -p {pattern!r}", flush=True)
    suite = unittest.TestLoader().discover(str(_ROOT / "tests"), pattern=pattern)
    if pattern == "test*.py":
        from scripts.check_ci_properties import LocalPropertyResult

        planned = suite.countTestCases()
        outcome = unittest.TextTestRunner(verbosity=1, resultclass=LocalPropertyResult).run(suite)
        assert isinstance(outcome, LocalPropertyResult)
        if not outcome.current_complete(planned):
            print("INCOMPLETE: failed, skipped or missing required full-suite checks.", file=sys.stderr)
            return False
        return True
    outcome = unittest.TextTestRunner(verbosity=1).run(suite)
    if not outcome.testsRun or outcome.skipped:
        print(f"INCOMPLETE: {outcome.testsRun} tests run, {len(outcome.skipped)} skipped.", file=sys.stderr)
        return False
    return outcome.wasSuccessful()


def _focused(patterns: list[str]) -> bool:
    # Each discovery of a Hypothesis test needs a fresh Python process.
    worker = "import sys; from scripts.check_quality import _suite; sys.exit(not _suite(sys.argv[1]))"
    ok = True
    for pattern in patterns:
        result = subprocess.run([sys.executable, "-B", "-c", worker, pattern], cwd=_ROOT, check=False)
        ok = result.returncode == 0 and ok
    return ok


def _with_coverage(paths: list[str]) -> bool:
    if importlib.util.find_spec("coverage") is None:
        print("Coverage.py is unavailable; optional changed-file coverage was not measured.", file=sys.stderr)
        return _suite("test*.py")

    from coverage import Coverage
    from coverage.exceptions import CoverageException

    # No .coverage file is needed to show the report for the current run.
    meter = Coverage(data_file=None, config_file=False, source_pkgs=["project_controller"])
    with meter.collect():
        ok = _suite("test*.py")
    try:
        meter.report(include=paths or None, show_missing=True)
    except CoverageException as error:
        # Distinguish tool failure from a passing, complete quality run.
        print(f"INCOMPLETE: Coverage.py could not produce a report ({type(error).__name__}).",
              file=sys.stderr)
        return False
    return ok


def _strict_full(workers: int) -> bool:
    # Preserve the existing runner's complete test-ID accounting, but do
    # not inherit CI-specific skips in the local quality gate.
    print("Coverage explicitly disabled; coverage was not measured.", flush=True)
    command = [sys.executable, "-B", "-m", "scripts.parallel_tests", "--workers", str(workers), "--strict-local"]
    return subprocess.run(command, cwd=_ROOT, check=False).returncode == 0


def _run_suites(patterns: list[str], paths: list[str] | None = None, *,
                workers: int = 1, no_coverage: bool = False) -> bool:
    focused_ok = _focused(patterns)
    tested = _strict_full(workers) if no_coverage else _with_coverage(paths or [])
    return tested and focused_ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", action="append", default=[], metavar="PATTERN",
                        help="also run a focused unittest filename pattern")
    parser.add_argument("--coverage-file", action="append", default=[], metavar="PATH",
                        help="show coverage for a changed project_controller module (repeatable)")
    parser.add_argument("--workers", type=int, choices=(1, 2), default=1,
                        help="full-suite workers in the explicit no-coverage mode")
    parser.add_argument("--no-coverage", action="store_true",
                        help="run the full strict local suite without measuring coverage")
    args = parser.parse_args()
    if args.no_coverage and args.coverage_file:
        parser.error("--coverage-file cannot be used with --no-coverage")
    if args.workers == 2 and not args.no_coverage:
        parser.error("--workers 2 requires --no-coverage; the default coverage mode remains serial")
    for path in args.coverage_file:
        candidate = (_ROOT / path).resolve()
        if (not candidate.is_relative_to(_ROOT / "project_controller") or not candidate.is_file()
                or candidate.suffix != ".py"):
            parser.error("--coverage-file must name a Python file under project_controller")
    missing = [name for name in _REQUIRED if importlib.util.find_spec(name) is None]
    if missing:
        print("INCOMPLETE: missing required developer checks: " + ", ".join(missing), file=sys.stderr)
        return 2

    sys.path.insert(0, str(_ROOT))
    static_ok = _statics()
    paths = [str((_ROOT / path).resolve()) for path in args.coverage_file]
    tested = _run_suites(args.test, paths, workers=args.workers, no_coverage=args.no_coverage)
    return 0 if static_ok and tested else 1


if __name__ == "__main__":
    raise SystemExit(main())
