"""Exercise app-server JSONL messages with a canned peer; never launch Codex."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Literal

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from project_controller.codex_app_server import (  # noqa: E402
    AppServerReceipt,
    AppServerRehearsal,
    Attempt,
)

Case = Literal["completed", "cancel", "recover", "lost_start"]
CASES = ("completed", "cancel", "recover", "lost_start")


def _response(request: bytes, result: dict[str, object]) -> bytes:
    return json.dumps({"id": json.loads(request)["id"], "result": result}).encode() + b"\n"


def _thread(turns: list[dict[str, object]]) -> dict[str, object]:
    return {"thread": {"id": "fixture-thread", "ephemeral": False, "historyMode": "legacy",
                       "status": {"type": "idle"}, "turns": turns}}


def _turn(status: str) -> dict[str, object]:
    return {"id": "fixture-turn", "status": status, "items": [], "error": None}


def _terminal(status: str) -> bytes:
    return json.dumps({"method": "turn/completed", "params": {
        "threadId": "fixture-thread", "turn": _turn(status),
    }}).encode() + b"\n"


def _handshake(client: AppServerRehearsal, request: bytes) -> bytes:
    _, next_request = client.receive(_response(request, {
        "userAgent": "fixture/1", "codexHome": "/fixture",
        "platformFamily": "unix", "platformOs": "linux",
    }))
    return next_request


def replay(case: Case) -> AppServerReceipt:
    if case not in CASES:
        raise ValueError("Unsupported fixture.")
    client = AppServerRehearsal(Attempt("practice-task", "practice-revision", 1))
    (initialize,) = client.begin()
    thread = _handshake(client, initialize)
    (start,) = client.receive(_response(thread, _thread([])))
    if case == "lost_start":
        client.disconnect()
        return client.receipt
    client.receive(_response(start, {"turn": _turn("inProgress")}))
    if case == "cancel":
        (cancel,) = client.cancel()
        client.receive(_response(cancel, {}))
        client.receive(_terminal("interrupted"))
    elif case == "recover":
        client.disconnect()
        (initialize,) = client.reconnect()
        read = _handshake(client, initialize)
        client.receive(_response(read, _thread([_turn("completed")])))
    else:
        client.receive(_terminal("completed"))
    return client.receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--case", choices=CASES, default="completed")
    receipt = replay(parser.parse_args(argv).case)
    print(json.dumps({**asdict(receipt), "source": "synthetic_fixture", "external_launch": False,
                      "review": "not_performed"}, separators=(",", ":")))
    return 3 if receipt.status == "unknown" else 0


if __name__ == "__main__":
    raise SystemExit(main())
