"""Decode JSON documents without silently selecting one repeated member."""

import json
from typing import Any


def _invalid_constant(_: str) -> Any:
    raise ValueError("Invalid JSON: non-standard constant.")


def unambiguous_loads(document: str | bytes | bytearray, *, reject_constants: bool = False) -> Any:
    try:
        return json.loads(document, object_pairs_hook=_unique_members,
                          parse_constant=_invalid_constant if reject_constants else None)
    except RecursionError as error:
        raise ValueError("Invalid JSON: document nesting is too deep.") from error


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members: dict[str, Any] = {}
    for name, value in pairs:
        if name in members:
            raise ValueError("Invalid JSON: duplicate object member.")
        members[name] = value
    return members
