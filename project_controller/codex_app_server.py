"""One in-memory app-server rehearsal; no transport, execution or authorization."""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal

from .json_input import decode_local_json

Status = Literal["unknown", "completed", "interrupted", "failed"]
TurnStatus = Literal["inProgress", "completed", "interrupted", "failed"]
Phase = Literal["new", "opening", "starting", "live", "detached", "reconciling", "checked"]
Message = dict[str, object]
Frames = tuple[bytes, ...]

_MAX_FRAME_BYTES = 16 * 1024
_MAX_FRAMES = 64
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")
_APPROVAL_METHODS = frozenset({
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
})
_FIXTURE_TEXT = "Synthetic practice only: return an example result."


@dataclass(frozen=True)
class Attempt:
    task: str
    revision: str
    attempt: int

    def __post_init__(self) -> None:
        if not (_identifier(self.task) and _identifier(self.revision)):
            raise ValueError("Invalid local attempt identity.")
        if type(self.attempt) is not int or not 1 <= self.attempt <= 2**63 - 1:
            raise ValueError("Invalid local attempt number.")


@dataclass(frozen=True)
class AppServerReceipt:
    """Only observed turn status; it never grants execution or acceptance."""

    attempt: Attempt
    thread_id: str | None
    turn_id: str | None
    status: Status
    logical_starts: int
    interrupt_acknowledged: bool
    approval_refused: bool
    authorization: Literal["not_evaluated"] = "not_evaluated"


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _object(value: object) -> Message:
    if not isinstance(value, dict):
        raise TypeError("Expected object.")
    return value


def _identifier_at(message: Message, key: str) -> str:
    value = message.get(key)
    if not isinstance(value, str) or not _identifier(value):
        raise ValueError("Invalid identifier.")
    return value


def _rpc_id(value: object) -> str | int:
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    if isinstance(value, str) and 0 < len(value) <= 128 and value.isascii() and value.isprintable():
        return value
    raise ValueError("Invalid RPC identifier.")


