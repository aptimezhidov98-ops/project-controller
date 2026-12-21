"""Simulate the Codex response boundary; never invoke an executor."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Literal

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from project_controller.codex_receipt import Receipt, observe_receipt  # noqa: E402

Case = Literal["completed", "interrupted", "failed", "unexpected_activity"]
CASES = ("completed", "interrupted", "failed", "unexpected_activity")
EXAMPLE_REQUEST = "Учебный пример: вычисли 120 × 3. Не открывай файлы и не запускай команды."
_EXIT_CODES = {"result_received": 0, "unknown": 3, "failed": 4}


def _fixture(case: Case) -> tuple[bytes, int | None]:
    events: list[dict[str, object]] = [
        {"type": "thread.started", "thread_id": "fixture-thread"},
        {"type": "turn.started"},
    ]
    if case == "failed":
        events.append({"type": "turn.failed", "error": {"message": "Synthetic failure"}})
        return _jsonl(events), 1
    if case == "unexpected_activity":
        events.append({"type": "item.started", "item": {"id": "item_0", "type": "command_execution"}})
    events.append({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "Результат: 360."}})
    if case == "interrupted":
        return _jsonl(events), None
    events.append({"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}})
    return _jsonl(events), 0


def _jsonl(events: list[dict[str, object]]) -> bytes:
    return "".join(json.dumps(event) + "\n" for event in events).encode()


def replay(case: Case) -> Receipt:
    """Pass generated fixtures, never a live response, across the decoding boundary."""
    if case not in CASES:
        raise ValueError("Unsupported fixture.")
    return observe_receipt(*_fixture(case))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--case", choices=CASES, default="completed")
    outcome = replay(parser.parse_args(argv).case)
    report: dict[str, object] = {
        "source": "synthetic_fixture", "external_launch": False, "example_request": EXAMPLE_REQUEST,
        "status": outcome.status, "authorization": "not_evaluated", "review": "not_performed",
    }
    if outcome.text is not None:
        report["result"] = outcome.text
    print(json.dumps(report, separators=(",", ":")))
    return _EXIT_CODES[outcome.status]


if __name__ == "__main__":
    raise SystemExit(main())
