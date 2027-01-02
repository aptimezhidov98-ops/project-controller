"""Finite *specification*, not an executor or a proof of implementation equivalence.

Two complementary slices share explicit action labels and complete exploration.
A resource slice abstracts checked acceptance as one event; a session slice
expands it, retains independent receiver facts and permits one input change.
Neither imports product code, touches storage, nor connects to a receiver.
"""

from collections import Counter, deque
from dataclasses import dataclass, replace
from itertools import combinations
from typing import NamedTuple

MAX_STATES = 20_000  # Reaching the cap is a failure, never a partial success.


class Action(NamedTuple):
    event: str
    slot: int


class Counterexample(AssertionError):
    def __init__(self, defect, path):
        self.path = tuple(path)
        super().__init__(f"{defect}: {self.path}")


@dataclass(frozen=True)
class Exploration:
    states: frozenset
    transitions: int
    decisions: Counter
    max_depth: int


def _path(parents, state, action):
    path = [action]
    while parents[state] is not None:
        state, previous = parents[state]
        path.append(previous)
    return reversed(path)


def explore(initial, actions, step, invariant):
    if defect := invariant(initial):
        raise Counterexample(defect, ())
    parents = {initial: None}
    queue = deque([(initial, 0)])
    decisions = Counter()
    max_depth = 0
    while queue:
        state, depth = queue.popleft()
        for action in actions:
            changed, decision = step(state, action)
            if defect := invariant(changed):
                raise Counterexample(defect, _path(parents, state, action))
            if (decision == "applied") != (changed != state):
                raise Counterexample("transition effect contradicts decision", _path(parents, state, action))
            decisions[action.event, decision] += 1
            if changed not in parents:
                if len(parents) >= MAX_STATES:
                    raise AssertionError("Finite exploration exceeded its state bound.")
                parents[changed] = state, action
                queue.append((changed, depth + 1))
                max_depth = max(max_depth, depth + 1)
    return Exploration(frozenset(parents), sum(decisions.values()), decisions, max_depth)


class Ticket(NamedTuple):
    project: str
    task: str
    attempt: str
    revision: str


class Slot(NamedTuple):
    ticket: Ticket
    copy: str  # Equivalence class of path/physical root and metadata conflicts.
    cost: int
    scopes: tuple[int, int, int]


# alpha A's competing assignment shares D's copy, beta A has identical task,
# attempt and revision labels but a separate project and registry. B requires A.
# Indices: four task capacities, two project capacities and one period capacity.
_SLOTS = (
    Slot(Ticket("alpha", "A", "first", "r1"), "main", 3, (0, 4, 6)),
    Slot(Ticket("alpha", "A", "rival", "r1"), "side", 3, (0, 4, 6)),
    Slot(Ticket("alpha", "B", "first", "r1"), "B", 2, (1, 4, 6)),
    Slot(Ticket("alpha", "D", "first", "r1"), "side", 1, (2, 4, 6)),
    Slot(Ticket("beta", "A", "first", "r1"), "beta", 4, (3, 5, 6)),
)
_CAPS = (3, 2, 1, 4, 5, 5, 6)  # Simulated integer units, never money or tokens.
_ACTIVE = frozenset(("claimed", "held", "accepted"))
_HELD = frozenset(("held", "accepted", "closed_held"))
_CLOSED = frozenset(("closed", "closed_held", "returned"))


@dataclass(frozen=True)
class ResourceState:
    phases: tuple[str, ...]
    remaining: tuple[int, ...]


RESOURCE_INITIAL = ResourceState(("unclaimed",) * len(_SLOTS), _CAPS)
RESOURCE_ACTIONS = tuple(Action(event, slot) for slot in range(len(_SLOTS))
                         for event in ("claim", "reserve", "accept_checked", "close", "return"))


def _resource_update(state, index, phase, debit=0):
    phases = list(state.phases)
    phases[index] = phase
    remaining = list(state.remaining)
    for scope in _SLOTS[index].scopes:
        remaining[scope] -= debit
    return ResourceState(tuple(phases), tuple(remaining)), "applied"


def _claim_resource(state, index):
    slot, phase = _SLOTS[index], state.phases[index]
    if phase in _ACTIVE:
        return state, "replay"
    if phase in _CLOSED:
        return state, "not_allowed"
    if slot.ticket.task == "B" and "accepted" not in state.phases[:2]:
        return state, "predecessor"
    active = [other for other, value in zip(_SLOTS, state.phases)
              if value in _ACTIVE and other.ticket.project == slot.ticket.project]
    if any(other.ticket.task == slot.ticket.task for other in active):
        return state, "task_busy"
    if any(other.copy == slot.copy for other in active):
        return state, "copy_busy"
    return _resource_update(state, index, "claimed")


