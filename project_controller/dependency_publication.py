"""Explicit, local selection of a verified graph. No execution or assignment authority."""

import os
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from secrets import token_hex
from shutil import disk_usage
from threading import Event

from .claim import _check_lock_path
from .dependency_checkpoint import _Analysis, _verify_complete
from .dependency_inventory import InventoryPin, _confirm_stamps, _deadline
from .dependency_map import _bind, _Binding, _check_deadline
from .dependency_metadata import PROFILES, DependencyLimit, canonical, sha
from .dependency_snapshot import GraphPin, OpenGraph, _check, _prefix, open_graph
from .git_change_inventory import exact_oid
from .history_lock import history_lock
from .json_input import decode_local_json
from .lessons import _private_access, _read_private
from .project_plan_save import PublicationUnconfirmed, _at, _temporary
from .project_plan_view import FileStamp, confirm_bound_file
from .task_plan import is_input_revision
from .workspace_store import _publish_no_replace

_LIMIT = 4096
_KIND = "dependency-current-v1"


@dataclass(frozen=True)
class Publication:
    """Compare the exact observation, including a replacement with identical bytes."""

    pin: GraphPin
    revision: str
    stamp: FileStamp


def _path(binding: _Binding, profile: str) -> Path:
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError("Invalid graph profile.")
    return Path(binding.state.path) / f"{_KIND}-{profile}.json"


def _document(pin: GraphPin, revision: str) -> bytes:
    payload = {"kind": _KIND, "pin": asdict(pin), "revision": revision}
    return canonical({**payload, "sha256": sha(canonical(payload))})


def _decode(data: bytes, binding: _Binding, profile: str) -> tuple[GraphPin, str]:
    doc = decode_local_json(data, max_depth=4)
    try:
        raw = doc["pin"]
        inv = InventoryPin(**raw["inventory"])
        pin = GraphPin(**{**raw, "inventory": inv})
        revision = doc["revision"]
    except (TypeError, KeyError) as error:
        raise ValueError("Malformed graph selection.") from error
    _prefix(_KIND, pin.copy)
    if (pin.profile != profile or inv.binding != binding.digest or not exact_oid(inv.commit)
            or not exact_oid(inv.tree) or not all(is_input_revision(value) for value in
                                                (inv.digest, pin.checkpoint, pin.digest, revision))
            or data != _document(pin, revision)):
        raise ValueError("Unconfirmed graph selection.")
    return pin, revision


def _observe(binding: _Binding, profile: str) -> Publication | None:
    path = _path(binding, profile)
    with _private_access(binding.state) as parent:
        try:
            os.lstat(_at(binding.state, path.name, parent), dir_fd=parent)
        except FileNotFoundError:
            binding.confirm()
            return None
    observed = _read_private(binding.state, path.name, _LIMIT)
    pin, revision = _decode(observed.data, binding, profile)
    binding.confirm()
    return Publication(pin, revision, observed.stamp)


def observe_publication(repository_path: str, state_dir: str, *, profile: str,
                        step_seconds: float | None = None) -> Publication | None:
    """Capture before building. This observation alone does not authenticate a graph."""
    binding, repository, scope = _bind(repository_path, state_dir, deadline=_deadline(step_seconds))
    observed = _observe(binding, profile)
    scope.confirm()
    binding.confirm()
    if step_seconds is not None:
        _check_deadline(repository)
    return observed


class GraphHeadChanged(ValueError):
    """The selected committed input is no longer current."""


def _confirm_current(graph: OpenGraph, selected: Publication | None, cancel: Event | None,
                     *, facts: _Analysis | None = None, require_current: bool = True) -> None:
    # Observe the pointer first. A checkout during that read must invalidate the
    # selection even if the old and new commits have the same tree.
    inv = graph._inventory
    _check(inv, cancel)
    stamps = inv._stamps + graph._stamps
    if facts is not None:
        stamps += tuple(facts.stamps)
    _confirm_stamps(inv._binding, inv._scope, stamps)
    if require_current and inv._scope.repository.head_commit() != inv.pin.commit:
        raise GraphHeadChanged("Graph commit is no longer HEAD.")
    if selected is not None:
        target = _path(inv._binding, graph.pin.profile)
        confirm_bound_file(inv._binding.state, str(target), selected.stamp)
    _check(inv, cancel)


@dataclass(frozen=True)
class SelectionProof:
    """The exact verified graph and fact stamps, not a second resident graph."""

    publication: Publication
    graph: OpenGraph
    facts: _Analysis

    def confirm(self, *, require_current: bool, cancel: Event | None) -> None:
        self.graph._inventory.resume()
        _confirm_current(self.graph, self.publication, cancel, facts=self.facts, require_current=require_current)

    def confirm_retained(self, *, cancel: Event | None) -> None:
        """Verify historical graph/facts stamps without requiring its old pointer."""
        self.graph._inventory.resume()
        _confirm_current(self.graph, None, cancel, facts=self.facts, require_current=False)

    @contextmanager
    def locked(self) -> Iterator[None]:
        inv = self.graph._inventory
        inv.resume()
        _confirm_stamps(inv._binding, inv._scope, ())
        path = _path(inv._binding, self.graph.pin.profile)
        _check_lock_path(path)
        with history_lock(path, create_parents=False):
            yield


def _read_graph_and_facts(repository_path: str, state_dir: str, trusted: GraphPin, *,
                          cancel: Event | None, step_seconds: float | None) -> tuple[OpenGraph, _Analysis]:
    graph = open_graph(repository_path, state_dir, trusted, cancel=cancel, step_seconds=step_seconds)
    facts = _Analysis(graph._inventory, PROFILES[trusted.profile])
    _verify_complete(facts, trusted.checkpoint, cancel)
    return graph, facts


