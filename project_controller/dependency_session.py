"""Managed map workflow for a local registered project, independent of Tk."""

from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from threading import Event

from . import dependency_publication as pub
from .dependency_checkpoint import AnalysisCheckpoint, AnalysisReuse
from .dependency_inventory import InventoryPin, save_inventory
from .dependency_join import build_graph
from .dependency_metadata import PROFILES
from .dependency_receipt import (
    ReceiptStore,
    ReceiptUnconfirmed,
    ResumePoint,
    Selected,
    SessionBusy,
)
from .dependency_run import AnalysisPolicy, AnalysisUpdate, _reason, managed_analysis
from .dependency_snapshot import GraphPin, OpenGraph, open_graph
from .git_change_inventory import LocalGit
from .workspace_store import Project


@dataclass(frozen=True)
class MapUpdate:
    """Progress/terminal observation, never a partial graph selection.

    Inventory/checkpoint describe retained work (which may be historical),
    except while listing an as-yet unconfirmed new input. The last_good pin
    is separate; analysis counters describe only the verified scan prefix,
    not graph-level dependency completeness.
    """

    stage: str
    profile: str
    analyzer: str
    reason: str | None = None
    inventory: InventoryPin | None = None
    checkpoint: AnalysisCheckpoint | None = None
    last_good: GraphPin | None = None
    analysis: AnalysisUpdate | None = None
    graph_counts: tuple[tuple[str, int], ...] = ()
    predecessor_warning: str | None = None


def _cancel(event: Event) -> None:
    if event.is_set():
        raise CancelledError


def open_saved_graph(project: Project, state_dir: str, *, profile: str,
                     cancel: Event | None = None, step_seconds: float = 25,
                     retain_proof: Callable[[pub.SelectionProof], None] | None = None) -> OpenGraph | None:
    """Open the independently retained last verified graph, possibly historical.

    Never infer freshness or a resume point from a pointer or discovered files.
    During uncertain receipt acceptance retain the predecessor only. If the
    accepted graph has since been damaged, the one independently retained
    predecessor is available as historical evidence. The caller must separately
    confirm current selection before labelling it current.
    """
    store = ReceiptStore(project, state_dir, profile)
    receipt = store.load()
    trusted = receipt.previous_verified if receipt.accepting else (
        receipt.last_good.publication.pin if receipt.last_good else None)
    if trusted is None:
        return None
    proof = None
    try:
        # A final receipt move and a failed post-move proof are not
        # distinguishable from a successful marker using its bytes alone.
        # Reconfirm complete facts for the candidate, not just its graph.
        if receipt.accepting:
            graph = open_graph(project.path, state_dir, trusted, cancel=cancel, step_seconds=step_seconds)
        else:
            assert receipt.last_good is not None
            proof = pub.verify_retained_selection(project.path, state_dir, receipt.last_good.publication,
                                                  cancel=cancel, step_seconds=step_seconds)
            graph = proof.graph
    except (ValueError, OSError, MemoryError):
        if receipt.accepting or receipt.previous_verified is None:
            raise
        graph = open_graph(project.path, state_dir, receipt.previous_verified, cancel=cancel, step_seconds=step_seconds)
    store.confirm()
    if retain_proof is not None and proof is not None:
        retain_proof(proof)
    return graph


