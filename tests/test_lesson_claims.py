"""Owner-recorded lesson claims and retirement never become acceptance."""

import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import test_lessons as fixtures
from test_plan_local import run_cli

from project_controller import lessons, project_plan_save
from project_controller.git_change_inventory import LocalGit

_TEST = (b"raise RuntimeError('synthetic not executed')\nclass ScopeTests:\n"
         b"    def test_regression(self):\n        pass\n")


@unittest.skipUnless(fixtures.inventory.GIT, "Git is required for exact lesson evidence")
class LessonClaimTests(unittest.TestCase):
    def setUp(self):
        f = fixtures.LessonRegistryTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        f.repo.put("tests/test_scope.py", _TEST)
        f.card["fix_commit"] = f.repo.commit()
        f.call("init")
        f.call("add", *f.add_flags())
        self.pin = fixtures.sha(fixtures.canonical(f.card))
        self.project_pin = fixtures.sha(f.header.read_bytes())
        self.response_file = f.root / "review-response.json"
        self.review_file = f.state / "lesson-read-boundary.review.json"
        self.retired_file = f.state / "lesson-read-boundary.retired.json"

    def response(self, card=None, **changes):
        card = self.f.card if card is None else card
        return {"schema_version": 1, "kind": "lesson_review_response_v1", "id": card["id"],
                "project_sha256": self.project_pin, "card_sha256": fixtures.sha(fixtures.canonical(card)),
                "fix_commit": card["fix_commit"], "test_path": card["test_path"], "test_name": card["test_name"],
                "reviewer": "reviewer-b", "decision": "approve_for_manual_suggestion", "reason": "Separate observation.",
                **changes}

    def pinned(self, card=None):
        card = self.f.card if card is None else card
        return ("--id", card["id"], "--card-sha256", fixtures.sha(fixtures.canonical(card)))

    def review_args(self, card=None, response=None, *, data=None, raw_pin=None):
        raw = data if data is not None else fixtures.canonical(self.response(card) if response is None else response)
        self.response_file.write_bytes(raw)
        return (*self.pinned(card), "--response", str(self.response_file), "--response-sha256",
                raw_pin or fixtures.sha(raw), "--attest-review-source")

    def retire_args(self):
        return (*self.pinned(), "--reason", "Superseded by another observation.", "--confirm-retire")

    def status(self, expected, *, code=0, card=None):
        result = self.f.call("status", *self.pinned(card), code=code)
        self.assertEqual((result["status"], result["integrity"], result["freshness"],
                          result["reviewer_identity"], result["test_execution"]),
                         (expected, "confirmed" if code == 0 else "unconfirmed", "not_evaluated",
                          "declared_not_authenticated", "not_observed"))
        for name in ("card", "reviewer", "reason", "test_definition", "test_path", "test_name", "blobs"):
            self.assertNotIn(name, result)
        self.assertNotIn("reviewer-b", json.dumps(result))
        return result

    def test_valid_historical_definition_claim_and_retirement_are_immutable_metadata_only(self):
        f = self.f
        self.status("candidate")
        candidate, header = f.stored.read_bytes(), f.header.read_bytes()
        f.repo.put("tests/test_scope.py", b"not Python today")
        f.repo.commit()
        raw = json.dumps(self.response(), indent=2).encode()
        args = self.review_args(data=raw)
        with patch.object(LocalGit, "blob", autospec=True, side_effect=LocalGit.blob) as reads:
            report = f.call("review", *args)
        self.assertEqual(report["status"], "owner_recorded_review_claim")
        self.assertEqual(reads.call_count, 2)
        claim_bytes = self.review_file.read_bytes()
        claim = json.loads(claim_bytes)
        commit = f.card["fix_commit"]
        test_oid = f.repo.git("rev-parse", commit + ":tests/test_scope.py")
        self.assertEqual(claim, {"schema_version": 1, "kind": "lesson_review_claim_v1", "id": f.card["id"],
                                 "project_sha256": self.project_pin, "card_sha256": self.pin,
                                 "status": "owner_recorded_review_claim", "response_sha256": fixtures.sha(raw),
                                 "reviewer": "reviewer-b", "reason": "Separate observation.",
                                 "recorded_at": claim["recorded_at"], "fix_commit": commit,
                                 "fix_tree": f.repo.git("rev-parse", commit + "^{tree}"),
                                 "blobs": {"pkg/change.py": f.repo.git("rev-parse", commit + ":pkg/change.py"),
                                           "tests/test_scope.py": test_oid},
                                 "test_definition": {"path": f.card["test_path"], "name": f.card["test_name"],
                                                     "blob": test_oid, "line": 3}})
        when = datetime.fromisoformat(claim["recorded_at"])
        self.assertEqual(when.tzinfo, timezone.utc)
        self.assertEqual(claim_bytes, fixtures.canonical(claim))
        with patch.object(LocalGit, "blob", side_effect=AssertionError("status is not a new test check")):
            metadata = self.status("owner_recorded_review_claim")
        self.assertEqual(metadata["review_claim_sha256"], fixtures.sha(claim_bytes))
        reopened = f.process(f.flags("status", *self.pinned()))
        self.assertEqual((reopened.returncode, reopened.stderr), (0, b""))
        self.assertEqual(json.loads(reopened.stdout), metadata)
        self.assertEqual(f.call("show", "--id", f.card["id"])["status"], "candidate")
        f.call("review", *args, code=4)
        self.assertEqual(self.review_file.read_bytes(), claim_bytes)
        retired = f.call("retire", *self.retire_args())
        self.assertEqual(retired["status"], "retired")
        retirement_bytes = self.retired_file.read_bytes()
        record = json.loads(retirement_bytes)
        self.assertEqual(record, {"schema_version": 1, "kind": "lesson_retirement_v1", "id": f.card["id"],
                                  "project_sha256": self.project_pin, "card_sha256": self.pin, "status": "retired",
                                  "reason": "Superseded by another observation.", "recorded_at": record["recorded_at"]})
        self.assertEqual(self.status("retired")["retirement_sha256"], fixtures.sha(retirement_bytes))
        f.call("retire", *self.retire_args(), code=4)
        self.assertEqual(self.retired_file.read_bytes(), retirement_bytes)
        self.assertEqual(f.header.read_bytes(), header)
        self.assertEqual(f.stored.read_bytes(), candidate)
        self.assertEqual(self.response_file.read_bytes(), raw)
        self.assertEqual(f.call("show", "--id", f.card["id"])["card"], f.card)
        if os.name != "nt":
            self.assertEqual(self.review_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.retired_file.stat().st_mode & 0o777, 0o600)

    def test_retirement_before_review_is_final_and_claim_cannot_be_recorded(self):
        f = self.f
        f.call("retire", *self.retire_args())
        prior = self.retired_file.read_bytes()
        self.status("retired")
        f.call("review", *self.review_args(), code=4)
        self.assertFalse(self.review_file.exists())
        self.assertEqual(self.retired_file.read_bytes(), prior)
        self.status("retired")

    def test_response_requires_exact_pins_independent_declared_reviewer_and_strict_shape(self):
        f = self.f
        response = self.response()
        for key, wrong in (("schema_version", True), ("kind", "other"), ("id", "other"),
                           ("project_sha256", "0" * 64), ("card_sha256", "0" * 64), ("fix_commit", "1" * 40),
                           ("test_path", "tests/other.py"), ("test_name", "test_other"),
                           ("reviewer", f.card["proposer"].upper()), ("reviewer", "token"),
                           ("decision", "accepted"), ("reason", "password=fixture"), ("approval", {"yes": True})):
            with self.subTest(key=key):
                f.call("review", *self.review_args(response={**response, key: wrong}), code=4)
        for raw in (fixtures.canonical(response)[:-2] + b',"reviewer":"other"}\n', b" " * 4097, b"{}"):
            f.call("review", *self.review_args(data=raw), code=4)
        f.call("review", *self.review_args(raw_pin="0" * 64), code=4)
        for operation, args in (("status", self.pinned()), ("review", self.review_args()), ("retire", self.retire_args())):
            invalid = list(args)
            invalid[invalid.index("--card-sha256") + 1] = "0" * 64
            f.call(operation, *invalid, code=4)
        self.assertFalse(self.review_file.exists())
        self.assertFalse(self.retired_file.exists())
        self.status("candidate")

    def test_definition_must_be_named_unique_nonconditional_and_blob_bytes_must_match(self):
        f = self.f
        for index, content in enumerate((b"def test_other(): pass\n", b"class ScopeTests:\n    if True:\n        def test_regression(self): pass\n",
                                         b"class ScopeTests:\n    def test_regression(self): pass\n    def test_regression(self): pass\n",
                                         b"def malformed(:\n", b"#" * (64 * 1024 + 1))):
            with self.subTest(index=index):
                f.repo.put("tests/test_scope.py", content)
                candidate = {**f.card, "id": f"bad-{index}", "fix_commit": f.repo.commit()}
                f.call("add", *f.add_flags(candidate))
                f.call("review", *self.review_args(card=candidate), code=4)
                self.assertFalse((f.state / f"lesson-{candidate['id']}.review.json").exists())
        f.repo.put("tests/test_scope.py", _TEST)
        f.repo.git("add", "-A")
        f.repo.git("update-index", "--chmod=+x", "tests/test_scope.py")
        f.repo.git("commit", "-qm", "executable fixture")
        candidate = {**f.card, "id": "executable", "fix_commit": f.repo.git("rev-parse", "HEAD")}
        f.call("add", *f.add_flags(candidate))
        f.call("review", *self.review_args(card=candidate), code=4)
        with patch.object(LocalGit, "blob", return_value=b"def test_regression(): pass\n"):
            f.call("review", *self.review_args(), code=4)
        self.assertFalse(self.review_file.exists())

    def test_corrupt_sidecars_are_unconfirmed_valid_retirement_dominates_even_if_review_corrupt(self):
        f = self.f
        f.call("review", *self.review_args())
        original = self.review_file.read_bytes()
        claim = json.loads(original)
        for broken in ({**claim, "status": "accepted"}, {**claim, "reviewer": f.card["proposer"]},
                       {**claim, "response_sha256": "0" * 64},
                       {**claim, "fix_tree": "0" * 40}, {**claim, "fix_tree": None}, {**claim, "fix_tree": 123},
                       {key: value for key, value in claim.items() if key != "fix_tree"}, {**claim, "card_sha256": "0" * 64},
                       {**claim, "blobs": {}}, {**claim, "test_definition": {**claim["test_definition"], "line": True}}):
            data = fixtures.canonical(broken)
            self.review_file.write_bytes(data)
            self.status("unconfirmed", code=4)
            f.call("retire", *self.retire_args(), code=4)
            self.assertEqual(self.review_file.read_bytes(), data)
            self.assertFalse(self.retired_file.exists())
        self.review_file.write_bytes(original)
        f.call("retire", *self.retire_args())
        retirement = self.retired_file.read_bytes()
        self.review_file.write_bytes(b"corrupt")
        self.status("retired", code=4)
        self.assertEqual(self.retired_file.read_bytes(), retirement)
        self.review_file.write_bytes(original)
        self.retired_file.write_bytes(b"null")
        self.status("unconfirmed", code=4)
        f.call("review", *self.review_args(), code=4)
        f.call("retire", *self.retire_args(), code=4)
        self.assertEqual(self.retired_file.read_bytes(), b"null")

    def test_freshness_changes_during_review_do_not_publish_and_after_publish_report_uncertain(self):
        f = self.f
        write = project_plan_save._write_bytes
        for selected in (f.header, f.stored, self.response_file):
            args = self.review_args()
            def replace(fd, data, path=selected):
                write(fd, data)
                replacement = path.with_name("replacement.json")
                replacement.write_bytes(path.read_bytes())
                if os.name != "nt":
                    replacement.chmod(0o600)
                replacement.replace(path)
            with self.subTest(selected=selected.name), patch.object(project_plan_save, "_write_bytes", side_effect=replace):
                f.call("review", *args, code=4)
                self.assertFalse(self.review_file.exists())
        args = self.review_args()
        with patch.object(project_plan_save, "_write_bytes", side_effect=KeyboardInterrupt):
            self.assertEqual(run_cli(*f.flags("review", *args))[:2], (130, ""))
        self.assertFalse(self.review_file.exists())
        publish = project_plan_save._publish
        def interrupted(*values):
            publish(*values)
            raise KeyboardInterrupt
        with patch.object(project_plan_save, "_publish", side_effect=interrupted) as writes:
            report = f.call("review", *args, code=4)
            writes.assert_called_once()
        self.assertEqual(report["status"], "publication_unconfirmed")
        self.status("owner_recorded_review_claim")
        before = self.review_file.read_bytes()
        f.call("review", *args, code=4)
        self.assertEqual(self.review_file.read_bytes(), before)

    def test_concurrent_retirement_after_review_publish_can_leave_both_but_never_resurrect(self):
        f = self.f
        publish = project_plan_save.publish_plan_bytes
        def overlap(project, path, data, *, current, reopen):
            def retired_then_reopen():
                result = f.process(f.flags("retire", *self.retire_args()))
                self.assertEqual((result.returncode, result.stderr), (0, b""))
                return reopen()
            return publish(project, path, data, current=current, reopen=retired_then_reopen)
        with patch.object(lessons, "publish_plan_bytes", side_effect=overlap) as writes:
            report = f.call("review", *self.review_args(), code=4)
            writes.assert_called_once()
        self.assertEqual(report["status"], "publication_unconfirmed")
        self.assertTrue(self.review_file.exists() and self.retired_file.exists())
        self.status("retired")
        f.call("review", *self.review_args(), code=4)
        self.status("retired")

    def test_new_modes_require_explicit_pins_attestation_and_no_selection_before_io(self):
        f = self.f
        review = f.flags("review", *self.review_args())
        retire = f.flags("retire", *self.retire_args())
        for flags in (review[:-1], [*review, "--attest-review-source"], retire[:-1], [*retire, "--confirm-retire"],
                      f.flags("status", "--id", f.card["id"]), [*review, "--target", "PRIVATE-claim"],
                      [*retire, "--reason", "duplicate"], f.flags("status", *self.pinned(), "--card-sha256", self.pin)):
            with patch.object(LocalGit, "_check_root", side_effect=AssertionError("unexpected IO")):
                rc, out, err = run_cli(*flags)
            self.assertEqual((rc, out), (2, ""))
            self.assertNotIn("PRIVATE-claim", err)
        self.assertFalse(self.review_file.exists() or self.retired_file.exists())

    def test_final_sidecar_snapshot_cannot_validate_physically_replaced_inputs(self):
        f = self.f
        for stage, kind, fields in (
                ("before", "review", ("header", "card", "response")),
                ("before", "retire", ("header", "card")),
                ("after", "review", ("header", "card", "response")),
                ("after", "retire", ("header", "card")),
                ("after", "status", ("header", "card"))):
            for field in fields:
                with self.subTest(stage=stage, operation=kind, field=field):
                    card = {**f.card, "id": f"race-{stage}-{kind}-{field}"}
                    f.call("add", *f.add_flags(card))
                    cardfile = f.state / f"lesson-{card['id']}.json"
                    target = f.state / f"lesson-{card['id']}.{'review' if kind == 'review' else 'retired'}.json"
                    if kind == "status":
                        f.call("review", *self.review_args(card=card))
                        args = self.pinned(card)
                    elif kind == "review":
                        args = self.review_args(card=card)
                    else:
                        args = (*self.pinned(card), "--reason", "Retire this fixture.", "--confirm-retire")
                    selected = {"header": f.header, "card": cardfile, "response": self.response_file}[field]
                    observed = lessons._observe_sidecars
                    count = 0
                    changed = False
                    def swap(binding, candidate, operation=kind, phase=stage, leaf=target, selected_path=selected, read=observed):
                        nonlocal count, changed
                        result = read(binding, candidate)
                        count += 1
                        ready = (count == 2 if operation == "status" else leaf.exists() if phase == "after"
                                 else not leaf.exists() and any(f.state.glob(".pc-plan-*.tmp")))
                        if ready and not changed:
                            replacement = selected_path.with_name("replacement.json")
                            replacement.write_bytes(selected_path.read_bytes())
                            if os.name != "nt":
                                replacement.chmod(0o600)
                            replacement.replace(selected_path)
                            changed = True
                        return result
                    with patch.object(lessons, "_observe_sidecars", side_effect=swap):
                        report = f.call(kind, *args, code=4)
                    self.assertTrue(changed)
                    self.assertEqual(report["status"], "publication_unconfirmed" if stage == "after" and kind != "status" else "unconfirmed")
                    if kind != "status":
                        self.assertEqual(target.exists(), stage == "after")

    def test_actual_ancestor_marker_appearing_during_last_absence_cannot_confirm_status(self):
        f = self.f
        f.call("review", *self.review_args())
        original = os.lstat
        hits = 0
        marker = f.root / ".git"
        def changed(path, *args, **kwargs):
            nonlocal hits
            if str(path) == self.retired_file.name or str(path) == str(self.retired_file):
                hits += 1
                if hits == 2:
                    marker.mkdir()
            return original(path, *args, **kwargs)
        with patch.object(lessons.os, "lstat", side_effect=changed):
            self.status("unconfirmed", code=4)
        self.assertEqual(hits, 2)
        self.assertTrue(marker.exists())
        self.status("unconfirmed", code=4)
        marker.rmdir()
        self.status("owner_recorded_review_claim")

    def test_fixture_failure_diagnostics_preserve_possible_publication_and_errno(self):
        original = lessons._confirm_header
        def fail_after_publication(*args):
            if self.review_file.exists():
                raise PermissionError(13, "PRIVATE_RECEIPT_DETAIL")
            return original(*args)
        with (patch.object(lessons, "_confirm_header", fail_after_publication),
              self.assertRaises(AssertionError) as failure):
            self.f.call("review", *self.review_args())
        message = str(failure.exception)
        self.assertIn('"status":"publication_unconfirmed"', message)
        self.assertIn('"phase": "publication_outcome_unconfirmed"', message)
        self.assertIn('"type": "PermissionError"', message)
        self.assertIn('"errno": 13', message)
        self.assertNotIn("PRIVATE_RECEIPT_DETAIL", message)
        self.assertNotIn(str(self.f.root), message)
        self.assertTrue(self.review_file.exists())

    def test_posix_state_replacement_during_last_absence_cannot_confirm_status_or_publication(self):
        if os.name == "nt":
            return
        f = self.f
        parked = f.root / "parked-state"
        original = os.lstat
        def swapped_after_publish(path, *args, **kwargs):
            if str(path) == self.retired_file.name and kwargs.get("dir_fd") is not None and self.review_file.exists():
                f.state.rename(parked)
                f.state.mkdir(mode=0o700)
            return original(path, *args, **kwargs)
        try:
            with patch.object(lessons.os, "lstat", side_effect=swapped_after_publish):
                report = f.call("review", *self.review_args(), code=4)
            self.assertEqual(report["status"], "publication_unconfirmed", f.last_diagnostics)
            self.assertTrue((parked / self.review_file.name).exists())
            self.assertEqual(list(f.state.iterdir()), [])
            self.status("unconfirmed", code=4)
        finally:
            if parked.exists():
                f.state.rmdir()
                parked.rename(f.state)
        hits = 0
        def swapped_status(path, *args, **kwargs):
            nonlocal hits
            if str(path) == self.retired_file.name and kwargs.get("dir_fd") is not None:
                hits += 1
                if hits == 2:
                    f.state.rename(parked)
                    f.state.mkdir(mode=0o700)
            return original(path, *args, **kwargs)
        try:
            with patch.object(lessons.os, "lstat", side_effect=swapped_status):
                self.status("unconfirmed", code=4)
            self.assertEqual(hits, 2)
            self.assertEqual(list(f.state.iterdir()), [])
        finally:
            if parked.exists():
                f.state.rmdir()
                parked.rename(f.state)
        self.status("owner_recorded_review_claim")
