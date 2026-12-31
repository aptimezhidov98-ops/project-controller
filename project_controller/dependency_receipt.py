"""One private resume/selection receipt for a registered project's map profile."""

import errno
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from shutil import disk_usage
from time import monotonic

from .claim import _check_lock_path
from .dependency_checkpoint import AnalysisCheckpoint
from .dependency_inventory import InventoryPin, _bounded_int
from .dependency_map import _bind
from .dependency_metadata import PROFILES, DependencyLimit, canonical, sha
from .dependency_publication import Publication, _move
from .dependency_snapshot import GraphPin
from .git_change_inventory import COMPARISON_SECONDS, exact_oid
from .history_lock import history_lock
from .json_input import decode_local_json
from .lessons import _private_access, _read_private
from .project_plan_save import PublicationUnconfirmed, _at, _temporary
from .project_plan_view import (
    BoundPlanBytes,
    FileStamp,
    confirm_bound_file,
    require_project_available,
)
from .task_plan import is_input_revision
from .workspace_store import Project

_KIND = "dependency-session-v1"
_LIMIT = 8192


class ReceiptUnconfirmed(ValueError):
    """Never infer a trusted resume or selection from an invalid receipt."""


class SessionBusy(TimeoutError):
    """Another cooperating worker holds the project's profile lock."""


@dataclass(frozen=True)
class ResumePoint:
    inventory: InventoryPin
    checkpoint: AnalysisCheckpoint | None = None


@dataclass(frozen=True)
class Selected:
    publication: Publication
    checkpoint: AnalysisCheckpoint


@dataclass(frozen=True)
class Receipt:
    project_id: str
    binding: str
    profile: str
    analyzer: str
    work: ResumePoint | None = None
    last_good: Selected | None = None
    pending: GraphPin | None = None
    previous_verified: GraphPin | None = None
    accepting: bool = False


def _document(receipt: Receipt) -> bytes:
    payload = {"kind": _KIND, **asdict(receipt)}
    return canonical({**payload, "sha256": sha(canonical(payload))})


def _inventory(raw: dict, binding: str) -> InventoryPin:
    pin = InventoryPin(**raw)
    if pin.binding != binding or not exact_oid(pin.commit) or not exact_oid(pin.tree) or not is_input_revision(pin.digest):
        raise ReceiptUnconfirmed("Inventory receipt input unconfirmed.")
    return pin


def _checkpoint(raw: dict) -> AnalysisCheckpoint:
    point = AnalysisCheckpoint(**raw)
    if (not is_input_revision(point.digest) or not _bounded_int(point.next_file, 0, 65536)
            or type(point.complete) is not bool):
        raise ReceiptUnconfirmed("Checkpoint receipt input unconfirmed.")
    return point


def _graph(raw: dict, identity: Receipt) -> GraphPin:
    pin = GraphPin(**{**raw, "inventory": _inventory(raw["inventory"], identity.binding)})
    if (pin.profile != identity.profile or not _bounded_int(pin.copy, 0, 2**63 - 1)
            or not is_input_revision(pin.checkpoint) or not is_input_revision(pin.digest)):
        raise ReceiptUnconfirmed("Graph receipt input unconfirmed.")
    return pin


def _selected(raw: dict, identity: Receipt) -> Selected:
    selection = raw["publication"]
    pin = _graph(selection["pin"], identity)
    stamp = FileStamp(**selection["stamp"])
    revision = selection["revision"]
    point = _checkpoint(raw["checkpoint"])
    if (not point.complete or point.digest != pin.checkpoint or not is_input_revision(revision)
            or any(type(value) is not int for value in asdict(stamp).values())
            or stamp.device < 0 or stamp.inode <= 0 or not 1 <= stamp.size <= 4096):
        raise ReceiptUnconfirmed("Selected receipt input unconfirmed.")
    return Selected(Publication(pin, revision, stamp), point)


def _work(raw: dict, binding: str) -> ResumePoint:
    return ResumePoint(_inventory(raw["inventory"], binding),
                       _checkpoint(raw["checkpoint"]) if raw["checkpoint"] is not None else None)


def _decode(data: bytes, identity: Receipt) -> Receipt:
    try:
        raw = decode_local_json(data, max_depth=8)
        work = _work(raw["work"], identity.binding) if raw["work"] is not None else None
        last = _selected(raw["last_good"], identity) if raw["last_good"] is not None else None
        pending = _graph(raw["pending"], identity) if raw["pending"] is not None else None
        previous = _graph(raw["previous_verified"], identity) if raw["previous_verified"] is not None else None
        receipt = Receipt(identity.project_id, identity.binding, identity.profile, identity.analyzer,
                          work, last, pending, previous, raw["accepting"])
    except (TypeError, KeyError, ValueError) as error:
        raise ReceiptUnconfirmed("Malformed map receipt.") from error
    if pending is not None and (work is None or work.checkpoint is None or not work.checkpoint.complete
                                or pending.inventory != work.inventory or pending.checkpoint != work.checkpoint.digest):
        raise ReceiptUnconfirmed("Unconfirmed pending graph receipt.")
    if (type(receipt.accepting) is not bool or (receipt.previous_verified is not None and last is None)
            or (receipt.accepting and (last is None or work is not None or pending is not None))):
        raise ReceiptUnconfirmed("Unconfirmed receipt acceptance state.")
    if data != _document(receipt):
        raise ReceiptUnconfirmed("Map receipt identity or integrity unconfirmed.")
    return receipt


