"""One explicit local test observation. No discovery, map mutation or authorization."""

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from .dependency_metadata import canonical, safe_name, safe_path, sha
from .git_change_inventory import LocalGit, exact_oid, git_blob_digest
from .python_paths import is_source_label, is_test_path
from .quality_report import MAX_SOURCE_BYTES
from .workspace_store import bind_local_directory

_OUTPUT_LIMIT = 65536


def _selection(argv: list[str]) -> tuple[str, str, str, tuple[str, ...]]:
    parser = argparse.ArgumentParser(prog="pc dependency-observe", allow_abbrev=False,
                                     description="Run one trusted local Python test. Not a sandbox.")
    for key in ("repository", "commit"):
        parser.add_argument("--" + key, action="append", required=True)
    parser.add_argument("--trusted-test", nargs=2, metavar=("PATH", "NAME"), action="append", required=True)
    parser.add_argument("--source", action="append", default=[])
    args = parser.parse_args(argv)
    repository, = args.repository
    commit, = args.commit
    (test, name), = args.trusted_test
    paths = (test, *args.source)
    if (not exact_oid(commit) or not is_test_path(test) or not safe_name(name) or name.count(".") > 1
            or "<locals>" in name or not name.split(".")[-1].startswith("test_")
            or not all(is_source_label(p) and safe_path(p) for p in paths)
            or len(paths) > 8 or len(set(p.lower() for p in paths)) != len(paths)):
        raise ValueError("Invalid observation selection.")
    return repository, commit, name, paths


def _payload(repo: LocalGit, pins: dict[str, str], test: str, name: str) -> bytes:
    blobs = repo.blobs(tuple(dict.fromkeys(pins.values())), MAX_SOURCE_BYTES, require_present=True)
    sources = {}
    for path, oid in pins.items():
        data = blobs[oid]
        if data is None or git_blob_digest(data).hex() != oid:
            raise ValueError("Unverified source.")
        sources[path] = base64.b64encode(data).decode("ascii")
    return canonical([test, name, sources])


def _worker(payload: bytes) -> bytes:
    script = Path(__file__).with_name("dependency_runtime_worker.py").resolve(strict=True)
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    with tempfile.TemporaryDirectory() as work, tempfile.TemporaryFile() as result:
        subprocess.run([sys.executable, "-I", "-S", "-B", str(script)], input=payload, cwd=work,
                       env=env, stdout=result, stderr=subprocess.DEVNULL, check=True, timeout=8)
        result.seek(0)
        data = result.read(_OUTPUT_LIMIT + 1)
    if len(data) > _OUTPUT_LIMIT:
        raise ValueError("Observation exceeded output limit.")
    return data


def _calls(rows: list, loaded: dict[str, str]) -> list[dict]:
    if not isinstance(rows, list) or len(rows) > 128:
        raise ValueError("Invalid observation size.")
    result = []
    for caller, line, offset, target, definition, name, count in rows:
        if (caller not in loaded or target not in loaded or not safe_name(name, qualified=False)
                or not all(type(v) is int and 0 < v <= 1_000_000 for v in (line, definition, count))
                or type(offset) is not int or not 0 <= offset <= 10_000_000):
            raise ValueError("Invalid call coordinates.")
        result.append(dict(caller=caller, line=line, offset=offset, target=target,
                           definition=definition, name=name, count=count))
    return result


def _observe(repository: str, commit: str, name: str, paths: tuple[str, ...]) -> dict:
    binding = bind_local_directory(repository)

    def verify_root() -> None:
        if bind_local_directory(repository) != binding:
            raise ValueError("Changed project.")

    repo = LocalGit(repository, root_check=verify_root)
    if repo.head_commit() != commit:
        raise ValueError("Stale selection.")
    tree = repo.tree(commit)
    pins = repo.regular_blobs_at(tree, paths)
    payload = _payload(repo, pins, paths[0], name)
    if repo.head_commit() != commit:
        raise ValueError("Changed HEAD before execution.")
    raw = _worker(payload)
    result = json.loads(raw)
    if not isinstance(result, list):
        raise TypeError("Invalid worker result.")
    loaded_paths, rows = result
    if not isinstance(loaded_paths, list) or paths[0] not in loaded_paths or not set(loaded_paths) <= pins.keys():
        raise ValueError("Invalid loaded set.")
    loaded = {path: pins[path] for path in loaded_paths}
    calls = _calls(rows, loaded)
    if repo.head_commit() != commit:
        raise ValueError("Changed HEAD.")
    return dict(observer="python-profile-v1", project=sha(canonical(asdict(binding))), commit=commit,
                tree=tree, selected=pins, loaded=loaded, test=[paths[0], name], calls=calls,
                relation="adjacent_python_frames",
                environment=dict(python=sys.implementation.name, version=list(sys.version_info[:3]),
                                 platform=sys.platform, isolated=True, site=False),
                coverage=dict(scope="selected_sync_test_body", other_threads="unobserved",
                              subprocesses="unobserved", other_paths="unknown", completeness="partial"),
                absence_refutes=False, authorization="not_evaluated")


def dependency_observe_command(argv: list[str]) -> int:
    try:
        report = _observe(*_selection(argv))
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, RecursionError):
        print("Observation unavailable. Check selection, HEAD and trusted test.", file=sys.stderr)
        return 2
    print(canonical(report).decode("ascii"), end="")
    return 0