def _reserve_resource(state, index):
    slot, phase = _SLOTS[index], state.phases[index]
    if phase in ("held", "accepted"):
        return state, "replay"
    if phase != "claimed":
        return state, "not_allowed"
    for name, scope in zip(("task", "project", "period"), slot.scopes):
        if state.remaining[scope] < slot.cost:
            return state, f"{name}_budget"
    return _resource_update(state, index, "held", slot.cost)


def resource_step(state, action):
    event, index = action
    phase = state.phases[index]
    if event == "claim":
        return _claim_resource(state, index)
    if event == "reserve":
        return _reserve_resource(state, index)
    if event == "accept_checked":  # Abstract event expanded by the session slice.
        if phase == "held":
            return _resource_update(state, index, "accepted")
        if phase == "accepted":
            return state, "replay"
    if event == "close":  # Explicitly confirmed stopped/no spend, not cancellation.
        if phase in ("claimed", "held"):
            return _resource_update(state, index, "closed_held" if phase == "held" else "closed")
        if phase in _CLOSED:
            return state, "replay"
    if event == "return":
        if phase == "closed_held":
            return _resource_update(state, index, "returned", -_SLOTS[index].cost)
        if phase == "returned":
            return state, "replay"
    return state, "not_allowed"


def check_resources(state):
    active = [slot for slot, phase in zip(_SLOTS, state.phases) if phase in _ACTIVE]
    if any(a.ticket.project == b.ticket.project and (a.ticket.task == b.ticket.task or a.copy == b.copy)
           for a, b in combinations(active, 2)):
        return "single owner / working copy violated"
    # Independent equation, not the debit/credit operation used by resource_step.
    charged = Counter()
    for phase, slot in zip(state.phases, _SLOTS):
        if phase in _HELD:
            charged[(slot.ticket.project, slot.ticket.task)] += slot.cost
    alpha, beta = (sum(units for (project, _), units in charged.items() if project == name)
                   for name in ("alpha", "beta"))
    expected = (3 - charged["alpha", "A"], 2 - charged["alpha", "B"],
                1 - charged["alpha", "D"], 4 - charged["beta", "A"],
                5 - alpha, 5 - beta, 6 - alpha - beta)
    if state.remaining != expected or min(expected) < 0:
        return "integer budget conservation / nonnegative balance violated"
    if state.phases[2] != "unclaimed" and "accepted" not in state.phases[:2]:
        return "dependent B acquired a slot without accepted A"
    return None


# Opaque distinct input versions can point to the same tree; a new version
# never inherits the earlier task's result or acceptance.
_VERSIONS = (Ticket("alpha", "A", "first", "r1"), Ticket("alpha", "A", "second", "r2"))


@dataclass(frozen=True)
class Attempt:
    phase: str = "empty"
    claim: str = "none"
    hold: bool = False
    permit: bool = False  # Volatile continuation of the *one* committed marker.
    sends: int = 0
    registrations: int = 0  # Receiver state independent of coordinator state.
    result: bool = False
    proof: Ticket | None = None
    result_observed: bool = False
    reviewed: bool = False
    accepted: bool = False


@dataclass(frozen=True)
class Session:
    current: int
    attempts: tuple[Attempt, ...]


SESSION_INITIAL = Session(0, (Attempt(), Attempt()))
_SESSION_EVENTS = ("intent", "claim", "reserve", "ready", "mark", "send", "restart", "retry",
                   "deliver", "complete", "observe", "observe_old", "observe_wrong_revision",
                   "observe_wrong_attempt", "observe_foreign", "observe_conflict", "review",
                   "review_without_checks", "accept", "close")
SESSION_ACTIONS = (Action("change_input", 0), *(
    Action(event, slot) for slot in range(2) for event in _SESSION_EVENTS))


def _session_update(state, index, **changes):
    attempts = list(state.attempts)
    attempts[index] = replace(attempts[index], **changes)
    return replace(state, attempts=tuple(attempts)), "applied"


def _prepare_session(state, event, index):
    item = state.attempts[index]
    if index != state.current or item.claim == "closed":
        return state, "not_allowed"
    if event == "intent" and item.phase == "empty":
        return _session_update(state, index, phase="intent")
    if event == "claim" and item.phase == "intent" and item.claim == "none":
        if any(other.claim == "active" for other in state.attempts):
            return state, "task_busy"
        return _session_update(state, index, claim="active")
    if event == "reserve" and item.claim == "active":
        if item.hold:
            return state, "replay"
        if item.phase == "intent":
            return _session_update(state, index, hold=True)
    if event == "ready" and item.phase == "intent" and item.claim == "active" and item.hold:
        return _session_update(state, index, phase="ready")
    return state, "not_allowed"


