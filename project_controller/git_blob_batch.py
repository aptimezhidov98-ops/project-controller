"""Read a capped set of pinned blobs with Git's batch framing."""

import re
from collections.abc import Callable
from io import BytesIO

_OID = re.compile(r"[0-9a-f]{40}")
_SIZE = re.compile(rb"0|[1-9][0-9]{0,19}")
_KINDS = {b"blob", b"tree", b"commit", b"tag"}
_HEADER_BYTES = 96
_MAX_OBJECTS = 48
_MAX_BLOB_BYTES = 64 * 1024
_BatchRead = Callable[[tuple[str, ...], int, bytes], bytes]


def exact_oid(value: str) -> bool:
    return isinstance(value, str) and _OID.fullmatch(value) is not None and value != "0" * 40


class SourceUnavailable(ValueError):
    """The pinned object is missing. Oversized blobs have a different outcome."""


def _queries(oids: tuple[str, ...]) -> bytes:
    return ("\n".join(oids) + "\n").encode("ascii")


def _header(stream: BytesIO, oid: str) -> tuple[bytes, int] | None:
    line = stream.readline(_HEADER_BYTES)
    if not line.endswith(b"\n"):
        raise ValueError("Incomplete local Git batch header.")
    parts = line[:-1].split(b" ")
    if parts[0] != oid.encode("ascii"):
        raise ValueError("Local Git batch object is out of sequence.")
    if len(parts) == 2 and parts[1] == b"missing":
        return None
    if len(parts) != 3 or parts[1] not in _KINDS or _SIZE.fullmatch(parts[2]) is None:
        raise ValueError("Invalid local Git batch header.")
    return parts[1], int(parts[2])


def pinned_blob_size(raw: bytes, oid: str) -> int | None:
    """Strictly identify one object without reading its contents."""
    stream = BytesIO(raw)
    item = _header(stream, oid)
    if stream.read(1) or (item is not None and item[0] != b"blob"):
        raise ValueError("Invalid single-blob preflight.")
    return None if item is None else item[1]


def _metadata(raw: bytes, oids: tuple[str, ...], limit: int, *, require_present: bool) -> dict[str, int]:
    stream = BytesIO(raw)
    sizes: dict[str, int] = {}
    for oid in oids:
        item = _header(stream, oid)
        if require_present and item is None:
            raise SourceUnavailable("Pinned source missing during preflight.")
        if require_present and item is not None and item[0] != b"blob":
            raise ValueError("Pinned source has an unexpected object type.")
        if item is not None and item[0] == b"blob" and item[1] <= limit:
            sizes[oid] = item[1]
    if stream.read(1):
        raise ValueError("Unexpected trailing metadata in local Git batch.")
    return sizes


def _contents(raw: bytes, sizes: dict[str, int]) -> dict[str, bytes]:
    stream = BytesIO(raw)
    contents: dict[str, bytes] = {}
    for oid, size in sizes.items():
        item = _header(stream, oid)
        if item is None:
            continue
        if item != (b"blob", size):
            raise ValueError("Local Git batch metadata changed before reading content.")
        data = stream.read(size)
        if len(data) != size or stream.read(1) != b"\n":
            raise ValueError("Incomplete local Git batch object.")
        contents[oid] = data
    if stream.read(1):
        raise ValueError("Unexpected trailing content in local Git batch.")
    return contents


def _unique_oids(oids: tuple[str, ...]) -> tuple[str, ...]:
    if len(oids) > _MAX_OBJECTS:
        raise ValueError("Local Git batch exceeds its input limits.")
    if not all(exact_oid(oid) for oid in oids):
        raise ValueError("Local Git batch requires exact object IDs.")
    return tuple(dict.fromkeys(oids))


def confirm_blob_batch(oids: tuple[str, ...], limit: int, read: _BatchRead) -> None:
    """Check current presence/type/size without rereading already confirmed source bytes."""
    if type(limit) is not int or limit < 1:
        raise ValueError("Expected the pinned profile's source limit.")
    unique = _unique_oids(oids)
    if unique:
        sizes = _metadata(read(("--batch-check",), len(unique) * _HEADER_BYTES, _queries(unique)),
                          unique, limit, require_present=True)
        if sizes.keys() != set(unique):
            raise ValueError("Cached source exceeds the selected profile limit.")


def read_blob_batch(oids: tuple[str, ...], limit: int, read: _BatchRead, *,
                    require_present: bool = False) -> dict[str, bytes | None]:
    """Preflight types and lengths; missing or oversized blobs affect only their slots."""
    if len(oids) > _MAX_OBJECTS or type(limit) is not int or not 1 <= limit <= _MAX_BLOB_BYTES:
        raise ValueError("Local Git batch exceeds its input limits.")
    unique = _unique_oids(oids)
    if not unique:
        return {}
    sizes = _metadata(read(("--batch-check",), len(unique) * _HEADER_BYTES, _queries(unique)), unique, limit,
                      require_present=require_present)
    found = {}
    if sizes:
        output_limit = sum(sizes.values()) + len(sizes) * (_HEADER_BYTES + 1)
        found = _contents(read(("--batch",), output_limit, _queries(tuple(sizes))), sizes)
        if require_present and found.keys() != sizes.keys():
            raise SourceUnavailable("Pinned source disappeared after preflight.")
    return {oid: found.get(oid) for oid in unique}
