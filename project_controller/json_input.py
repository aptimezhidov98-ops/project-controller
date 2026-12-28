"""Decode JSON documents without silently selecting one repeated member."""

import json
from collections.abc import Callable
from typing import Any


class LocalJSONDepthError(ValueError):
    """A local JSON document exceeded the requested depth before parsing."""


def _invalid_constant(_: str) -> Any:
    raise ValueError("Invalid JSON: non-standard constant.")


def unambiguous_loads(document: str | bytes | bytearray, *, reject_constants: bool = False,
                      parse_int: Callable[[str], object] | None = None) -> Any:
    try:
        return json.loads(document, object_pairs_hook=_unique_members,
                          parse_constant=_invalid_constant if reject_constants else None, parse_int=parse_int)
    except RecursionError as error:
        raise ValueError("Invalid JSON: document nesting is too deep.") from error


def decode_local_json(data: bytes, *, max_depth: int, parse_int: Callable[[str], object] | None = None) -> Any:
    """Decode bounded-depth UTF-8 JSON bytes after reading and any pin checks."""
    depth = 0
    in_string = escaped = False
    for byte in data:
        if in_string:
            if escaped:
                escaped = False
            elif byte == ord("\\"):
                escaped = True
            elif byte == ord('"'):
                in_string = False
        elif byte == ord('"'):
            in_string = True
        elif byte in b"[{":
            depth += 1
            if depth > max_depth:
                raise LocalJSONDepthError("Local JSON nesting exceeds the limit.")
        elif byte in b"]}":
            depth -= 1
    return unambiguous_loads(data.decode("utf-8-sig"), reject_constants=True, parse_int=parse_int)


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members: dict[str, Any] = {}
    for name, value in pairs:
        if name in members:
            raise ValueError("Invalid JSON: duplicate object member.")
        members[name] = value
    return members
