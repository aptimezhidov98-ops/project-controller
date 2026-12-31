"""Best-effort screening for relative repository path labels used in local source reports."""

from .handoff import looks_sensitive
from .python_paths import is_test_path as is_test_path

_SENSITIVE_PARTS = {".git", ".ssh", ".aws", ".codex", ".env", ".config", "secret", "secrets", "credential",
                    "credentials", "password", "passwords", "token", "tokens", "private_key", "private_keys",
                    "api_key", "api_keys", "api-key", "api-keys", "private-keys", "private-key"}
_SENSITIVE_PREFIXES = tuple(name + "." for name in _SENSITIVE_PARTS)


def bounded_label(value: str, limit: int) -> bool:
    try:
        return bool(value) and value.isprintable() and len(value.encode("utf-8")) <= limit
    except UnicodeError:
        return False


def permitted_source_path(path: str) -> bool:
    if (not bounded_label(path, 512)
            or "\\" in path or ":" in path or looks_sensitive(path)):
        return False
    parts = path.split("/")
    return all(part not in {"", ".", ".."} and part.casefold().removesuffix(".py") not in _SENSITIVE_PARTS
               for part in parts)


def permitted_manifest_path(path: str) -> bool:
    """Screen non-Python paths too, including conventional key and credential files."""
    if not permitted_source_path(path):
        return False
    for part in path.casefold().split("/"):
        if part.startswith(_SENSITIVE_PREFIXES) or part.endswith((".key", ".pem", ".pfx", ".p12")):
            return False
    return True
