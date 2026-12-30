"""Only synthetic local lesson tests: preserve bounded, sanitized failure evidence."""

import json
import math
from collections import deque
from contextlib import ExitStack
from time import monotonic
from unittest.mock import patch

from test_plan_local import run_cli

from project_controller import lesson_selector, lessons
from project_controller.git_change_inventory import LocalGit
from project_controller.project_plan_save import PublicationUnconfirmed


def _number(value):
    return value if type(value) is int else None


def _trace_fields(error):
    # Report fixed code sites, never the source line, exception message,
    # command arguments, filesystem path, or contents from a fixture.
    site, git = None, {}
    trace = error.__traceback__
    while trace is not None:
        frame = trace.tb_frame
        module = frame.f_globals.get("__name__", "")
        if module.startswith("project_controller."):
            site = {"module": module, "function": frame.f_code.co_name, "line": trace.tb_lineno}
        if module == "project_controller.git_change_inventory" and frame.f_code.co_name == "_consume_git":
            values = frame.f_locals
            process = values.get("process")
            git["process_returncode_after_cleanup"] = _number(getattr(process, "returncode", None))
            deadline = values.get("deadline")
            if type(deadline) in (float, int) and math.isfinite(deadline):
                # Residual operation budget when this exception was observed,
                # not an inferred cause when the Git command failed.
                git["deadline_remaining_ms_at_catch"] = round((deadline - monotonic()) * 1000)
        trace = trace.tb_next
    return {"type": type(error).__name__, "site": site,
            "errno": _number(getattr(error, "errno", None)),
            "winerror": _number(getattr(error, "winerror", None)),
            "returncode": _number(getattr(error, "returncode", None)), **git}


def _chain(error):
    result = []
    while error is not None and len(result) < 5:
        result.append(_trace_fields(error))
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return result


def _observe(function, phase, failures):
    def call(*args, **kwargs):
        started = monotonic()
        try:
            return function(*args, **kwargs)
        except Exception as error:
            status = "publication_outcome_unconfirmed" if isinstance(error, PublicationUnconfirmed) else phase
            failures.append({"phase": status, "elapsed_ms": round((monotonic() - started) * 1000),
                             "exceptions": _chain(error)})
            raise
    return call


def lesson_cli(*flags):
    # These probes are scoped to this in-process synthetic CLI invocation.
    # No production hooks, retries, or changes to exception handling/output.
    failures = deque(maxlen=12)
    probes = ((lessons, "_bind", "binding"), (lessons, "_execute", "operation"),
              (lessons, "_review_evidence", "review_evidence"), (lessons, "_read_optional", "receipt_read"),
              (lesson_selector, "_evaluate", "suggest_evidence"), (lesson_selector, "_confirm_scan", "suggest_recheck"),
              (LocalGit, "_read", "git_read"))
    with ExitStack() as stack:
        for module, name, phase in probes:
            stack.enter_context(patch.object(module, name, _observe(getattr(module, name), phase, failures)))
        rc, output, error = run_cli(*flags)
    return rc, output, error, json.dumps(list(failures), ensure_ascii=True)
