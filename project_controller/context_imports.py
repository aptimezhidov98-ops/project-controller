"""Find literal import hints, not call sites or coverage, in one exact local tree."""

import subprocess
from collections import Counter
from dataclasses import dataclass

from .diff_complexity import ComplexityFile
from .diff_test_loss import is_test_path
from .git_change_inventory import LocalGit, TreePythonFile
from .python_imports import collect_imports
from .quality import MAX_SOURCE_BYTES

_MAX_SCAN_FILES = 48
_UNAVAILABLE = (OSError, ValueError, subprocess.SubprocessError)


@dataclass(frozen=True)
class ImportHint:
    path: str
    line: int
    symbol: str


@dataclass(frozen=True)
class ContextImports:
    hints: list[ImportHint]
    scanned: int = 0
    total: int = 0
    unverified: int = 0
    ambiguous: int = 0
    unavailable_targets: int = 0
    listing_unavailable: bool = False


def _module(path: str) -> str | None:
    parts = path.removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts.pop()
    if not parts or not all(part.isascii() and part.isidentifier() for part in parts):
        return None
    return ".".join(parts)


def _targets(changed: list[ComplexityFile], files: list[TreePythonFile]) -> tuple[dict[str, set[str]], int, int]:
    counts = Counter(_module(file.path) for file in files)
    targets: dict[str, set[str]] = {}
    ambiguous = 0
    unavailable = 0
    for row in changed:
        if row["reason"] is not None:
            unavailable += 1
            continue
        module = _module(row["path"])
        names = {function["name"] for function in row["functions"]
                 if "." not in function["name"] and function["change"] != "removed"}
        if not names:
            continue
        if module is None:
            unavailable += 1
        elif counts[module] == 1:
            targets[module] = names
        else:
            ambiguous += 1
    return targets, ambiguous, unavailable


def _inspect_file(repository: LocalGit, file: TreePythonFile, targets: dict[str, set[str]], *, max_tokens: int
                  ) -> tuple[list[ImportHint], bool]:
    if file.blob is None:
        return [], True
    try:
        refs, issues = collect_imports(repository.blob(file.blob, MAX_SOURCE_BYTES), file.path,
                                       max_tokens=max_tokens)
    except _UNAVAILABLE:
        return [], True
    matched: dict[str, int] = {}
    for ref in refs:
        for name in set(ref.members) & targets.get(ref.module, set()):
            symbol = f"{ref.module}.{name}"
            matched[symbol] = min(ref.line, matched.get(symbol, ref.line))
    return [ImportHint(file.path, line, symbol) for symbol, line in sorted(matched.items())], bool(issues) or any(
        "*" in ref.members for ref in refs)


def _select_scan_files(files: list[TreePythonFile]) -> list[TreePythonFile]:
    """Share limited slots without changing the order of reported hints."""
    tests: list[TreePythonFile] = []
    ordinary: list[TreePythonFile] = []
    for file in sorted(files, key=lambda item: item.path):
        group = tests if is_test_path(file.path) else ordinary
        group.append(file)
    # This is the subset from alternating tests and ordinary files, starting with a test.
    # Return it in the existing tests-first presentation order.
    test_count = min(len(tests), max((_MAX_SCAN_FILES + 1) // 2, _MAX_SCAN_FILES - len(ordinary)))
    return tests[:test_count] + ordinary[:_MAX_SCAN_FILES - test_count]


def locate_context_imports(repository: LocalGit, tree: str, changed: list[ComplexityFile], *,
                           max_tokens: int) -> ContextImports:
    try:
        files = repository.python_files(tree)
    except _UNAVAILABLE:
        return ContextImports([], listing_unavailable=True)
    targets, ambiguous, unavailable = _targets(changed, files)
    if not targets:
        return ContextImports([], total=len(files), ambiguous=ambiguous, unavailable_targets=unavailable)
    selection = _select_scan_files(files)
    hints: list[ImportHint] = []
    unverified = 0
    for file in selection:
        found, unknown = _inspect_file(repository, file, targets, max_tokens=max_tokens)
        hints.extend(found)
        unverified += unknown
    return ContextImports(hints, len(selection), len(files), unverified, ambiguous, unavailable)
