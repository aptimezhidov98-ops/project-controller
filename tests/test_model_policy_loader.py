"""Exercise the local model-policy contract through the public CLI."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_quality_python import run_cli

from project_controller import __main__ as cli_module

_LIMIT = 1024 * 1024
_DEPTH = 128


def policy():
    return {"budget": 70, "project_budget": {"budget": 70, "spent": 0},
            "period_budget": {"budget": 70, "spent": 0},
            "models": [{"model": "chosen", "effort": "medium", "cost": 40, "available": True}]}


def raw(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def padded(value, size):
    body = raw(value)
    assert len(body) <= size
    return body + b" " * (size - len(body))


def nested(value, depth):
    metadata = 0
    for _ in range(depth - 1):
        metadata = [metadata]
    return raw({**value, "metadata": metadata})


def replace_during_close(path, replacement):
    """Inject real atomic publication after reading, before loader return."""
    actual_open = open

    class Reader:
        def __init__(self, source, mode, opener):
            self.stream = actual_open(source, mode, opener=opener)

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            result = self.stream.__exit__(*args)
            if replacement is None:
                path.unlink()
            else:
                replacement.replace(path)
            return result

        def fileno(self):
            return self.stream.fileno()

        def read(self, size):
            return self.stream.read(size)

    return Reader


class ModelPolicyLoaderCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "Модели private.json"
        self.ledger = self.root / "journal"
        self.document = policy()
        self.path.write_bytes(raw(self.document))

    def invoke(self, *extra, path=None, model="chosen"):
        return run_cli("recommend", "development", "--policy", path if path is not None else self.path,
                       "--all-budgets", "--spent", "0", "--check-pair", model, "medium",
                       "--reservation-snapshot", self.ledger, "example", "task", "period", *extra)

    def accepted(self, *extra, path=None, model="chosen"):
        code, out, err = self.invoke(*extra, path=path, model=model)
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(report["status"], "within_policy")
        self.assertEqual(report["model"], model)
        self.assertFalse(self.ledger.exists())
        return report

    def refused(self, message, *extra, path=None, parser=False):
        with (patch.object(cli_module, "evaluate_policy", wraps=cli_module.evaluate_policy) as evaluate,
              patch.object(cli_module, "observe_snapshot", wraps=cli_module.observe_snapshot) as ledger):
            code, out, err = self.invoke(*extra, path=path)
        self.assertEqual((code, out), (2 if parser else 1, ""))
        self.assertIn(message.lower(), err.lower())
        self.assertNotIn(str(self.root), err)
        if message in ("size limit", "depth limit"):
            self.assertIn("--policy-limits BYTES DEPTH", err)
            self.assertIn("Selected bounds:", err)
        evaluate.assert_not_called()
        ledger.assert_not_called()
        self.assertFalse(self.ledger.exists())

    def test_default_byte_boundaries_and_explicit_finite_extension_do_not_truncate(self):
        expected = self.accepted()
        for size in (65535, 65536, 65537, _LIMIT):
            with self.subTest(size=size):
                self.path.write_bytes(padded(self.document, size))
                self.assertEqual(self.accepted(), expected)
        body = padded(self.document, _LIMIT + 1)
        self.path.write_bytes(body)
        self.refused("size limit")
        self.assertEqual(self.path.read_bytes(), body)
        self.assertEqual(self.accepted("--policy-limits", str(_LIMIT + 1), str(_DEPTH)), expected)
        self.path.write_bytes(body + b" ")
        self.refused("size limit", "--policy-limits", str(_LIMIT + 1), str(_DEPTH))
        self.assertEqual(self.path.read_bytes(), body + b" ")

    def test_legacy_depth_boundaries_and_explicit_extension(self):
        expected = self.accepted()
        for depth in (32, 33, 65, _DEPTH):
            with self.subTest(depth=depth):
                self.path.write_bytes(nested(self.document, depth))
                self.assertEqual(self.accepted(), expected)
        self.path.write_bytes(nested(self.document, _DEPTH + 1))
        self.refused("depth limit")
        self.assertEqual(self.accepted("--policy-limits", str(_LIMIT), str(_DEPTH + 1)), expected)
        self.path.write_bytes(nested(self.document, _DEPTH + 2))
        self.refused("depth limit", "--policy-limits", str(_LIMIT), str(_DEPTH + 1))

    def test_large_meaningful_legacy_catalogue_bom_and_unicode_are_supported(self):
        expected = self.accepted()
        expanded = {**self.document, "models": self.document["models"] + [
            {"model": f"model-{index:04d}", "effort": "medium", "cost": index + 1, "available": True}
            for index in range(2500)]}
        large = raw(expanded)
        self.assertGreater(len(large), 65536)
        self.path.write_bytes(large)
        self.assertEqual(self.accepted(), expected)
        model = "Модель 🌲"
        self.document["models"][0]["model"] = model
        for bom in (b"", b"\xef\xbb\xbf"):
            self.path.write_bytes(bom + raw(self.document))
            self.accepted(model=model)

    def test_invalid_expanded_limits_rejected_before_policy_or_ledger_read(self):
        self.path.unlink()
        for option in (("0", "128"), ("1048576", "0"), ("1048576", "127"), ("1048575", "128"),
                       ("NaN", "128"), ("1e6", "128"), ("9" * 80, "128"), ("1048576", "９")):
            with self.subTest(option=option):
                self.refused("policy-limits", "--policy-limits", *option, parser=True)
        self.refused("policy-limits", "--policy-limits", "1048576", "128", "--policy-limits", "2097152", "256",
                     parser=True)

    def test_strict_json_and_access_errors_distinct_and_no_side_effects(self):
        body = raw(self.document)
        cases = ((body[:-1] + b',"budget":80}', "duplicate"),
                 (body.replace(b'"model":"chosen"', b'"model":"chosen","model":"other"'), "duplicate"),
                 (body[:-1] + b',"metadata":NaN}', "non-standard constant"),
                 (body[:-1], "Invalid JSON"), (body + b"\xff", "UTF-8"))
        for invalid, message in cases:
            with self.subTest(message=message):
                self.path.write_bytes(invalid)
                self.refused(message)
                self.assertEqual(self.path.read_bytes(), invalid)
        self.refused("regular file", path=self.root)
        self.refused("not found", path=self.root / "missing.json")
        self.path.write_bytes(body)
        actual_stat = Path.stat

        def inaccessible(source, *args, **kwargs):
            if source == self.path:
                raise PermissionError("PRIVATE path or content")
            return actual_stat(source, *args, **kwargs)

        with patch.object(Path, "stat", new=inaccessible):
            self.refused("access")
        self.assertEqual(self.path.read_bytes(), body)

    def test_extremely_large_selected_bound_only_reads_observed_file_size_and_changed_bytes_refused(self):
        from project_controller import model_policy

        actual_open = open
        body = self.path.read_bytes()
        requested = []
        grow = False
        path = self.path

        class Reader:
            def __init__(self, source, mode, opener):
                self.stream = actual_open(source, mode, opener=opener)

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def fileno(self):
                return self.stream.fileno()

            def read(self, size):
                requested.append(size)
                self_test.assertEqual(size, len(body) + 1)
                if grow:
                    with actual_open(path, "ab") as edited:
                        edited.write(b" ")
                return self.stream.read(size)

        self_test = self
        with patch.object(model_policy, "open", side_effect=Reader, create=True):
            self.accepted("--policy-limits", str(sys.maxsize - 1), "256")
            grow = True
            self.refused("changed")
        self.assertEqual(requested, [len(body) + 1, len(body) + 1])
        self.assertEqual(path.read_bytes(), body + b" ")

    def test_selected_policy_replaced_or_removed_after_read_is_not_used_for_cli_evaluation(self):
        from project_controller import model_policy

        body = raw(self.document)
        for remove in (False, True):
            with self.subTest(remove=remove):
                self.path.write_bytes(body)
                replacement = None if remove else self.root / "replacement.json"
                if replacement is not None:
                    replacement.write_bytes(b'{"budget":true}')
                with patch.object(model_policy, "open", side_effect=replace_during_close(self.path, replacement), create=True):
                    self.refused("changed")
                if remove:
                    self.assertFalse(self.path.exists())
                else:
                    self.assertEqual(self.path.read_bytes(), b'{"budget":true}')

    def test_ordinary_relative_and_explicit_regular_symlink_paths_still_work(self):
        expected = self.accepted()
        cwd = Path.cwd()
        try:
            os.chdir(self.root)
            self.assertEqual(self.accepted(path=Path(self.path.name)), expected)
        finally:
            os.chdir(cwd)
        linked = self.root / "linked.json"
        try:
            linked.symlink_to(self.path)
        except (OSError, NotImplementedError):
            pass  # Some Windows CI accounts cannot create links; relative path is still exercised.
        else:
            self.assertEqual(self.accepted(path=linked), expected)
