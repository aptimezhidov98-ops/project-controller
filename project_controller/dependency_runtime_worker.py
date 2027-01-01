"""Private -I -S worker for one trusted synchronous test. Never run discovery."""

import base64
import importlib
import importlib.abc
import inspect
import json
import os
import sys
import unittest
from collections import Counter
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import CodeType, FrameType, FunctionType, ModuleType

_IGNORED = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
_Edge = tuple[str, int, int, str, int, str]


def _register(code: CodeType, known: dict[int, CodeType]) -> None:
    # co_filename and even structural code equality can match unrelated dynamic code.
    known[id(code)] = code
    for value in code.co_consts:
        if isinstance(value, CodeType):
            _register(value, known)


class _Selected(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Supply just the selected bytes, with empty namespaces for omitted parents."""

    def __init__(self, sources: dict[str, str]) -> None:
        self.modules: dict[str, CodeType] = {}
        self.packages: set[str] = set()
        self.known: dict[int, CodeType] = {}
        self.loaded: set[str] = set()
        self.incomplete = 0
        for path, data in sources.items():
            name = self.module_name(path)
            root = name.split(".")[0]
            if not name or name in self.modules or root in sys.modules or root in sys.stdlib_module_names:
                raise ValueError("Ambiguous module.")
            parts = name.split(".")
            self.packages.update(".".join(parts[:i]) for i in range(1, len(parts)))
            self.modules[name] = compile(base64.b64decode(data), path, "exec", dont_inherit=True)
        for name, code in self.modules.items():
            if code.co_filename.endswith("/__init__.py"):
                self.packages.add(name)
            elif name in self.packages:
                raise ValueError("Module used as package.")

    @staticmethod
    def module_name(path: str) -> str:
        return path[:-3].replace("/", ".").removesuffix(".__init__")

    def find_spec(self, fullname: str, path=None, target=None) -> ModuleSpec | None:
        if fullname in self.modules:
            return ModuleSpec(fullname, self, is_package=fullname in self.packages)
        if fullname in self.packages:
            return ModuleSpec(fullname, None, is_package=True)
        return None

    def exec_module(self, module: ModuleType) -> None:
        code = self.modules[module.__name__]
        _register(code, self.known)
        # A caller may catch an import failure. Reject even a later successful retry.
        self.incomplete += 1
        module.__file__ = code.co_filename
        exec(code, vars(module))
        self.incomplete -= 1
        self.loaded.add(code.co_filename)


def _ordinary(code: CodeType) -> bool:
    return bool(code.co_flags & inspect.CO_OPTIMIZED and not code.co_flags & _IGNORED
                and code.co_name.isidentifier())


class _Profile:
    def __init__(self, test: CodeType, known: dict[int, CodeType]):
        self.test = test
        self.known = known
        self.active: FrameType | None = None
        self.entries = 0
        self.calls: Counter[_Edge] = Counter()
        self.pid = os.getpid()
        self.overflow = False

    def __call__(self, frame: FrameType, event: str, arg: object) -> None:
        if event == "return" and frame is self.active:
            self.active = None
        if event != "call" or self.overflow:
            return
        if self.active is None:
            if frame.f_code is self.test:
                self.active = frame
                self.entries += 1
            return
        caller = frame.f_back
        if caller is None or os.getpid() != self.pid:
            return
        source, target = caller.f_code, frame.f_code
        if (self.known.get(id(source)) is source and self.known.get(id(target)) is target
                and _ordinary(source) and _ordinary(target)):
            edge = (source.co_filename, caller.f_lineno, caller.f_lasti,
                    target.co_filename, target.co_firstlineno, target.co_name)
            self.calls[edge] += 1
            self.overflow = len(self.calls) > 128 or self.calls[edge] > 1_000_000


def _make_case(module: ModuleType, owner: str, method: str) -> unittest.TestCase:
    cls = vars(module)[owner]
    if not issubclass(cls, unittest.TestCase) or cls.__module__ != module.__name__:
        raise ValueError("Unsupported test class.")
    # Running a single case directly bypasses suite-level skip and setup hooks.
    if any(hook in vars(module) for hook in ("setUpModule", "tearDownModule")):
        raise ValueError("Module fixtures require a suite.")
    for hook in ("setUpClass", "tearDownClass"):
        if inspect.getattr_static(cls, hook) is not inspect.getattr_static(unittest.TestCase, hook):
            raise ValueError("Class fixtures require a suite.")
    return cls(method)


def _run(test: str, name: str, sources: dict[str, str]) -> bytes:
    selected = _Selected(sources)
    sys.meta_path.insert(0, selected)
    module = importlib.import_module(selected.module_name(test))
    owner, _, method = name.rpartition(".")
    case = None
    if owner:
        case = _make_case(module, owner, method)
        function = vars(type(case))[method]
    else:
        function = vars(module)[method]
    if not isinstance(function, FunctionType):
        raise TypeError("Expected Python test function.")
    code = function.__code__
    if selected.known.get(id(code)) is not code or code.co_filename != test or not _ordinary(code):
        raise ValueError("Unpinned or unsupported test.")
    profile = _Profile(code, selected.known)
    sys.setprofile(profile)
    try:
        if case is None:
            if function() is not None:
                raise ValueError("Unexpected test result.")
        else:
            result = unittest.TestResult()
            case.run(result)
            if not result.wasSuccessful() or result.skipped or result.expectedFailures or result.testsRun != 1:
                raise ValueError("Test did not pass.")
        if profile.entries != 1 or profile.overflow or os.getpid() != profile.pid or id(sys.getprofile()) != id(profile):
            raise ValueError("Incomplete observation.")
    finally:
        sys.setprofile(None)
    if selected.incomplete:
        raise ValueError("Incomplete module import.")
    rows = [[*key, count] for key, count in sorted(profile.calls.items())]
    return json.dumps([sorted(selected.loaded), rows], ensure_ascii=True).encode("ascii")


def main() -> int:
    if not (sys.flags.isolated and sys.flags.no_site):
        return 2
    # Load only the sibling resource helper, without preloading the project under test.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    limits = importlib.import_module("dependency_large_worker")
    sys.path.pop(0)
    if not limits._limit_memory():
        return 2
    with os.fdopen(os.dup(1), "wb") as output:
        os.dup2(2, 1)
        payload = json.load(sys.stdin.buffer)
        output.write(_run(*payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
