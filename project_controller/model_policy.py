"""One bounded, read-only loader for model-policy files in both public interfaces."""

import os
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .json_input import LocalJSONDepthError, decode_local_json
from .local_file import LocalFileError, validate_local_path

_DEFAULT_BYTES = 1024 * 1024
_DEFAULT_DEPTH = 128
_MESSAGES = {
    "size": "Policy file exceeds the selected size limit.",
    "depth": "Policy JSON exceeds the selected depth limit.",
    "path": "Select an explicit local policy path.",
    "not_regular": "Policy must be a regular file.",
    "changed": "Policy file changed while being read.",
    "missing": "Policy file not found.",
    "access": "Cannot access the policy file.",
    "encoding": "Invalid JSON policy encoding; expected UTF-8.",
    "duplicate": "Invalid JSON: duplicate object member.",
    "constant": "Invalid JSON: non-standard constant.",
    "json": "Invalid JSON policy document.",
    "decoder_depth": "JSON nesting exceeds the decoder's supported depth.",
    "schema": "Invalid model policy structure.",
    "resource": "Insufficient resources to read or evaluate the selected policy.",
}
_JSON_FAILURES = {message: code for code, message in _MESSAGES.items() if code in ("duplicate", "constant")}
_JSON_FAILURES["Invalid JSON: document nesting is too deep."] = "decoder_depth"


class PolicyLimitsError(ValueError):
    """The explicit expanded bounds are not finite supported integers."""


@dataclass(frozen=True)
class PolicyLimits:
    max_bytes: int = _DEFAULT_BYTES
    max_depth: int = _DEFAULT_DEPTH

    def __post_init__(self) -> None:
        if (type(self.max_bytes) is not int or type(self.max_depth) is not int
                or not _DEFAULT_BYTES <= self.max_bytes < sys.maxsize
                or not _DEFAULT_DEPTH <= self.max_depth <= sys.maxsize):
            raise PolicyLimitsError("Choose finite policy bounds of at least 1048576 bytes and depth 128.")


def parse_policy_limits(values: Sequence[str]) -> PolicyLimits:
    if len(values) != 2 or any(not value.isascii() or not value.isdecimal()
                               or len(value) > len(str(sys.maxsize)) for value in values):
        raise PolicyLimitsError("Choose two finite integer policy bounds: BYTES DEPTH.")
    return PolicyLimits(int(values[0]), int(values[1]))


class ModelPolicyLoadError(ValueError):
    """A safe reason for refusing a local policy, without path or content details."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(_MESSAGES[reason])


def _preflight(path: Path, limit: int, gui: bool) -> os.stat_result:
    # The window retains its explicit local, no-leaf-symlink path contract.
    # CLI users may still explicitly select a relative or linked regular file
    # (including ordinary filesystem paths on Windows); both pin its identity.
    info = path.lstat() if gui else path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ModelPolicyLoadError("not_regular")
    if info.st_size > limit:
        raise ModelPolicyLoadError("size")
    return info


def _confirm_selected_path(path: Path, observed: os.stat_result, gui: bool) -> None:
    # An atomic save can replace the selected name while the old descriptor
    # remains unchanged. Confirm that the name still identifies these bytes.
    try:
        live = path.lstat() if gui else path.stat()
    except OSError as error:
        raise ModelPolicyLoadError("changed") from error
    if (not stat.S_ISREG(live.st_mode) or not os.path.samestat(observed, live)
            or (observed.st_size, observed.st_mtime_ns) != (live.st_size, live.st_mtime_ns)):
        raise ModelPolicyLoadError("changed")


def _read_bytes(path: Path, limit: int, *, gui: bool) -> bytes:
    before = _preflight(path, limit, gui)
    flags = getattr(os, "O_NONBLOCK", 0) | (getattr(os, "O_NOFOLLOW", 0) if gui else 0)

    def opener(name: str, mode: int) -> int:
        return os.open(name, mode | flags)

    with open(path, "rb", opener=opener) as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ModelPolicyLoadError("not_regular")
        if not os.path.samestat(before, opened):
            raise ModelPolicyLoadError("changed")
        if opened.st_size > limit:
            raise ModelPolicyLoadError("size")
        # The finite limit is explicit but may be large. Read at most the
        # observed size + 1, not a huge allocation from the selected limit.
        data = stream.read(opened.st_size + 1)
        after = os.fstat(stream.fileno())
    if len(data) > limit:
        raise ModelPolicyLoadError("size")
    if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(data) != opened.st_size:
        raise ModelPolicyLoadError("changed")
    _confirm_selected_path(path, after, gui)
    return data


def _decode_policy(data: bytes, limits: PolicyLimits) -> object:
    try:
        return decode_local_json(data, max_depth=limits.max_depth)
    except LocalJSONDepthError as error:
        raise ModelPolicyLoadError("depth") from error
    except UnicodeDecodeError as error:
        raise ModelPolicyLoadError("encoding") from error
    except ValueError as error:
        raise ModelPolicyLoadError(_JSON_FAILURES.get(str(error), "json")) from error


def _validate_gui_path(path: Path | str) -> None:
    if not Path(path).is_absolute():
        raise ModelPolicyLoadError("path")
    try:
        # Validate the selected spelling before Path can normalize separators.
        validate_local_path(os.fspath(path))
    except LocalFileError as error:
        raise ModelPolicyLoadError("path") from error


def load_model_policy(path: Path | str, *, limits: PolicyLimits = PolicyLimits(), gui: bool = False) -> object:
    """Read confirmed bytes before strict decoding; never select a model or reserve units."""
    try:
        if gui:
            _validate_gui_path(path)
        data = _read_bytes(Path(path), limits.max_bytes, gui=gui)
        return _decode_policy(data, limits)
    except FileNotFoundError as error:
        raise ModelPolicyLoadError("missing") from error
    except OSError as error:
        raise ModelPolicyLoadError("access") from error
    except (MemoryError, OverflowError) as error:
        raise ModelPolicyLoadError("resource") from error
    except ModelPolicyLoadError:
        raise
    except ValueError as error:
        raise ModelPolicyLoadError("path") from error
