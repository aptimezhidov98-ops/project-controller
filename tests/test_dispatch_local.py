"""Public contract for a read-only dispatch evidence report; never permission to act."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli, task

TARGET = {"task_id": "build", "input_revision": "a" * 64, "attempt_id": "try-3"}


def snapshot(*observations, target=TARGET):
    return {"schema_version": 1, "target": dict(target), "observations": list(observations)}


def event(event_id, kind, **overrides):
    return {**TARGET, "event_id": event_id, "kind": kind, **overrides}


class DispatchLocalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "dispatch-fixture.json"

    def invoke(self, contents):
        raw = contents if isinstance(contents, bytes) else json.dumps(contents).encode()
        self.path.write_bytes(raw)
        before = self.path.stat().st_mtime_ns
        forbidden = AssertionError("a local dispatch report must not contact or launch an executor")
        with (patch("socket.getaddrinfo", side_effect=forbidden),
              patch("socket.socket.connect", side_effect=forbidden),
              patch("subprocess.Popen", side_effect=forbidden), patch("os.system", side_effect=forbidden)):
            result = run_cli("dispatch", "--file", self.path)
        self.assertEqual(self.path.stat().st_mtime_ns, before)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        return result

    def assertReport(self, document, status, next_action):
        code, out, err = self.invoke(document)
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(report["status"], status)
        self.assertEqual(report["next_action"], next_action)
        self.assertEqual(report["evidence_source"], "caller_supplied")
        self.assertEqual(report["authorization"], "not_evaluated")
        return report

    def test_absence_does_not_authorize_preparing_another_dispatch(self):
        self.assertReport(snapshot(), "unknown", "reconcile_status")

    def test_isolated_positive_evidence_does_not_require_intermediate_receipts(self):
        for kind, details, action in (
            ("not_sent", {}, "prepare_dispatch"),
            ("sent", {}, "check_receipt"),
            ("accepted", {}, "check_progress"),
            ("result_received", {"result_sha256": "1" * 64}, "review_result"),
            ("result_verified", {"result_sha256": "1" * 64}, "reconcile_status"),
        ):
            with self.subTest(kind=kind):
                expected = "unknown" if kind == "result_verified" else kind
                self.assertReport(snapshot(event("e1", kind, **details)), expected, action)

    def test_delivery_receipt_and_verified_result_survive_reordering_and_exact_replays(self):
        sent, accepted = event("s", "sent"), event("a", "accepted")
        receipt = event("r", "result_received", result_sha256="1" * 64)
        verified = event("v", "result_verified", result_sha256="1" * 64)
        for log, kind, action in (
            ([sent, accepted], "accepted", "check_progress"),
            ([accepted, receipt], "result_received", "review_result"),
            ([receipt, verified], "result_verified", "record_verification"),
            ([sent, accepted, receipt, verified], "result_verified", "record_verification"),
        ):
            with self.subTest(kind=kind, size=len(log)):
                report = self.assertReport(snapshot(*log), kind, action)
                replay = list(reversed(log)) + log
                self.assertEqual(self.assertReport(snapshot(*replay), kind, action), report)

    def test_equivalent_target_member_order_gives_identical_report_bytes(self):
        accepted = event("a", "accepted")
        original = self.invoke(snapshot(accepted))
        reordered_target = dict(reversed(list(TARGET.items())))
        reordered = self.invoke(snapshot(accepted, target=reordered_target))
        self.assertEqual((original[0], original[2]), (0, ""))
        self.assertEqual(json.loads(original[1])["status"], "accepted")
        self.assertEqual(reordered, original)

    def test_old_proof_is_not_inherited_when_revision_returns_to_an_earlier_value(self):
        old = [event("r1", "result_received", result_sha256="1" * 64, attempt_id="try-1"),
               event("v1", "result_verified", result_sha256="1" * 64, attempt_id="try-1"),
               event("a2", "accepted", input_revision="b" * 64, attempt_id="try-2")]
        unbound = [event("a", "accepted", task_id="other"),
                   event("n", "not_sent", input_revision="b" * 64)]
        self.assertReport(snapshot(*old, *unbound), "unknown", "reconcile_status")
        current_sent = event("s3", "sent")
        self.assertReport(snapshot(*old, current_sent, *unbound), "sent", "check_receipt")
        current_claim = event("v3", "result_verified", result_sha256="1" * 64)
        self.assertReport(snapshot(current_claim, *old, *unbound), "unknown", "reconcile_status")

    def test_plan_pins_dispatch_scope_but_dispatch_never_changes_plan_acceptance(self):
        a, b, d = task("A"), task("B", "A"), task("D")
        a["assignment_id"] = "assignment-1"
        plan = {"schema_version": 1, "project": "demo", "tasks": [a, b, d]}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        plan_file = Path(directory.name) / "plan.json"

        def inspect_plan(*, update=True):
            if update:
                plan_file.write_text(json.dumps(plan), encoding="utf-8")
            code, out, err = run_cli("plan", "--file", plan_file)
            self.assertEqual((code, err), (0, ""))
            return {row["id"]: row for row in json.loads(out)["tasks"]}

        def target_from(row, attempt_id):
            return {"task_id": row["id"], "input_revision": row["input_revision"],
                    "attempt_id": attempt_id}

        assigned = inspect_plan()
        self.assertEqual([assigned[key]["stage"] for key in ("A", "B", "D")],
                         ["assigned", "blocked", "ready"])
        # These attempt IDs come from the simulated transfer log, not the plan.
        original = target_from(assigned["A"], "transport-1")
        self.assertReport(snapshot(target=original), "unknown", "reconcile_status")
        not_sent = event("n1", "not_sent", **original)
        self.assertReport(snapshot(not_sent, target=original), "not_sent", "prepare_dispatch")
        received = event("r1", "result_received", result_sha256="1" * 64, **original)
        verified = dict(received, event_id="v1", kind="result_verified")
        # Give a rewrite a different mtime even on a coarse-grained filesystem.
        os.utime(plan_file, (1_700_000_000, 1_700_000_000))
        before_bytes = plan_file.read_bytes()
        before_mtime = plan_file.stat().st_mtime_ns
        before_files = set(plan_file.parent.iterdir())
        self.assertReport(snapshot(received, verified, target=original),
                          "result_verified", "record_verification")
        self.assertEqual(plan_file.read_bytes(), before_bytes)
        self.assertEqual(plan_file.stat().st_mtime_ns, before_mtime)
        self.assertEqual(set(plan_file.parent.iterdir()), before_files)
        self.assertEqual(inspect_plan(update=False), assigned)

        a["assignment_id"] = "assignment-2"
        reassigned = inspect_plan()
        self.assertEqual(reassigned["D"], assigned["D"])
        self.assertNotEqual(reassigned["A"]["input_revision"], original["input_revision"])
        # Keep the old attempt pin here to isolate the effect of the changed revision.
        new_revision = target_from(reassigned["A"], original["attempt_id"])
        self.assertReport(snapshot(received, verified, target=new_revision),
                          "unknown", "reconcile_status")

        a["assignment_id"] = "assignment-1"
        restored = inspect_plan()
        self.assertEqual(restored, assigned)
        current = target_from(restored["A"], "transport-3")
        # Even with identical plan pins, the old result doesn't belong to the new attempt.
        self.assertReport(snapshot(received, verified, target=current),
                          "unknown", "reconcile_status")
        sent = event("s3", "sent", **current)
        self.assertReport(snapshot(received, verified, sent, target=current), "sent", "check_receipt")
        self.assertEqual(inspect_plan(update=False), restored)
        invented = target_from(restored["A"], a["assignment_id"])
        self.assertReport(snapshot(received, verified, target=invented), "unknown", "reconcile_status")

    def test_contradictions_touching_target_are_unknown_in_both_arrival_orders(self):
        received = event("r", "result_received", result_sha256="1" * 64)
        verified = event("v", "result_verified", result_sha256="1" * 64)
        cases = [
            [event("s", "sent"), event("n", "not_sent")],
            [event("n", "not_sent"), received, verified],
            [received, dict(received, event_id="other", result_sha256="2" * 64)],
            [received, dict(verified, result_sha256="2" * 64)],
            [received, verified, dict(verified, event_id="other", result_sha256="2" * 64)],
            [event("s", "sent"), event("s", "accepted")],
            [received, dict(received, result_sha256="2" * 64)],
        ]
        for change in ({"task_id": "other"}, {"attempt_id": "try-2"}, {"input_revision": "b" * 64}):
            cases.append([received, dict(received, **change), verified])
        for rows in cases:
            with self.subTest(rows=rows):
                report = self.assertReport(snapshot(*rows), "unknown", "reconcile_status")
                self.assertEqual(self.assertReport(snapshot(*reversed(rows)), "unknown",
                                                   "reconcile_status"), report)

    def test_unrelated_event_id_collision_does_not_poison_a_distinct_current_event(self):
        stale = event("s1", "sent", attempt_id="try-1")
        self.assertReport(snapshot(stale, event("s2", "sent"), dict(stale, kind="not_sent")),
                          "sent", "check_receipt")

    def assertRejected(self, payload):
        code, out, err = self.invoke(payload)
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertNotIn("Traceback", err)

    def test_no_authority_can_be_injected_and_malformed_old_rows_are_not_silently_ignored(self):
        sent = event("s", "sent")
        documents = [
            dict(snapshot(sent), authorization="approved"),
            snapshot(sent, target=dict(TARGET, approved=True)),
            snapshot(sent, event("old", "sent", attempt_id="other", execute=True)),
            snapshot(event("s", "accepted", result_sha256="1" * 64)),
            snapshot(event("r", "result_received")), snapshot(event("v", "result_verified")),
            snapshot(event("v", "result_verified", result_sha256=None)),
            snapshot(event("f", "auto_approve")), snapshot(event("f", [])),
            dict(snapshot(), observations={}), dict(snapshot(), target=None), [],
        ]
        for version in (True, 1.0, "1", 2):
            documents.append(dict(snapshot(sent), schema_version=version))
        for key in snapshot():
            documents.append({k: v for k, v in snapshot().items() if k != key})
        for key in TARGET:
            documents.append(snapshot(sent, target={k: v for k, v in TARGET.items() if k != key}))
        for key in sent:
            documents.append(snapshot({k: v for k, v in sent.items() if k != key}))
        for doc in documents:
            with self.subTest(doc=doc):
                self.assertRejected(doc)

    def test_identifiers_and_result_digest_are_exact_not_coerced_or_trimmed(self):
        longest = "0Aa._-" + "x" * 58
        target = dict(TARGET, task_id=longest, attempt_id=longest)
        self.assertReport(snapshot(event(longest, "sent", **target), target=target),
                          "sent", "check_receipt")
        for value in ("", "x" * 65, "_bad", "x/y", "x\n", "К", True, 1, None):
            for key in ("task_id", "attempt_id", "event_id"):
                row = dict(event("e", "sent"), **{key: value})
                with self.subTest(key=key, value=value):
                    self.assertRejected(snapshot(row))
                    if key in TARGET:
                        self.assertRejected(snapshot(target=dict(TARGET, **{key: value})))
        for digest in ("1" * 63, "1" * 65, "A" * 64, "g" * 64, "1" * 64 + "\n", 1):
            with self.subTest(digest=digest):
                self.assertRejected(snapshot(event("r", "result_received", result_sha256=digest)))
                self.assertRejected(snapshot(event("s", "sent", input_revision=digest)))
                self.assertRejected(snapshot(target=dict(TARGET, input_revision=digest)))

    def test_rejects_duplicate_members_and_invalid_utf8_without_a_report(self):
        raw = json.dumps(snapshot(event("e", "sent"))).encode()
        for key, replacement in (
            (b'"schema_version": 1', b'"schema_version": 1, "schema_version": 1'),
            (b'"task_id": "build"', br'"task_id": "build", "task_\u0069d": "build"'),
            (b'"kind": "sent"', b'"kind": "accepted", "kind": "sent"'),
            (b'"schema_version": 1', b'"schema_version": NaN'),
        ):
            with self.subTest(replacement=replacement):
                self.assertIn(key, raw)
                self.assertRejected(raw.replace(key, replacement, 1))
        self.assertRejected(raw + b"\xff")
        self.assertRejected(raw + b"{}")

    def test_caps_raw_observations_before_deduplication_or_scope_filtering(self):
        repeated = [event("e", "sent")] * 128
        self.assertReport(snapshot(*repeated), "sent", "check_receipt")
        self.assertRejected(snapshot(*repeated, repeated[0]))
        self.assertRejected(snapshot(*repeated, event("old", "sent", task_id="other")))

    def test_file_boundaries_apply_before_reporting(self):
        raw = json.dumps(snapshot()).encode().ljust(256 * 1024, b" ")
        self.assertReport(raw, "unknown", "reconcile_status")
        self.assertRejected(raw + b" ")
        self.assertRejected(b"[" * 65 + b"]" * 65)

    def test_usage_input_failure_and_interrupt_are_distinct(self):
        for args in ((), ("--file",), ("--file", self.path, "--execute")):
            with self.subTest(args=args):
                code, out, _ = run_cli("dispatch", *args)
                self.assertEqual((code, out), (2, ""))
        for path in (self.path, self.path.parent, "https://example.invalid/snapshot"):
            with self.subTest(path=path):
                code, out, _ = run_cli("dispatch", "--file", path)
                self.assertEqual((code, out), (1, ""))
        with patch("os.lstat", side_effect=KeyboardInterrupt):
            code, out, _ = run_cli("dispatch", "--file", self.path)
            self.assertEqual((code, out), (130, ""))