class _Session:
    def __init__(self, store: ReceiptStore, policy: AnalysisPolicy, byte_budget: int, cancel: Event) -> None:
        self.store, self.policy, self.budget, self.cancel = store, policy, byte_budget, cancel
        self.paths = (store.binding.repository.path, store.binding.state.path)
        self.analysis: AnalysisUpdate | None = None
        self.graph_counts: tuple[tuple[str, int], ...] = ()
        self.last_good_unconfirmed = False
        self.predecessor_warning: str | None = None

    @property
    def previous(self) -> pub.Publication | None:
        last = self.store.receipt.last_good
        return last.publication if last else None

    @property
    def profile(self) -> str:
        return self.store.identity.profile

    def update(self, stage: str, reason: str | None = None) -> MapUpdate:
        receipt = self.store.receipt
        last = receipt.last_good
        working = receipt.work
        inventory = working.inventory if working else last.publication.pin.inventory if last else None
        point = working.checkpoint if working else last.checkpoint if last else None
        if stage == "inventory":
            inventory = point = None
        use_predecessor = receipt.accepting or self.last_good_unconfirmed
        verified = receipt.previous_verified if use_predecessor else (last.publication.pin if last else None)
        return MapUpdate(stage, self.profile, receipt.analyzer, reason, inventory, point,
                         verified, self.analysis, self.graph_counts, self.predecessor_warning)

    def _head(self) -> str:
        _cancel(self.cancel)
        git = LocalGit(self.paths[0], root_check=self.store.binding.confirm)
        return git.head_commit()

    def _observed(self) -> pub.Publication | None:
        return pub.observe_publication(*self.paths, profile=self.profile, step_seconds=self.policy.step_seconds)

    def _selection(self, selected: pub.Publication | None) -> None:
        if self._observed() != selected:
            raise ReceiptUnconfirmed("Graph selection no longer agrees with the retained receipt.")

    def _mark_verified(self, proof: pub.SelectionProof, *, require_current: bool) -> None:
        self.store.save(replace(self.store.receipt, accepting=False),
                        verify=lambda: proof.confirm(require_current=require_current, cancel=self.cancel))
        self.graph_counts = tuple(sorted(proof.graph.counts.items()))
        self.last_good_unconfirmed = False

    def _predecessor(self) -> tuple[GraphPin | None, Callable[[], None] | None]:
        previous = self.previous
        if previous is None:
            return None, None
        try:
            proof = pub.verify_retained_selection(*self.paths, previous, cancel=self.cancel,
                                                  step_seconds=self.policy.step_seconds)
        except (ValueError, OSError, MemoryError):
            # Never displace a usable independently retained A with damaged
            # B when C becomes provisional. Old B's parsed facts may still
            # have been safely reused, separately from its graph integrity.
            self.last_good_unconfirmed = True
            self.predecessor_warning = "predecessor_unconfirmed"
            fallback = self.store.receipt.previous_verified
            if fallback is None:
                return None, None
            try:
                graph = open_graph(*self.paths, fallback, cancel=self.cancel, step_seconds=self.policy.step_seconds)
            except (ValueError, OSError, MemoryError):
                # Keep its independently retained historical pin for
                # possible restoration, but do not claim it is readable.
                self.predecessor_warning = "predecessor_unavailable"
                return fallback, None
            def confirm() -> None:
                _cancel(self.cancel)
                graph._inventory.resume()
                graph.confirm()
            return fallback, confirm
        return previous.pin, lambda: proof.confirm_retained(cancel=self.cancel)

    def _accept(self, proof: pub.SelectionProof, *, require_current: bool) -> None:
        receipt = self.store.receipt
        working = receipt.work
        selected = proof.publication
        if working is None or working.checkpoint is None or not working.checkpoint.complete or selected.pin != receipt.pending:
            raise ReceiptUnconfirmed("Graph selection is not the retained candidate.")
        predecessor, guard = self._predecessor()
        provisional = replace(receipt, work=None, pending=None, accepting=True,
                              previous_verified=predecessor, last_good=Selected(selected, working.checkpoint))
        def verify() -> None:
            proof.confirm(require_current=require_current, cancel=self.cancel)
            if guard is not None:
                try:
                    guard()
                except (ValueError, OSError, MemoryError):
                    # No valid older pin is discarded before the CAS if
                    # the predecessor changes during the candidate proof.
                    self.last_good_unconfirmed = True
                    self.predecessor_warning = "predecessor_unconfirmed"
                    raise
        # The existing graph pointer lock serializes cooperating selectors.
        # Record the predecessor alongside the new selection until both the
        # receipt and exact graph/fact/pointer evidence have been confirmed.
        with proof.locked():
            self.store.save(provisional, verify=verify)
            self._mark_verified(proof, require_current=require_current)

    def _recovery_proof(self, observed: pub.Publication) -> tuple[pub.SelectionProof, bool]:
        current = self._head() == observed.pin.inventory.commit
        proof = pub.verify_selected_graph(*self.paths, trusted=observed.pin, selected=observed,
                                          require_current=current, cancel=self.cancel,
                                          step_seconds=self.policy.step_seconds)
        return proof, current

    def _recovered(self, current: bool) -> MapUpdate:
        return self.update("recovered") if current else self.update("recovered_stale", "historical_selection")

    def _recover_acceptance(self, observed: pub.Publication | None) -> MapUpdate:
        # A receipt replacement may have succeeded before its final evidence
        # was confirmed. Until revalidation, expose only the predecessor.
        if observed is None or observed != self.previous:
            return self.update("stopped", "selection_unconfirmed")
        proof, current = self._recovery_proof(observed)
        with proof.locked():
            self._mark_verified(proof, require_current=current)
        return self._recovered(current)

    def _recover(self, observed: pub.Publication | None) -> MapUpdate:
        receipt = self.store.receipt
        if observed == self.previous:
            # Publication is not selected. Clear the intent only; no automatic
            # publication/rebuild in this invocation. Explicit Continue can
            # reuse the retained complete checkpoint in a subsequent session.
            _cancel(self.cancel)
            self._selection(observed)
            self.store.save(replace(receipt, pending=None))
            return self.update("stopped", "publication_not_selected")
        if observed is None or observed.pin != receipt.pending:
            return self.update("stopped", "selection_unconfirmed")
        proof, current = self._recovery_proof(observed)
        self._accept(proof, require_current=current)
        return self._recovered(current)

    def _start_or_resume(self, head: str, resume: bool) -> MapUpdate | None:
        receipt = self.store.receipt
        if resume:
            if receipt.work is None:
                return self.update("stopped", "no_resume")
            if receipt.work.inventory.commit != head:
                return self.update("stopped", "head_changed")
            return None
        if receipt.work is not None and receipt.work.inventory.commit == head:
            return self.update("stopped", "resume_available")
        if receipt.work is None and self.previous is not None and self.previous.pin.inventory.commit == head:
            try:
                proof = pub.verify_selected_graph(*self.paths, trusted=self.previous.pin, selected=self.previous,
                                                  require_current=True, cancel=self.cancel,
                                                  step_seconds=self.policy.step_seconds)
            except (ValueError, OSError, MemoryError):
                self.last_good_unconfirmed = True
                raise
            self.graph_counts = tuple(sorted(proof.graph.counts.items()))
            return self.update("complete")
        return None

    def _scan(self, working: ResumePoint) -> Iterator[MapUpdate]:
        last = self.store.receipt.last_good
        # A complete current checkpoint needs confirmation/repair, not a
        # second full validation of a prior that cannot supply any new row.
        needs_rows = working.checkpoint is None or not working.checkpoint.complete
        reuse = AnalysisReuse(last.publication.pin.inventory, last.checkpoint) if last and needs_rows else None
        for progress in managed_analysis(*self.paths, working.inventory, profile=self.profile, policy=self.policy,
                                         previous=working.checkpoint, reuse=reuse, cancel=self.cancel):
            if progress.checkpoint is not None and progress.checkpoint != working.checkpoint:
                working = ResumePoint(working.inventory, progress.checkpoint)
                self.store.save(replace(self.store.receipt, work=working))
            self.analysis = progress
            if progress.status in ("cancelled", "stopped"):
                yield self.update(progress.status, progress.reason)
                return
            yield self.update("analysis", progress.reason)

    def _finish(self, working: ResumePoint) -> Iterator[MapUpdate]:
        point = working.checkpoint
        if point is None or not point.complete:
            yield self.update("stopped", "no_progress")
            return
        _cancel(self.cancel)
        self._selection(self.previous)
        yield self.update("build")
        candidate = build_graph(*self.paths, working.inventory, checkpoint=point.digest, profile=self.profile,
                                byte_budget=self.budget, cancel=self.cancel, step_seconds=self.policy.step_seconds)
        _cancel(self.cancel)
        self.store.save(replace(self.store.receipt, pending=candidate))
        yield self.update("publish")
        if self.cancel.is_set():
            # This call has not attempted publication. Leave only the exact
            # complete checkpoint so an explicit Continue need not reconcile
            # a publication we know was never attempted.
            self._selection(self.previous)
            self.store.save(replace(self.store.receipt, pending=None))
            raise CancelledError
        proofs: list[pub.SelectionProof] = []
        chosen = pub.publish_graph(*self.paths, candidate, expected=self.previous, cancel=self.cancel,
                                   step_seconds=self.policy.step_seconds, retain_proof=proofs.append)
        if len(proofs) != 1 or proofs[0].publication != chosen:
            raise ReceiptUnconfirmed("Publication proof was not retained.")
        self._accept(proofs[0], require_current=True)
        yield self.update("complete")

    def execute(self, resume: bool) -> Iterator[MapUpdate]:
        _cancel(self.cancel)
        observed = self._observed()
        if self.store.receipt.accepting:
            yield self._recover_acceptance(observed)
            return
        if self.store.receipt.pending is not None:
            yield self._recover(observed)
            return
        if observed != self.previous:
            yield self.update("stopped", "selection_unconfirmed")
            return
        head = self._head()
        answer = self._start_or_resume(head, resume)
        if answer is not None:
            yield answer
            return
        if not resume:
            yield self.update("inventory")
            inv = save_inventory(*self.paths, head, cancel=self.cancel)
            self.store.save(replace(self.store.receipt, work=ResumePoint(inv)))
        working = self.store.receipt.work
        assert working is not None
        for update in self._scan(working):
            yield update
            if update.stage in ("stopped", "cancelled"):
                return
        working = self.store.receipt.work
        assert working is not None
        yield from self._finish(working)


