"""Compare two bounded invocations of the very same local advisory analyses."""

import json
import subprocess
from dataclasses import dataclass
from time import perf_counter

from .advisory_syntax import AdvisorySyntax
from .bounded_syntax import MAX_ENTRIES, MAX_ENTRY_BYTES, MAX_TOTAL_BYTES, ParseMode
from .diff_advisories import advisory_blocks
from .git_change_inventory import COMPARISON_SECONDS, ChangedPath, LocalGit


@dataclass(frozen=True)
class _Arm:
    trees: tuple[str, str]
    changes: list[ChangedPath]
    blocks: dict[str, dict[str, object]]
    reads: bytes
    counts: dict[str, int]
    expired: bool
    elapsed_ms: int

    def summary(self) -> dict[str, object]:
        size = len(json.dumps(self.blocks, ensure_ascii=True, separators=(",", ":")).encode("ascii"))
        return {**self.counts, "elapsed_ms": self.elapsed_ms, "deadline_reached": self.expired,
                "changed_paths": len(self.changes), "report_bytes": size,
                "block_status": {name: block["status"] for name, block in self.blocks.items()}}

    @property
    def incomplete(self) -> bool:
        return (self.expired or self.counts["identity_mismatches"] != 0
                or any(block["status"] == "partial" for block in self.blocks.values()))


def _observe(path: str, base: str, result: str, flags: set[str], mode: ParseMode) -> _Arm | None:
    start = perf_counter()
    try:
        # Distinct instance, inventory and existing total Git deadline for each arm.
        repo = LocalGit(path)
        trees = repo.tree(base), repo.tree(result)
        changes = repo.changes(*trees)
        syntax = AdvisorySyntax(repo, mode)
        blocks = advisory_blocks(repo, changes, flags, syntax)
        return _Arm(trees, changes, blocks, syntax.read_sequence, syntax.summary(), syntax.expired,
                    max(0, round((perf_counter() - start) * 1000)))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _outcome(off: _Arm | None, on: _Arm | None) -> tuple[str, bool | None]:
    if off is None or on is None:
        return "unavailable", None
    if off.trees != on.trees or off.changes != on.changes or off.reads != on.reads:
        return "noncomparable", None
    equal = off.blocks == on.blocks
    if off.incomplete or on.incomplete:
        return "incomplete", equal
    if not equal:
        return "different", False
    if all(block["status"] == "not_applicable" for block in off.blocks.values()):
        return "not_applicable", True
    if on.counts["parser_runs"] >= off.counts["parser_runs"]:
        return "no_parse_reduction", True
    return "equal", True


def compare_advisory_parse_reuse(path: str, base: str, result: str, flags: set[str]) -> int:
    off = _observe(path, base, result, flags, "off")
    on = _observe(path, base, result, flags, "on")
    status, equal = _outcome(off, on)
    trees = off.trees if off is not None and on is not None and off.trees == on.trees else None
    report = {"schema_version": 1, "kind": "advisory_parse_reuse_comparison",
              "base_commit": base, "result_commit": result,
              "base_tree": trees[0] if trees else None, "result_tree": trees[1] if trees else None,
              "status": status, "observations_equal": equal, "acceptance": "not_evaluated", "authorization": "not_evaluated",
              "off": off.summary() if off else None, "on": on.summary() if on else None,
              "limits": {"git_seconds_per_arm": COMPARISON_SECONDS, "cache_entries": MAX_ENTRIES,
                         "entry_source_bytes": MAX_ENTRY_BYTES, "retained_source_bytes": MAX_TOTAL_BYTES},
              "timing_note": "two_observations_off_then_on_order_and_cache_effects"}
    print(json.dumps(report, ensure_ascii=True, separators=(",", ":")))
    return 0 if status in {"equal", "no_parse_reduction"} else 4
