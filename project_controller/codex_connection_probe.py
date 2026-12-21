"""Coordinate one fixed Codex connection check; no process or network adapter here."""

from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError
from typing import Literal, Protocol

from .codex_receipt import observe_receipt

PROBE_REQUEST = (
    "Calculate 120 times 3. Reply with exactly 360. Do not use any tools, files or commands."
)
ProbeStatus = Literal[
    "confirmation_required", "subscription_unconfirmed", "already_started", "unknown", "connected"
]


@dataclass(frozen=True)
class ProbeOutput:
    data: bytes
    exit_code: int | None


class ProbeTransport(Protocol):
    def uses_subscription(self) -> bool:
        """Check authentication without sending a model request."""
        ...

    def submit(self, request: str) -> ProbeOutput:
        """Make at most one logical submission; do not retry an uncertain result."""
        ...


def check_connection(
    state: Path, transport: ProbeTransport, *, confirmed: bool
) -> ProbeStatus:
    """Check a single, preallocated state directory; do not change project state.

    The caller owns the directory and must reuse it for the same approved check.
    Consuming the marker before dispatch avoids treating absent evidence as a
    safe retry. A reply is connection evidence, not review or cost evidence.
    """
    if confirmed is not True:
        return "confirmation_required"
    marker = state / "codex-connection-started"
    try:
        # A symlink or partial previous attempt is not permission to start.
        if marker.exists() or marker.is_symlink():
            return "already_started"
        if not state.is_dir() or state.is_symlink():
            return "unknown"
        if transport.uses_subscription() is not True:
            return "subscription_unconfirmed"
        try:
            marker.mkdir()
        except FileExistsError:
            return "already_started"
        output = transport.submit(PROBE_REQUEST)
        receipt = observe_receipt(output.data, output.exit_code)
    except (OSError, SubprocessError):
        return "unknown"
    if receipt.status == "result_received" and receipt.text and receipt.text.strip() == "360":
        return "connected"
    return "unknown"
