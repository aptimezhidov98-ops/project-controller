"""Pure Python naming rules. These do not authorize file access."""

import keyword
import re

MAX_LABEL_CHARS = 160
_COMPONENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def has_python_suffix(path: str) -> bool:
    return path.endswith(".py")


def is_module_component(value: str) -> bool:
    return _COMPONENT.fullmatch(value) is not None and not keyword.iskeyword(value)


def is_source_label(value: object) -> bool:
    """A concrete supported Python file label; not permission to open a path."""
    return (isinstance(value, str) and len(value) <= MAX_LABEL_CHARS and has_python_suffix(value)
            and all(is_module_component(part) for part in value[:-3].split("/")))


def is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") and name.startswith("test_") and has_python_suffix(name)