def verify_retained_selection(repository_path: str, state_dir: str, trusted: Publication, *,
                              cancel: Event | None = None, step_seconds: float | None = None) -> SelectionProof:
    """Retain verified historical graph/fact evidence from an independent prior selection."""
    graph, facts = _read_graph_and_facts(repository_path, state_dir, trusted.pin,
                                         cancel=cancel, step_seconds=step_seconds)
    proof = SelectionProof(trusted, graph, facts)
    proof.confirm_retained(cancel=cancel)
    return proof


def verify_retained_graph(repository_path: str, state_dir: str, trusted: GraphPin, *,
                          cancel: Event | None = None, step_seconds: float | None = None) -> OpenGraph:
    """Verify a retained candidate's graph AND facts without claiming current selection."""
    graph, facts = _read_graph_and_facts(repository_path, state_dir, trusted, cancel=cancel, step_seconds=step_seconds)
    graph._inventory.resume()
    _confirm_current(graph, None, cancel, facts=facts, require_current=False)
    return graph


def verify_selected_graph(repository_path: str, state_dir: str, *, trusted: GraphPin, selected: Publication,
                          require_current: bool, cancel: Event | None = None,
                          step_seconds: float | None = None) -> SelectionProof:
    """Reconfirm the entire independently retained selection after interruption.

    For historical reconciliation only, allow a committed pin other than HEAD.
    No selection is written, and its facts must still be complete and verified.
    """
    if selected.pin != trusted or type(require_current) is not bool:
        raise ValueError("No matching independently retained graph selection.")
    graph, facts = _read_graph_and_facts(repository_path, state_dir, trusted, cancel=cancel, step_seconds=step_seconds)
    proof = SelectionProof(selected, graph, facts)
    proof.confirm(require_current=require_current, cancel=cancel)
    return proof


def open_current_graph(repository_path: str, state_dir: str, *, trusted: GraphPin | None,
                       cancel: Event | None = None, step_seconds: float | None = None) -> OpenGraph | None:
    """None bypasses cache reads. Otherwise require an independently retained build pin."""
    if trusted is None:
        return None
    if cancel is not None and cancel.is_set():
        raise CancelledError
    observed = observe_publication(repository_path, state_dir, profile=trusted.profile, step_seconds=step_seconds)
    if observed is None or observed.pin != trusted:
        raise ValueError("No matching graph selection.")
    graph = open_graph(repository_path, state_dir, trusted, cancel=cancel, step_seconds=step_seconds)
    _confirm_current(graph, observed, cancel)
    return graph


def _move(temp: str, target: Path, parent: int | None, *, first: bool) -> None:
    if first:
        _publish_no_replace(Path(temp), target, parent)
    elif parent is None:
        os.replace(temp, target)
    else:
        os.replace(temp, target.name, src_dir_fd=parent, dst_dir_fd=parent)


@dataclass
class _Change:
    graph: OpenGraph
    facts: _Analysis
    expected: Publication | None
    cancel: Event | None
    attempted: bool = False

    def commit(self, target: Path, data: bytes, parent: int | None) -> Publication:
        inv = self.graph._inventory
        binding = inv._binding
        with _temporary(binding.state, parent, data, consume=True) as (temp, identity):
            name = Path(temp).name
            staged = _read_private(binding.state, name, _LIMIT)
            if staged.data != data or (staged.stamp.device, staged.stamp.inode) != identity:
                raise ValueError("Staged graph selection changed.")
            _check_lock_path(target)
            with history_lock(target, create_parents=False):
                if _observe(binding, self.graph.pin.profile) != self.expected:
                    raise ValueError("Graph selection changed.")
                _confirm_current(self.graph, self.expected, self.cancel, facts=self.facts)
                confirm_bound_file(binding.state, str(target.with_name(name)), staged.stamp)
                _check(inv, self.cancel)
                self.attempted = True
                _move(temp, target, parent, first=self.expected is None)
                return self.reopen(data, identity)

    def reopen(self, data: bytes, identity: tuple[int, int]) -> Publication:
        inv = self.graph._inventory
        selected = _observe(inv._binding, self.graph.pin.profile)
        if (selected is None or (selected.stamp.device, selected.stamp.inode) != identity
                or _document(selected.pin, selected.revision) != data):
            raise ValueError("Published graph selection changed.")
        _confirm_current(self.graph, selected, self.cancel, facts=self.facts)
        return selected


def publish_graph(repository_path: str, state_dir: str, pin: GraphPin, *,
                  expected: Publication | None, cancel: Event | None = None,
                  step_seconds: float | None = None,
                  retain_proof: Callable[[SelectionProof], None] | None = None) -> Publication:
    """Select a trusted candidate; optionally retain its already verified proof."""
    if retain_proof is not None and not callable(retain_proof):
        raise TypeError("Expected a publication proof receiver.")
    graph, facts = _read_graph_and_facts(repository_path, state_dir, pin, cancel=cancel, step_seconds=step_seconds)
    inv = graph._inventory
    change = _Change(graph, facts, expected, cancel)
    target = _path(inv._binding, pin.profile)
    data = _document(pin, token_hex(32))
    if len(data) > _LIMIT or disk_usage(target.parent).free < len(data):
        raise DependencyLimit("Insufficient space for graph selection.")
    try:
        with _private_access(inv._binding.state) as parent:
            selected = change.commit(target, data, parent)
        if retain_proof is not None:
            retain_proof(SelectionProof(selected, graph, facts))
        return selected
    except (Exception, KeyboardInterrupt) as error:
        if change.attempted:
            raise PublicationUnconfirmed("Graph selection may have changed. Reopen before retrying.") from error
        raise
