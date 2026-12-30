"""Internal whole-module parser entry point. Input is data, never imported or run."""

import os
import sys
from pathlib import Path

_MEMORY = 256 * 1024 * 1024


def _windows_memory() -> bool:
    # One Job for this short-lived process. Assign before reading any source.
    import ctypes
    from ctypes import (  # platform-specific WinDLL is looked up only on Windows
        POINTER,
        Structure,
        byref,
        c_int,
        c_longlong,
        c_size_t,
        c_uint32,
        c_ulonglong,
        c_void_p,
        sizeof,
    )

    class Basic(Structure):
        _fields_ = (("process_time", c_longlong), ("job_time", c_longlong), ("flags", c_uint32),
                    ("min_working_set", c_size_t), ("max_working_set", c_size_t), ("active_processes", c_uint32),
                    ("affinity", c_size_t), ("priority", c_uint32), ("scheduling", c_uint32))

    class Extended(Structure):
        _fields_ = (("basic", Basic), ("io_counters", c_ulonglong * 6), ("process_memory", c_size_t),
                    ("job_memory", c_size_t), ("peak_process_memory", c_size_t), ("peak_job_memory", c_size_t))

    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    create = kernel.CreateJobObjectW
    create.argtypes, create.restype = [c_void_p, c_void_p], c_void_p
    configure = kernel.SetInformationJobObject
    configure.argtypes, configure.restype = [c_void_p, c_int, POINTER(Extended), c_uint32], c_int
    assign = kernel.AssignProcessToJobObject
    assign.argtypes, assign.restype = [c_void_p, c_void_p], c_int
    current = kernel.GetCurrentProcess
    current.argtypes, current.restype = [], c_void_p
    job = create(None, None)
    if not job:
        return False
    limits = Extended()
    limits.basic.flags = 0x100 | 0x2000  # PROCESS_MEMORY and KILL_ON_JOB_CLOSE
    limits.process_memory = _MEMORY
    # Intentionally retain the job handle until this one child exits.
    return bool(configure(job, 9, byref(limits), sizeof(limits)) and assign(job, current()))


def _limit_memory() -> bool:
    if os.name == "nt":
        return _windows_memory()
    if not sys.platform.startswith("linux"):
        return False
    import resource
    previous = resource.getrlimit(resource.RLIMIT_AS)
    limit = min([_MEMORY] + [n for n in previous if n != resource.RLIM_INFINITY])
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    return limit > 0 and resource.getrlimit(resource.RLIMIT_AS) == (limit, limit)


def main() -> int:
    try:
        if not _limit_memory():
            return 20
    except (ImportError, OSError, AttributeError, ValueError):
        return 20
    # -I -S: ignore PYTHONPATH, user site, .pth and sitecustomize. The only
    # added import root is the trusted installed application, not the input.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from project_controller.dependency_large import MAX_RESULT
    from project_controller.dependency_metadata import (
        LARGE_PROFILE,
        LARGE_SOURCE_BYTES,
        canonical,
        parse_file,
    )
    from project_controller.git_change_inventory import git_blob_digest
    try:
        path, oid = sys.argv[1:]
        data = sys.stdin.buffer.read(LARGE_SOURCE_BYTES + 1)
        if len(data) > LARGE_SOURCE_BYTES or git_blob_digest(data).hex() != oid:
            return 23
        row = parse_file(path, oid, data, profile=LARGE_PROFILE, propagate_memory=True)
        result = canonical(row)
        if len(result) > MAX_RESULT:
            return 22
        sys.stdout.buffer.write(result)
        return 0
    except MemoryError:
        return 21


if __name__ == "__main__":
    raise SystemExit(main())