def _dispatch_session(state, event, index):
    item = state.attempts[index]
    eligible = index == state.current and item.claim == "active" and item.hold
    if event == "mark" and eligible and item.phase == "ready":
        return _session_update(state, index, phase="marked", permit=True)
    if event == "send" and eligible and item.phase == "marked" and item.permit:
        return _session_update(state, index, phase="inflight", permit=False, sends=item.sends + 1)
    if event == "restart":
        if item.phase in ("marked", "inflight"):
            return _session_update(state, index, phase="unknown", permit=False)
        return state, "preserved"  # These checkpoints are durable, not volatile.
    if event == "retry" and item.phase in ("marked", "inflight", "unknown"):
        return state, "reconcile_only"  # Never a new send, even if no receipt exists.
    if (event == "retry" and index == state.current and item.claim != "closed"
            and item.phase in ("intent", "ready")):
        return state, "continue_same"
    return state, "not_allowed"


def _receiver_session(state, event, index):
    item = state.attempts[index]
    if event == "deliver" and item.sends:
        if item.registrations:
            return state, "replay"
        return _session_update(state, index, registrations=item.registrations + 1)
    if event == "complete" and item.registrations:
        if item.result:
            return state, "replay"
        return _session_update(state, index, result=True)
    return state, "not_allowed"


def _receipt_ticket(ticket, event):
    if event == "observe_wrong_revision":
        return ticket._replace(revision="different")
    if event == "observe_wrong_attempt":
        return ticket._replace(attempt="different")
    if event == "observe_foreign":
        return ticket._replace(project="beta")
    return ticket


def _observe_session(state, event, index):
    # Old and incorrect observations are based on a recorded teaching receipt;
    # none of these requests fabricates a new receiver registration or result.
    if event == "observe_old" and (state.current != 1 or index != 1):
        return state, "not_allowed"
    source = 0 if event == "observe_old" else index
    evidence = state.attempts[source]
    if not evidence.registrations:
        return state, "no_evidence"
    ticket = _receipt_ticket(_VERSIONS[source], event)
    if index != state.current or ticket != _VERSIONS[index]:
        return state, "wrong_identity"
    if event == "observe_conflict":
        return state, "conflict"  # Current query unknown; historical records unchanged.
    item = state.attempts[index]
    if item.claim != "active":
        return state, "not_allowed"
    if item.proof == ticket and item.result_observed == evidence.result:
        return state, "replay"
    return _session_update(state, index, phase="observed", permit=False,
                           proof=ticket, result_observed=evidence.result)


def _review_session(state, event, index):
    item = state.attempts[index]
    if index != state.current or item.claim != "active":
        return state, "not_allowed"
    if event == "review" and item.result_observed:  # Abstract all required checks + independent review.
        if item.reviewed:
            return state, "replay"
        return _session_update(state, index, reviewed=True)
    if event == "accept" and item.reviewed:
        if item.accepted:
            return state, "replay"
        return _session_update(state, index, accepted=True)
    return state, "not_allowed"


def session_step(state, action):
    event, index = action
    item = state.attempts[index]
    if event == "change_input":
        return (replace(state, current=1), "applied") if state.current == 0 else (state, "replay")
    if event in ("intent", "claim", "reserve", "ready"):
        return _prepare_session(state, event, index)
    if event in ("mark", "send", "restart", "retry"):
        return _dispatch_session(state, event, index)
    if event in ("deliver", "complete"):
        return _receiver_session(state, event, index)
    if event.startswith("observe"):
        return _observe_session(state, event, index)
    if event in ("review", "review_without_checks", "accept"):
        return _review_session(state, event, index)
    if event == "close":  # Stopped externally, not inferred from silence.
        if item.claim == "closed":
            return state, "replay"
        if item.claim == "active" and (not item.sends or item.result):
            return _session_update(state, index, claim="closed", permit=False)
    return state, "not_allowed"


def check_session(state):
    if sum(item.claim == "active" for item in state.attempts) > 1:
        return "more than one active assignment"
    for ticket, item in zip(_VERSIONS, state.attempts):
        if not 0 <= item.sends <= 1:
            return "original send repeated"
        if not 0 <= item.registrations <= item.sends or (item.result and not item.registrations):
            return "receiver registration / result invalid"
        if (item.sends or item.phase in ("ready", "marked", "unknown", "observed")) and not item.hold:
            return "reservation lost before reconciliation"
        if item.permit and (item.phase != "marked" or item.sends or item.claim != "active"):
            return "invalid continuation of a dispatch marker"
        if item.proof is not None and (item.proof != ticket or not item.registrations):
            return "stale or foreign receipt confirmed"
        if item.result_observed and (item.proof != ticket or not item.result):
            return "unconfirmed result treated as evidence"
        if (item.reviewed and not item.result_observed) or (item.accepted and not item.reviewed):
            return "acceptance or review without exact verified result"
    return None
