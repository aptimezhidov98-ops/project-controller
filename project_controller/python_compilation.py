"""Compile one already bounded AST as data; never execute or load candidate code."""

import ast
import re
import sys
import warnings
from typing import Literal, TypedDict

_TARGET = re.compile(r"cpython-3\.(?:0|[1-9][0-9]?)", re.ASCII)


class CompilationEvidence(TypedDict):
    status: Literal["compiled", "failed", "unverified"]
    reason: str


def valid_compiler_target(value: object) -> bool:
    return isinstance(value, str) and _TARGET.fullmatch(value) is not None


def current_compiler_target() -> str | None:
    if sys.implementation.name != "cpython":
        return None
    target = f"cpython-{sys.version_info.major}.{sys.version_info.minor}"
    return target if valid_compiler_target(target) else None


def compile_candidate(tree: ast.Module | None, target: str) -> CompilationEvidence:
    """Check only the declared CPython compiler; discard the code object without execution."""
    if current_compiler_target() != target:
        return {"status": "unverified", "reason": "python_version_mismatch"}
    if tree is None:
        return {"status": "unverified", "reason": "candidate_ast_unavailable"}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            compile(tree, "<candidate>", "exec", dont_inherit=True, optimize=0)
    except SyntaxError:
        return {"status": "failed", "reason": "compile_syntax_error"}
    except (ValueError, TypeError, RecursionError, MemoryError, OverflowError, SystemError):
        return {"status": "unverified", "reason": "compiler_unconfirmed"}
    return {"status": "compiled", "reason": "compiled_without_execution"}
