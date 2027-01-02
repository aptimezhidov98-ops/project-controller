"""Bounded Linux process-group handling for the code-defined synthetic rehearsal."""

import os
import selectors
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from time import monotonic, sleep


@dataclass(frozen=True)
class ProcessObservation:
    data: bytes
    exit_code: int | None
    reason: str
    cleanup: str
    elapsed_ms: int


def supported() -> bool:
    # Windows would need a verified containment implementation, not just kill().
    return (sys.platform == "linux" and hasattr(os, "killpg") and hasattr(os, "set_blocking")
            and Path("/proc/self/fd").is_dir())


def _interruption(cancel: Event | None, deadline: float) -> str | None:
    if cancel is not None and cancel.is_set():
        return "cancelled"
    return "timeout" if monotonic() >= deadline else None


def _bounded_wait(process: subprocess.Popen[bytes], deadline: float, cancel: Event | None) -> str:
    while True:
        reason = _interruption(cancel, deadline)
        if reason is not None:
            return reason
        try:
            process.wait(timeout=max(0.001, min(0.05, deadline - monotonic())))
            return "exited"
        except subprocess.TimeoutExpired:
            continue


def _collect(process: subprocess.Popen[bytes], data: bytearray, limit: int,
             deadline: float, cancel: Event | None) -> str:
    if process.stdout is None:
        return "pipe_unconfirmed"
    fd = process.stdout.fileno()
    os.set_blocking(fd, False)
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            reason = _interruption(cancel, deadline)
            if reason is not None:
                return reason
            if not selector.select(max(0, min(0.05, deadline - monotonic()))):
                continue
            try:
                block = os.read(fd, limit + 1 - len(data))
            except BlockingIOError:
                continue
            if not block:
                break
            data.extend(block)
            if len(data) > limit:
                del data[limit:]
                return "output_limit"
    return _bounded_wait(process, deadline, cancel)


def _group_gone(pid: int) -> bool:
    deadline = monotonic() + 0.2
    while True:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        if monotonic() >= deadline:
            return False
        sleep(0.01)


def _reap(process: subprocess.Popen[bytes]) -> str:
    # Never signal a group after its leader has been reaped (PID reuse).
    # With start_new_session and an unreaped direct child the ID is reserved.
    confirmed = True
    if process.returncode is None:
        # Give a cooperating fixed fixture a bounded opportunity to reap its
        # own children, then kill the same still-reserved group before wait().
        try:
            os.killpg(process.pid, signal.SIGTERM)
            sleep(0.25)
        except (OSError, KeyboardInterrupt):
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            confirmed = False
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return "unconfirmed"
    return "confirmed" if confirmed and _group_gone(process.pid) else "unconfirmed"


def _run_fixed(args: list[str], cwd_fd: int, env: dict[str, str], *, limit: int,
               timeout: float, cancel: Event | None = None) -> ProcessObservation:
    if not supported():
        return ProcessObservation(b"", None, "unsupported_containment", "not_started", 0)
    if cancel is not None and cancel.is_set():
        return ProcessObservation(b"", None, "cancelled_before_launch", "not_started", 0)
    began = monotonic()
    try:
        # chdir through the already pinned directory, not a replaceable path.
        process = subprocess.Popen(args, cwd=f"/proc/self/fd/{cwd_fd}", pass_fds=(cwd_fd,), env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   start_new_session=True)
    except (OSError, ValueError, KeyboardInterrupt):
        return ProcessObservation(b"", None, "launch_unconfirmed", "unconfirmed", int((monotonic() - began) * 1000))
    data = bytearray()
    try:
        reason = _collect(process, data, limit, began + timeout, cancel)
    except KeyboardInterrupt:
        reason = "cancelled"
    except (OSError, ValueError, subprocess.SubprocessError):
        reason = "pipe_unconfirmed"
    finally:
        try:
            if process.stdout is not None:
                process.stdout.close()
        finally:
            cleanup = _reap(process)
    return ProcessObservation(bytes(data), process.returncode, reason, cleanup, int((monotonic() - began) * 1000))