def _failure(error: BaseException) -> str:
    if isinstance(error, SessionBusy):
        return "session_busy"
    if isinstance(error, pub.GraphHeadChanged):
        return "head_changed"
    if isinstance(error, ReceiptUnconfirmed):
        return "receipt_unconfirmed"
    return _reason(error)


def managed_map(project: Project, state_dir: str, *, profile: str, policy: AnalysisPolicy, byte_budget: int,
                cancel: Event | None = None, resume: bool = False) -> Iterator[MapUpdate]:
    """Run one cooperative session; consume or close the iterator to release its lock.

    `resume` means only the independently retained same-HEAD work. A new
    commit uses the complete, verified prior separately. A pending selection
    is reconciled first and cannot be automatically replayed.
    """
    policy.validate()
    if (not isinstance(project, Project) or not isinstance(profile, str) or profile not in PROFILES
            or type(resume) is not bool
            or type(byte_budget) is not int or byte_budget <= 0):
        raise ValueError("Invalid managed map input.")
    event = cancel or Event()
    session = None
    try:
        _cancel(event)
        store = ReceiptStore(project, state_dir, profile)
        session = _Session(store, policy, byte_budget, event)
        with store.locked():
            yield from session.execute(resume)
    except CancelledError:
        yield session.update("cancelled", "cancelled") if session else MapUpdate(
            "cancelled", profile, PROFILES[profile].analyzer, "cancelled")
    except (OSError, ValueError, MemoryError) as error:
        reason = _failure(error)
        yield session.update("stopped", reason) if session else MapUpdate(
            "stopped", profile, PROFILES[profile].analyzer, reason)