def _wire(message: Message) -> bytes:
    return json.dumps(message, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _frame(raw: bytes) -> Message:
    if not isinstance(raw, bytes) or len(raw) > _MAX_FRAME_BYTES:
        raise ValueError("Invalid frame size.")
    if not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        raise ValueError("Expected one complete JSONL frame.")
    return _object(decode_local_json(raw, max_depth=12))


def _check_items(value: object) -> None:
    if not isinstance(value, list):
        raise TypeError("Expected turn items.")
    identities: set[str] = set()
    for entry in value:
        item = _object(entry)
        identity = _identifier_at(item, "id")
        _identifier_at(item, "type")
        if identity in identities:
            raise ValueError("Duplicate turn item.")
        identities.add(identity)


def _turn(value: object) -> tuple[str, TurnStatus]:
    turn = _object(value)
    identity = _identifier_at(turn, "id")
    _check_items(turn.get("items"))
    if "error" not in turn:
        raise ValueError("Incomplete turn.")
    status, error = turn.get("status"), turn["error"]
    if status in ("inProgress", "completed") and error is None:
        return identity, status
    if status == "interrupted" and error is None:
        return identity, "interrupted"
    if status in ("failed", "interrupted") and isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return identity, status
    raise ValueError("Inconsistent turn status.")


def _check_initialize(result: Message) -> None:
    for key in ("userAgent", "codexHome", "platformFamily", "platformOs"):
        value = result.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Incomplete initialize response.")


class AppServerRehearsal:
    """Drive one fixture exchange and return JSONL frames for an in-memory peer.

    The caller owns the durable attempt and any external execution. This class
    neither sends frames itself nor promises uniqueness across instances.
    """

    def __init__(self, attempt: Attempt) -> None:
        self._attempt = attempt
        identity = json.dumps([attempt.task, attempt.revision, attempt.attempt])
        self._correlation = hashlib.sha256(identity.encode()).hexdigest()
        self._phase: Phase = "new"
        self._thread_id: str | None = None
        self._history_mode: Literal["legacy", "paginated"] | None = None
        self._turn_id: str | None = None
        self._announced_turn_id: str | None = None
        self._status: Status = "unknown"
        self._recovery_terminal: Status = "unknown"
        self._logical_starts = 0
        self._interrupt_requested = self._interrupt_ack = self._approval_refused = False
        self._tainted = self._recovery_used = self._fatal_error = False
        self._frame_count = 0
        self._pending: dict[str, str] = {}
        self._responses: dict[str, bytes] = {}
        self._approval_requests: dict[str | int, bytes] = {}

    @property
    def receipt(self) -> AppServerReceipt:
        return AppServerReceipt(
            self._attempt, self._thread_id, self._turn_id, self._status,
            self._logical_starts, self._interrupt_ack, self._approval_refused,
        )

    def _request(self, method: str, params: Message, label: str) -> bytes:
        request_id = f"{self._correlation}:{label}"
        self._pending[request_id] = label
        return _wire({"id": request_id, "method": method, "params": params})

    def _initialize(self, label: str) -> bytes:
        return self._request("initialize", {
            "clientInfo": {"name": "project_controller_practice", "version": "0.1.0"},
        }, label)

    def begin(self) -> Frames:
        if self._phase != "new":
            return ()
        self._phase = "opening"
        return (self._initialize("initialize"),)

    def cancel(self) -> Frames:
        if (self._phase != "live" or self._tainted or self._status != "unknown"
                or self._interrupt_requested):
            return ()
        self._interrupt_requested = True
        return (self._request("turn/interrupt", {
            "threadId": self._thread_id, "turnId": self._turn_id,
        }, "interrupt"),)

    def disconnect(self) -> None:
        """EOF/exit before a matched terminal leaves the outcome unconfirmed."""
        self._phase = "detached"
        self._pending.clear()
        self._responses.clear()
        self._approval_requests.clear()

    def reconnect(self) -> Frames:
        if (self._phase != "detached" or self._tainted or self._recovery_used
                or self._status != "unknown" or self._turn_id is None
                or self._history_mode != "legacy"):
            return ()
        self._recovery_used = True
        self._phase = "reconciling"
        return (self._initialize("recovery-initialize"),)

    def _fault(self) -> Frames:
        # A later ordinary event cannot erase a demonstrated contradiction.
        self._tainted = True
        self._status = "unknown"
        return ()

    def receive(self, raw: bytes) -> Frames:
        """Consume one complete frame. Invalid relevant evidence fails closed."""
        if self._tainted or self._phase in ("new", "detached"):
            return ()
        self._frame_count += 1
        if self._frame_count > _MAX_FRAMES:
            return self._fault()
        try:
            return self._message(_frame(raw))
        except (TypeError, ValueError):
            return self._fault()

    def _message(self, message: Message) -> Frames:
        keys = set(message)
        if keys in ({"id", "result"}, {"id", "error"}):
            return self._response(message)
        if keys == {"method", "params", "id"}:
            return self._approval(message)
        if keys == {"method", "params"}:
            return self._notification(message)
        raise ValueError("Ambiguous RPC envelope.")

    def _response(self, message: Message) -> Frames:
        request_id = _rpc_id(message["id"])
        if not isinstance(request_id, str):
            return ()
        previous = self._responses.get(request_id)
        if previous is not None:
            return () if previous == _wire(message) else self._fault()
        label = self._pending.pop(request_id, None)
        if label is None:
            return ()  # Old or foreign request id; never infer a binding.
        self._responses[request_id] = _wire(message)
        if "error" in message:
            error = _object(message["error"])
            if label == "interrupt" and type(error.get("code")) is int:
                reason = error.get("message")
                if isinstance(reason, str) and reason.strip():
                    return ()  # RPC rejection is not a terminal turn outcome.
            return self._fault()
        return self._result(label, _object(message["result"]))

    def _result(self, label: str, result: Message) -> Frames:
        if label in ("initialize", "recovery-initialize"):
            return self._initialized(label, result)
        if label == "thread":
            return self._thread_started(result)
        if label == "start":
            identity, status = _turn(result.get("turn"))
            if status != "inProgress" or self._announced_turn_id not in (None, identity):
                return self._fault()
            self._turn_id, self._phase = identity, "live"
        elif label == "interrupt":
            if result != {}:
                return self._fault()
            self._interrupt_ack = True
        elif label == "read":
            self._read_result(result)
        return ()

    def _initialized(self, label: str, result: Message) -> Frames:
        _check_initialize(result)
        initialized = _wire({"method": "initialized", "params": {}})
        if label == "recovery-initialize":
            read = self._request("thread/read", {
                "threadId": self._thread_id, "includeTurns": True,
            }, "read")
            return initialized, read
        self._phase = "starting"
        thread = self._request("thread/start", {"ephemeral": False}, "thread")
        return initialized, thread

    def _thread_started(self, result: Message) -> Frames:
        thread = _object(result.get("thread"))
        identity = _identifier_at(thread, "id")
        if thread.get("ephemeral") is not False or thread.get("turns") != []:
            return self._fault()
        if _object(thread.get("status")).get("type") != "idle":
            return self._fault()
        self._thread_id = identity
        history_mode = thread.get("historyMode")
        if history_mode == "legacy":
            self._history_mode = "legacy"
        elif history_mode == "paginated":
            self._history_mode = "paginated"
        # Consume the sole logical start before handing the frame to the fixture.
        self._logical_starts = 1
        return (self._request("turn/start", {
            "threadId": identity, "input": [{"type": "text", "text": _FIXTURE_TEXT}],
        }, "start"),)

    def _notification(self, message: Message) -> Frames:
        method, params = message["method"], _object(message["params"])
        if not isinstance(method, str):
            return self._fault()
        if method == "error":
            return self._error_notification(params)
        if self._recovery_used:
            # No subscription during recovery, but contradictory matching
            # evidence in the input must not be discarded.
            if method == "turn/completed":
                return self._recovery_notification(params)
            return ()
        if method not in ("turn/started", "turn/completed"):
            return ()  # No streamed item or uncorrelated notification is a receipt.
        return self._turn_notification(method, params)

    def _turn_notification(self, method: str, params: Message) -> Frames:
        thread_id = _identifier_at(params, "threadId")
        if self._thread_id is not None and thread_id != self._thread_id:
            return ()
        turn_id, status = _turn(params.get("turn"))
        if method == "turn/started":
            return self._started_notification(turn_id, status)
        if self._phase != "live":
            return self._fault()  # A terminal event cannot supply the missing start acknowledgement.
        if turn_id == self._turn_id:
            self._terminal(status)
        return ()

    def _recovery_notification(self, params: Message) -> Frames:
        if _identifier_at(params, "threadId") != self._thread_id:
            return ()
        turn = _object(params.get("turn"))
        if _identifier_at(turn, "id") != self._turn_id:
            return ()
        _, status = _turn(turn)
        self._terminal(status, read_only_notice=True)
        return ()

    def _started_notification(self, turn_id: str, status: TurnStatus) -> Frames:
        if (self._logical_starts != 1 or status != "inProgress"
                or self._announced_turn_id not in (None, turn_id)
                or self._turn_id not in (None, turn_id)):
            return self._fault()
        # The notification may race the response, but cannot bind a turn by itself.
        self._announced_turn_id = turn_id
        return ()

    def _error_notification(self, params: Message) -> Frames:
        thread_id = _identifier_at(params, "threadId")
        turn_id = _identifier_at(params, "turnId")
        if self._thread_id is not None and thread_id != self._thread_id:
            return ()
        if self._phase != "live" and not self._recovery_used:
            return self._fault()
        if turn_id != self._turn_id:
            return ()
        error, retry = _object(params.get("error")), params.get("willRetry")
        reason = error.get("message")
        if not isinstance(reason, str) or not reason.strip() or type(retry) is not bool:
            return self._fault()
        if not retry:
            self._fatal_error = True
            if "completed" in (self._status, self._recovery_terminal):
                return self._fault()
        return ()

    def _terminal(self, status: TurnStatus, *, read_only_notice: bool = False) -> None:
        if (status == "inProgress" or self._status not in ("unknown", status)
                or self._recovery_terminal not in ("unknown", status)
                or (self._fatal_error and status == "completed")):
            self._fault()
        elif read_only_notice:
            # A late notification can veto a conflicting read, never substitute for it.
            self._recovery_terminal = status
        else:
            self._status = status

    def _read_result(self, result: Message) -> None:
        self._phase = "checked"
        thread = _object(result.get("thread"))
        turns = thread.get("turns")
        # includeTurns is not a full-history guarantee for paginated threads.
        if self._history_mode != "legacy" or thread.get("historyMode") != "legacy":
            return
        if (thread.get("id") != self._thread_id or thread.get("ephemeral") is not False
                or not isinstance(turns, list) or len(turns) != 1):
            return
        if _object(thread.get("status")).get("type") not in ("idle", "notLoaded"):
            return
        identity, status = _turn(turns[0])
        if identity == self._turn_id and status != "inProgress":
            self._terminal(status)

    def _approval(self, message: Message) -> Frames:
        method = message["method"]
        request_id = _rpc_id(message["id"])
        params = _object(message["params"])
        if not isinstance(method, str) or method not in _APPROVAL_METHODS:
            return self._fault()  # Unsupported requests receive no grant.
        previous = self._approval_requests.get(request_id)
        if previous is not None:
            # A conflicting replay remains evidence even after the terminal event.
            return () if previous == _wire(message) else self._fault()
        if self._phase != "live" or self._status != "unknown":
            return ()
        if params.get("threadId") != self._thread_id or params.get("turnId") != self._turn_id:
            return ()
        _identifier_at(params, "itemId")
        self._approval_requests[request_id] = _wire(message)
        self._approval_refused = True
        denial: Message = {"decision": "decline"}
        if method == "item/permissions/requestApproval":
            denial = {"permissions": {}, "scope": "turn"}
        return (_wire({"id": request_id, "result": denial}),)
