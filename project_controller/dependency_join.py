"""Resolve a complete checkpoint in two passes, without a resident project graph."""

from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from secrets import randbelow
from shutil import disk_usage
from tempfile import TemporaryFile
from threading import Event
from typing import IO

from .context_imports import _module
from .dependency_checkpoint import _Analysis, _verify_complete
from .dependency_graph import _candidate, _edge, _resolve_file, _symbols, _Targets
from .dependency_inventory import _PAGE_ROWS, InventoryPin, open_inventory
from .dependency_metadata import (
    PROFILES,
    Record,
    canonical,
    safe_module,
    sha,
)
from .dependency_snapshot import GraphPin, _Writer
from .json_input import decode_local_json


@dataclass(frozen=True)
class _Slot:
    offset: int
    size: int
    digest: str


@dataclass
class _Facts:
    stream: IO[bytes]
    writer: _Writer
    slots: list[_Slot] = field(default_factory=list)
    modules: dict[str, list[_Slot]] = field(default_factory=lambda: defaultdict(list))

    def collect(self, row: Record) -> None:
        self.writer.check()
        data = canonical(row)
        self.writer.reserve(len(data))
        slot = _Slot(self.stream.tell(), len(data), sha(data))
        if self.stream.write(data) != slot.size:
            raise OSError("Short graph scratch write.")
        self.slots.append(slot)
        module = _module(row["path"])
        if module:
            # Even an unsupported entry or an overlong child module label
            # conflicts with a same-named attribute. Never emit unsafe labels.
            self.modules[module].append(slot)

    def read(self, slot: _Slot) -> Record:
        self.stream.seek(slot.offset)
        data = self.stream.read(slot.size)
        if len(data) != slot.size or sha(data) != slot.digest:
            raise ValueError("Graph scratch facts changed.")
        return decode_local_json(data, max_depth=8)

    def resolve(self) -> None:
        profile = self.writer.profile

        # A Python module label can denote x.py and/or x/__init__.py.
        # Cache only their definitions, never their calls or a project-wide edge list.
        @lru_cache(maxsize=8)
        def definitions(module: str) -> tuple[dict[str, Record], dict[tuple[str, str], Record], list[Record]]:
            files = [self.read(slot) for slot in self.modules.get(module, ())]
            if len(files) > 1 and any(row["unique_module"] for row in files):
                raise ValueError("Conflicting module marked unique.")
            nodes, modules, functions = _symbols(files, profile)
            return modules, functions, [node for (_, name), node in nodes.items() if name == "<module>"]

        targets = _Targets(lambda name: definitions(name)[0].get(name),
                           lambda key: definitions(key[0])[1].get(key),
                           lambda name: definitions(name)[2] if safe_module(name) else [],
                           self.modules.__contains__)
        for number, slot in enumerate(self.slots, 1):
            self.writer.check()
            _emit_file(self.read(slot), targets, self.writer)
            if number % _PAGE_ROWS == 0:
                self.writer.work.inventory.advanced()


def _emit_file(row: Record, targets: _Targets, writer: _Writer) -> None:
    nodes, _, _ = _symbols([row], writer.profile)
    # The inventory proves each source path occurs once. Deduplication therefore
    # spans page breaks but needs only the current file's admitted occurrences.
    seen: set[tuple[str, str, str, int, int]] = set()

    def add(kind: str, source: Record, target: Record, location: list[int]) -> None:
        key = (kind, source["id"], target["id"], location[0], location[1])
        if key in seen:
            return
        seen.add(key)
        edge = (_candidate(source, target, location) if kind == "candidate_import"
                else _edge(kind, source, target, location))
        writer.append(edge)

    reasons = _resolve_file(row, nodes, targets, add)
    summary = {k: row[k] for k in ("path", "blob", "status", "unique_module", "functions")}
    writer.append({"file": dict(summary, issues=sorted(reasons))})


def build_graph(repository_path: str, state_dir: str, pin: InventoryPin, *, checkpoint: str,
                profile: str, byte_budget: int, cancel: Event | None = None, rebuild: bool = False,
                step_seconds: float | None = None) -> GraphPin:
    """Budget includes scratch and graph bytes. Only a returned pin identifies a result."""
    if type(byte_budget) is not int or byte_budget <= 0 or not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError("Invalid graph budget or profile.")
    if type(rebuild) is not bool:
        raise TypeError("Expected a boolean rebuild option.")
    inv = open_inventory(repository_path, state_dir, pin, step_seconds=step_seconds, cancel=cancel)
    work = _Analysis(inv, PROFILES[profile])
    # An explicit rebuild never depends on or replaces existing graph objects.
    copy = 1 + randbelow(2**63 - 1) if rebuild else 0
    writer = _Writer(work, checkpoint, min(byte_budget, disk_usage(state_dir).free), cancel, copy=copy)
    writer.check()
    with TemporaryFile(dir=state_dir) as stream:
        facts = _Facts(stream, writer)
        _verify_complete(work, checkpoint, cancel, collect=facts.collect)
        facts.resolve()
    return writer.finish()
