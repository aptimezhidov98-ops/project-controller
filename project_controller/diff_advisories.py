"""Select and run bounded Python advice without changing acceptance or authorization."""

import argparse
from dataclasses import dataclass

from .advisory_syntax import AdvisorySyntax
from .bounded_syntax import ParseMode
from .diff_complexity import compare_complexity
from .diff_duplicates import compare_duplicates
from .diff_module_calls import compare_default_calls, compare_module_calls
from .diff_test_loss import compare_tests, is_test_path
from .git_change_inventory import ChangedPath, LocalGit
from .python_function_inventory import read_function_diffs

ADVISORY_FLAGS = {
    "compare-complexity": "report advisory Python function branch counts across both commits",
    "compare-duplicates": "report new exact function-body repeats in the changed Python files",
    "compare-default-calls": "report newly present direct calls in defaults of module-level Python functions",
    "compare-module-calls": "report newly present standalone Python module-body calls",
    "compare-tests": "report removed conventional Python test definitions at their old locations",
}


@dataclass(frozen=True)
class AdvisoryOptions:
    flags: set[str]
    mode: ParseMode
    compare: bool
    risk: bool = False


def add_advisory_options(parser: argparse.ArgumentParser, supplied: set[str]) -> None:
    compare, mode = "--compare-advisory-parse-reuse", "--advisory-parse-reuse"
    if {compare, mode} & supplied:
        allowed = {compare, mode, "--repository", "--result", "--base", "--help"} | {"--" + key for key in ADVISORY_FLAGS}
        if any(flag.startswith("--") and flag not in allowed for flag in supplied):
            parser.error("Advisory parse reuse cannot be combined with evidence, context or assessment.")
        parser.add_argument(mode, action="append", choices=("on", "off"))
        parser.add_argument(compare, action="count", default=0)
    for name, help_text in ADVISORY_FLAGS.items():
        flag = "--" + name
        if flag in supplied:
            parser.add_argument(flag, action="count", default=0, help=help_text)


def advisory_options(args: argparse.Namespace, parser: argparse.ArgumentParser) -> AdvisoryOptions:
    flags = set()
    for name in ADVISORY_FLAGS:
        count = getattr(args, name.replace("-", "_"), 0)
        if count > 1:
            parser.error(f"Provide --{name} at most once.")
        if count:
            flags.add(name)
    mode = getattr(args, "advisory_parse_reuse", None)
    comparison = getattr(args, "compare_advisory_parse_reuse", 0)
    if mode is not None or comparison:
        groups = {"compare-module-calls", "compare-default-calls"}
        consumers = len(flags & groups) + bool(flags - groups)
        if consumers < 2 or comparison > 1 or (mode is not None and (len(mode) != 1 or comparison)):
            parser.error("Choose one reuse mode or comparison and at least two distinct advisory parser consumers.")
    risk = getattr(args, "risk_review", 0)
    if risk > 1:
        parser.error("Provide --risk-review at most once.")
    return AdvisoryOptions(flags, "on" if mode == ["on"] or risk else "off", bool(comparison), bool(risk))


def advisory_blocks(repository: LocalGit, changes: list[ChangedPath], advisories: set[str],
                    syntax: AdvisorySyntax | None = None) -> dict[str, dict[str, object]]:
    report: dict[str, dict[str, object]] = {}
    complexity = "compare-complexity" in advisories
    duplicates = "compare-duplicates" in advisories
    test_changes = [change for change in changes if change.status != "added" and is_test_path(change.path)]
    selected = changes if complexity or duplicates else test_changes
    functions_requested = complexity or duplicates or "compare-tests" in advisories
    files = read_function_diffs(repository, selected, with_body=duplicates, advisory=syntax) if functions_requested else []
    if complexity:
        report["complexity"] = compare_complexity(files)
    if duplicates:
        report["duplication"] = compare_duplicates(files)
    if "compare-tests" in advisories:
        paths = {change.path for change in test_changes}
        report["test_comparison"] = compare_tests([file for file in files if file.path in paths])
    if "compare-module-calls" in advisories:
        report["module_calls"] = compare_module_calls(repository, changes, advisory=syntax)
    if "compare-default-calls" in advisories:
        report["default_calls"] = compare_default_calls(repository, changes, advisory=syntax)
    return report
