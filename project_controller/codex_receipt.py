"""Interpret a narrow Codex JSONL transcript, without starting a process."""

import re
from dataclasses import dataclass
from typing import Literal

from .json_input import decode_local_json

_MAX_TRANSCRIPT = 64 * 1024
_MAX_ANSWER = 2048
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")


@dataclass(frozen=True)
class Receipt:
    """Observed outcome only: not proof of origin, authority, spending or review."""

    status: Literal["result_received", "unknown", "failed"]
    text: str | None = None


_UNKNOWN = Receipt("unknown")


def _events(data: bytes) -> list[dict[str, object]]:
    if not data.endswith(b"\n") or len(data) > _MAX_TRANSCRIPT or data.count(b"\n") not in (3, 4):
        return []
    events: list[dict[str, object]] = []
    for line in data[:-1].split(b"\n"):
        event = decode_local_json(line, max_depth=12)
        if not isinstance(event, dict):
            return []
        events.append(event)
    return events


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _answer(event: dict[str, object]) -> str | None:
    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") != "agent_message" or not _identifier(item.get("id")):
        return None
    value = item.get("text")
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > _MAX_ANSWER:
        return None
    if any(not char.isprintable() and char != "\n" for char in value):
        return None
    return value


def _usage_present(event: dict[str, object]) -> bool:
    usage = event.get("usage")
    if not isinstance(usage, dict):
        return False
    counts = [usage.get("input_tokens"), usage.get("output_tokens")]
    return all(type(count) is int and count >= 0 for count in counts)


def _failure(event: dict[str, object], exit_code: int) -> Receipt:
    error = event.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    if exit_code > 0 and isinstance(message, str) and message.strip():
        return Receipt("failed")
    return _UNKNOWN


def _observe(events: list[dict[str, object]], exit_code: int) -> Receipt:
    if not events or not _identifier(events[0].get("thread_id")):
        return _UNKNOWN
    types = [event.get("type") for event in events]
    if types == ["thread.started", "turn.started", "turn.failed"]:
        return _failure(events[-1], exit_code)
    if types != ["thread.started", "turn.started", "item.completed", "turn.completed"] or exit_code != 0:
        return _UNKNOWN
    if not _usage_present(events[-1]):
        return _UNKNOWN
    text = _answer(events[2])
    return Receipt("result_received", text) if text is not None else _UNKNOWN


def observe_receipt(data: bytes, exit_code: int | None) -> Receipt:
    """Accept only the supported single-answer turn; other transcripts remain unknown."""
    if not isinstance(data, bytes) or type(exit_code) is not int:
        return _UNKNOWN
    try:
        return _observe(_events(data), exit_code)
    except ValueError:
        return _UNKNOWN
