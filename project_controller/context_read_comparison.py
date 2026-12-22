"""Compare two bounded local context observations, without printing their source or labels."""

import json
import subprocess
from dataclasses import dataclass
from time import perf_counter
from typing import Literal

from .change_context import ContextObservation, observe_change_context
from .context_imports import ReadMode
from .git_change_inventory import ChangedPath, LocalGit


@dataclass(frozen=True)
class _Arm:
    elapsed_ms: int
    trees: tuple[str, str] | None = None
    changes: list[ChangedPath] | None = None
    observation: ContextObservation | None = None

    def summary(self) -> dict[str, object]:
        obs = self.observation
        scan = obs.scan if obs else None
        return {
            "elapsed_ms": self.elapsed_ms,
            "mode_used": scan.mode_used if scan else "not_run",
            "brief_bytes": len((obs.brief + "\n").encode("utf-8")) if obs else None,
            "changed_unverified": obs.changed_unverified if obs else None,
            "scanned": scan.scanned if scan else None,
            "total": scan.total if scan else None,
            "unverified": scan.unverified if scan else None,
            "ambiguous": scan.ambiguous if scan else None,
            "unavailable_targets": scan.unavailable_targets if scan else None,
            "listing_unavailable": scan.listing_unavailable if scan else None,
            "hints": len(scan.hints) if scan else None,
        }


def _elapsed(start: float) -> int:
    return max(0, round((perf_counter() - start) * 1000))


def _observe(path: str, base: str, result: str, mode: ReadMode) -> _Arm:
    start = perf_counter()
    try:
        repository = LocalGit(path)
        trees = repository.tree(base), repository.tree(result)
        changes = repository.changes(*trees)
        observation = observe_change_context(repository, base, result, changes, import_tree=trees[1], mode=mode)
    except (OSError, ValueError, subprocess.SubprocessError):
        return _Arm(_elapsed(start))
    return _Arm(_elapsed(start), trees, changes, observation)


_Status = Literal["equal", "different", "incomplete", "unavailable"]


def _outcome(first: _Arm, second: _Arm) -> tuple[_Status, bool | None]:
    left, right = first.observation, second.observation
    if left is None or right is None or left.scan is None or right.scan is None:
        return "unavailable", None
    if first.trees != second.trees or first.changes != second.changes or left.scan.selection != right.scan.selection:
        return "unavailable", None
    equal = left == right
    if left.incomplete or right.incomplete:
        return "incomplete", equal
    return ("equal" if equal else "different"), equal


def compare_direct_import_reads(path: str, base: str, result: str) -> int:
    """Use independent Git budgets, preserving all ordinary reading and analysis bounds."""
    first = _observe(path, base, result, "sequential")
    second = _observe(path, base, result, "auto")
    status, equal = _outcome(first, second)
    trees = first.trees if first.trees == second.trees else None
    report = {
        "schema_version": 1,
        "base_commit": base,
        "result_commit": result,
        "base_tree": trees[0] if trees else None,
        "result_tree": trees[1] if trees else None,
        "status": status,
        "observations_equal": equal,
        "sequential": first.summary(),
        "auto": second.summary(),
        "timing_note": "single_observation_cache_order_effects",
        "authorization": "not_evaluated",
        "acceptance": "not_evaluated",
    }
    print(json.dumps(report, ensure_ascii=True, separators=(",", ":")))
    return 0 if status == "equal" else 4
