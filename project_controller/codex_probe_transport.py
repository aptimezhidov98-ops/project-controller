"""Bounded Windows subprocess transport for the fixed, user-confirmed Codex probe."""

import hashlib
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from typing import Protocol

from .codex_connection_probe import PROBE_REQUEST, ProbeOutput
from .windows_probe_pin import lock_executable_path

_KNOWN_INSTALL = Path(
    "Programs/nodejs/node_modules/@openai/codex/node_modules/@openai/codex-win32-x64"
    "/vendor/x86_64-pc-windows-msvc/bin/codex.exe"
)
# Only this OpenAI-signed binary was exercised end-to-end. No PATH fallback.
_KNOWN_EXECUTABLE = "6eec5fe53d543a96e588e4c21810824b31154770dea9dac1ad2c1d9c8a177c42"
# Codex may log out incompatible auth. Only use these flags in our dedicated profile.
_SUBSCRIPTION = ("-c", 'forced_login_method="chatgpt"', "-c", 'cli_auth_credentials_store="file"')


def _known_binary(path: Path) -> bool:
    if path.stat().st_size != 400_628_016:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest() == _KNOWN_EXECUTABLE


def subscription_environment(home: Path, environ: Mapping[str, str]) -> dict[str, str]:
    result = {
        key: value for key, value in environ.items()
        if not key.upper().startswith(("OPENAI_", "CODEX_", "AZURE_OPENAI_"))
    }
    result["CODEX_HOME"] = str(home)
    return result


def _read_pipe(process: subprocess.Popen[bytes], limit: int, reply: Queue[bytes | OSError]) -> None:
    stream = process.stdout
    if stream is None:
        reply.put(OSError("Missing response pipe."))
        return
    try:
        with stream:
            data = stream.read(limit + 1)
    except OSError as error:
        reply.put(error)
    else:
        reply.put(data)


@contextmanager
def probe_workspace(parent: Path | None = None) -> Iterator[Path]:
    """Allow a brief Windows sharing delay, but do not suppress cleanup failure."""
    workspace = TemporaryDirectory(prefix="workspace-", dir=parent)
    try:
        yield Path(workspace.name)
    finally:
        deadline = monotonic() + 1
        while True:
            try:
                workspace.cleanup()
                break
            except PermissionError as error:
                remaining = deadline - monotonic()
                if getattr(error, "winerror", None) != 32 or remaining <= 0:
                    raise
                sleep(min(0.05, remaining))


def _wait_slice(cancel: Event | None, args: list[str], deadline: float, timeout: float) -> float:
    if cancel is not None and cancel.is_set():
        raise OSError("Connection check cancelled.")
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(args, timeout)
    return min(remaining, 0.1) if cancel is not None else remaining


def _collect(
    process: subprocess.Popen[bytes], args: list[str], limit: int, timeout: float, cancel: Event | None,
) -> ProbeOutput:
    deadline = monotonic() + timeout
    reply: Queue[bytes | OSError] = Queue(maxsize=1)
    Thread(target=_read_pipe, args=(process, limit, reply), daemon=True).start()
    while True:
        try:
            data = reply.get(timeout=_wait_slice(cancel, args, deadline, timeout))
            break
        except Empty:
            continue
    if isinstance(data, OSError):
        raise data
    if len(data) > limit:
        raise OSError("Response exceeded the local limit.")
    while True:
        # The overall deadline must escape this loop; only a wait slice can be retried.
        wait_timeout = _wait_slice(cancel, args, deadline, timeout)
        try:
            return ProbeOutput(data, process.wait(timeout=wait_timeout))
        except subprocess.TimeoutExpired:
            continue


def bounded_output(
    args: list[str], *, cwd: Path, env: dict[str, str], limit: int, timeout: float, merge_error: bool = False,
    cancel: Event | None = None,
) -> ProbeOutput:
    if cancel is not None and cancel.is_set():
        raise OSError("Connection check cancelled.")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.Popen(
        args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_error else subprocess.DEVNULL, creationflags=flags,
    )
    try:
        return _collect(process, args, limit, timeout, cancel)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)


class _Runner(Protocol):
    def __call__(
        self, args: list[str], *, cwd: Path, env: dict[str, str], limit: int, timeout: float,
        merge_error: bool = False, cancel: Event | None = None,
    ) -> ProbeOutput: ...


@dataclass(frozen=True)
class WindowsProbeTransport:
    executable: Path
    workspace: Path
    codex_home: Path
    runner: _Runner = bounded_output
    cancel: Event | None = None

    @classmethod
    def from_installation(cls, workspace: Path, codex_home: Path, cancel: Event | None = None) -> "WindowsProbeTransport | None":
        appdata = os.environ.get("LOCALAPPDATA")
        if sys.platform != "win32" or not appdata:
            return None
        binary = Path(appdata) / _KNOWN_INSTALL
        if not binary.is_absolute() or binary.is_symlink() or str(binary).startswith("\\\\"):
            return None
        try:
            if codex_home.resolve() == (Path.home() / ".codex").resolve():
                return None
        except OSError:
            return None
        return cls(binary, workspace, codex_home, cancel=cancel)

    @contextmanager
    def verified(self) -> Iterator[bool]:
        with lock_executable_path(self.executable):
            yield _known_binary(self.executable)

    def uses_subscription(self) -> bool:
        output = self.runner(
            [str(self.executable), *_SUBSCRIPTION, "login", "status"], cwd=self.workspace,
            env=subscription_environment(self.codex_home, os.environ),
            limit=4096, timeout=12, merge_error=True, cancel=self.cancel,
        )
        return (
            output.exit_code == 0
            and b"Logged in using ChatGPT" in output.data.splitlines()
            and b"API key configured" not in output.data
        )

    def sign_in(self) -> bool:
        # The provider opens its own sign-in page. Its stdout/stderr are never displayed or retained.
        output = self.runner(
            [str(self.executable), *_SUBSCRIPTION, "login"], cwd=self.workspace,
            env=subscription_environment(self.codex_home, os.environ),
            limit=4096, timeout=120, cancel=self.cancel,
        )
        return output.exit_code == 0 and self.uses_subscription()

    def submit(self, request: str) -> ProbeOutput:
        if request != PROBE_REQUEST:
            raise ValueError("Only the fixed connection-check prompt is supported.")
        return self.runner(
            [
                str(self.executable), *_SUBSCRIPTION, "-a", "never", "exec", "--json", "--sandbox", "read-only",
                "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
                "--color", "never", PROBE_REQUEST,
            ],
            cwd=self.workspace, env=subscription_environment(self.codex_home, os.environ),
            limit=64 * 1024, timeout=60, merge_error=False, cancel=self.cancel,
        )