class ReceiptStore:
    """Use the existing checked private-directory, staged write and lock primitives.

    The lock spans one cooperative session, including yielded steps; a dead
    process releases it. The receipt is separate from the graph pointer and
    does not duplicate facts, graph rows, or workspace history.
    """

    def __init__(self, project: Project, state_dir: str, profile: str) -> None:
        require_project_available(project)
        if not isinstance(profile, str) or profile not in PROFILES:
            raise ValueError("Invalid map profile.")
        self.binding, _, self.scope = _bind(project.path, state_dir)
        if (self.binding.repository.path, self.binding.repository.device, self.binding.repository.inode) != (
                project.path, project.device, project.inode):
            raise ReceiptUnconfirmed("Registered project identity changed.")
        self.identity = Receipt(project.id, self.binding.digest, profile, PROFILES[profile].analyzer)
        self.path = Path(self.binding.state.path) / f"{_KIND}-{profile}.json"
        self.observed: BoundPlanBytes | None = None
        self.receipt = self.identity
        self._locked = False

    def _scope(self) -> None:
        # Each receipt observation is a distinct, bounded Git metadata check.
        # Never renew a long-running analysis step or forget its original scope.
        self.scope.repository.deadline = monotonic() + COMPARISON_SECONDS
        self.scope.confirm()
        self.binding.confirm()

    def _observe(self) -> BoundPlanBytes | None:
        self._scope()
        with _private_access(self.binding.state) as parent:
            try:
                os.lstat(_at(self.binding.state, self.path.name, parent), dir_fd=parent)
            except FileNotFoundError:
                self.binding.confirm()
                return None
        try:
            observed = _read_private(self.binding.state, self.path.name, _LIMIT)
            _decode(observed.data, self.identity)
        except (ValueError, OSError) as error:
            raise ReceiptUnconfirmed("Map receipt could not be verified.") from error
        self.binding.confirm()
        return observed

    def load(self) -> Receipt:
        observed = self._observe()
        self.receipt = self.identity if observed is None else _decode(observed.data, self.identity)
        self.observed = observed
        return self.receipt

    def confirm(self) -> None:
        if self._observe() != self.observed:
            raise ReceiptUnconfirmed("Map receipt changed.")

    @contextmanager
    def locked(self) -> Iterator[None]:
        self._scope()
        _check_lock_path(self.path)
        entered = False
        try:
            with history_lock(self.path, create_parents=False):
                entered = True
                self.binding.confirm()
                self.load()
                self._locked = True
                try:
                    yield
                finally:
                    self._locked = False
        except TimeoutError as error:
            if not entered:
                raise SessionBusy("Map session already active.") from error
            raise

    def _commit(self, data: bytes, verify: Callable[[], None] | None) -> BoundPlanBytes:
        state = self.binding.state
        attempted = False
        try:
            self._scope()
            with (_private_access(state) as parent,
                  _temporary(state, parent, data, consume=True) as (temp, identity)):
                staged = _read_private(state, Path(temp).name, _LIMIT)
                if staged.data != data or (staged.stamp.device, staged.stamp.inode) != identity:
                    raise ReceiptUnconfirmed("Staged map receipt changed.")
                self.confirm()
                if verify is not None:
                    verify()
                    self._scope()
                # The proof may take time. Recheck both the staged bytes'
                # identity and the expected prior receipt at the last CAS
                # boundary, so neither can be replaced during verification.
                if self.observed is not None:
                    confirm_bound_file(state, str(self.path), self.observed.stamp)
                confirm_bound_file(state, str(self.path.with_name(Path(temp).name)), staged.stamp)
                self.binding.confirm()
                attempted = True
                _move(temp, self.path, parent, first=self.observed is None)
                published = self._observe()
                if (published is None or published.data != data
                        or (published.stamp.device, published.stamp.inode) != identity):
                    raise ReceiptUnconfirmed("Published map receipt changed.")
                if verify is not None:
                    verify()
                    confirm_bound_file(state, str(self.path), published.stamp)
                    self.binding.confirm()
                return published
        except (Exception, KeyboardInterrupt) as error:
            if attempted:
                raise PublicationUnconfirmed("Map receipt may have changed; reopen before retrying.") from error
            raise

    def save(self, receipt: Receipt, *, verify: Callable[[], None] | None = None) -> None:
        if not self._locked:
            raise ReceiptUnconfirmed("Map receipt write requires the session lock.")
        data = _document(receipt)
        if len(data) > _LIMIT:
            raise DependencyLimit("Map receipt exceeds its bound.")
        if disk_usage(self.path.parent).free < len(data):
            raise OSError(errno.ENOSPC, "Insufficient space for map receipt.")
        _decode(data, self.identity)
        observed = self._commit(data, verify)
        self.receipt, self.observed = receipt, observed
