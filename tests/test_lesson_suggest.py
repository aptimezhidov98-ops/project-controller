"""Bounded explicit local lesson selection, never an authenticated approval."""

import json
import os
import shutil
import unittest
from unittest.mock import patch

import test_lesson_claims as claims
import test_lessons as fixtures
from lesson_diagnostics_fixture import lesson_cli
from test_plan_local import run_cli

from project_controller import lesson_selector, lessons
from project_controller.git_change_inventory import LocalGit


@unittest.skipUnless(fixtures.inventory.GIT, "Git is required for exact target observation")
class LessonSuggestTests(unittest.TestCase):
    def setUp(self):
        c = claims.LessonClaimTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.c, self.f = c, c.f
        for path in ("pkg/nested/unit.py", "pkg2/unit.py", "other/item.py"):
            self.f.repo.put(path, b"pass\n")
        self.revision = self.f.repo.commit()

    def reviewed(self, card_id, *, topic="local-io", subject=None, scope=None, **extra):
        card = {**self.f.card, "id": card_id, "topic": topic, "subject": subject or card_id,
                "fix_commit": self.revision, "scope": scope or ["pkg/change.py"], **extra}
        self.f.call("add", *self.f.add_flags(card))
        self.f.call("review", *self.c.review_args(card=card))
        return card

    def clone_reviewed(self, original, card_id, **extra):
        # Independent synthetic canonical fixtures for cap/ranking tests; no extra Git executions.
        card = {**original, "id": card_id, "subject": card_id, **extra}
        pin = fixtures.sha(fixtures.canonical(card))
        wrapper = {"schema_version": 1, "kind": "lesson_candidate_v1", "status": "candidate",
                   "project_sha256": self.c.project_pin, "card_sha256": pin, "card": card}
        receipt = json.loads((self.f.state / f"lesson-{original['id']}.review.json").read_bytes())
        receipt.update(id=card_id, card_sha256=pin)
        for name, value in ((f"lesson-{card_id}.json", wrapper), (f"lesson-{card_id}.review.json", receipt)):
            path = self.f.state / name
            path.write_bytes(fixtures.canonical(value))
            if os.name != "nt":
                path.chmod(0o600)
        return card

    def clone_pending(self, original, card_id):
        card = self.clone_reviewed(original, card_id)
        # Construct a never-reviewed synthetic candidate in the temporary fixture.
        (self.f.state / f"lesson-{card_id}.review.json").unlink()
        return card

    def flags(self, revision=None, *, topic=None, path=None, include=False):
        flags = self.f.flags("suggest", "--revision", revision or self.revision)
        if topic is not None:
            flags += ["--topic", topic]
        if path is not None:
            flags += ["--path", path]
        if include:
            flags.append("--include-text")
        return flags

    def report(self, *, code=0, flags=None, **options):
        command = flags if flags is not None else self.flags(**options)
        rc, out, err, diagnostics = lesson_cli(*command)
        self.assertEqual((rc, err), (code, ""), out + diagnostics)
        self.assertLessEqual(len(out.replace("\n", "\r\n").encode("utf-8")), 4096)
        data = json.loads(out)
        self.assertEqual((data["kind"], data["operation"], data["evidence"], data["authority"], data["acceptance"],
                          data["authorization"], data["reviewer_identity"], data["test_execution"]),
                         ("lesson_registry_v1", "suggest", "unverified", "not_evaluated", "not_evaluated",
                          "not_evaluated", "declared_not_authenticated", "not_observed"))
        self.assertNotIn(str(self.f.root), out)
        self.assertNotIn(str(self.f.repo.root), out)
        self.assertNotIn("reviewer-b", out)
        self.assertNotIn("ScopeTests.test_regression", out)
        self.assertNotIn("Separate observation.", out)
        return data

    def ids(self, result):
        return [item["id"] for item in result["suggestions"]]

    def test_explicit_revision_or_ranking_exact_casefold_component_path_and_metadata(self):
        base = self.f.card
        self.f.call("review", *self.c.review_args())
        exact = self.reviewed("a-path", topic="other")
        self.reviewed("z-path", topic="other")
        topic = self.reviewed("b-topic", topic="LOCAL-IO", scope=["other/item.py"])
        self.reviewed("nonmatch", topic="local-iox", scope=["pkg2/unit.py"])
        result = self.report(topic="LOCAL-IO", path="pkg/change.py")
        self.assertEqual(self.ids(result), [base["id"], exact["id"], "z-path"])
        self.assertEqual([item["match"] for item in result["suggestions"]], ["both", "exact_path", "exact_path"])
        self.assertEqual(result["counts"]["omitted_suggestions"], 1)
        self.assertEqual((result["revision"], result["tree"]),
                         (self.revision, self.f.repo.git("rev-parse", self.revision + "^{tree}")))
        self.assertEqual(result["suggestions"][0]["card_sha256"], fixtures.sha(fixtures.canonical(base)))
        self.assertEqual(result["suggestions"][0]["review_claim_sha256"], fixtures.sha(self.c.review_file.read_bytes()))
        self.assertEqual(result["suggestions"][0]["scope_evidence"], "same_verified_blobs")
        prefix = self.report(topic="local-io", path="pkg/")
        self.assertEqual(self.ids(prefix), self.ids(result))
        self.assertEqual([item["match"] for item in prefix["suggestions"]], ["both", "directory_prefix", "directory_prefix"])
        self.assertEqual(self.ids(self.report(topic="Local-IO")), [topic["id"], base["id"]])
        self.assertEqual(self.ids(self.report(path="pkg2/")), ["nonmatch"])
        self.assertEqual(self.ids(self.report(path="tests/test_scope.py")), [])  # evidence path is not scope
        self.assertEqual(self.ids(self.report()), ["a-path", "b-topic", "nonmatch"])
        for value in ("pkg/change.py", base["condition"], base["action"], base["before"], base["proposer"]):
            self.assertNotIn(value, json.dumps(result, ensure_ascii=False))
        actual = self.f.process(self.flags(topic="LOCAL-IO", path="pkg/change.py"))
        self.assertEqual((actual.returncode, actual.stderr), (0, b""))
        self.assertEqual(json.loads(actual.stdout), result)

    def test_conflicts_are_project_wide_even_nonmatching_or_stale_and_retirement_excludes_claim(self):
        a = self.reviewed("a-current", subject="same-rule")
        b = self.reviewed("b-stale", topic="other", subject="SAME-RULE", scope=["other/item.py"])
        c = self.reviewed("c-independent", subject="different-rule")
        self.f.repo.put("other/item.py", b"changed\n")
        target = self.f.repo.commit()
        result = self.report(revision=target, topic="local-io", path="pkg/change.py", code=4)
        self.assertEqual(self.ids(result), [c["id"]])
        self.assertEqual((result["counts"]["conflict_subjects"], result["counts"]["conflict_claims"]), (1, 2))
        self.f.call("retire", *self.c.pinned(b), "--reason", "Retire a conflicting claim.", "--confirm-retire")
        result = self.report(revision=target, topic="local-io", path="pkg/change.py")
        self.assertEqual(self.ids(result), [a["id"], c["id"]])
        self.assertEqual(result["counts"]["conflict_subjects"], 0)

    def test_historical_tree_ignores_dirty_head_and_known_changed_deleted_or_mode_changed_scope_is_stale(self):
        self.reviewed("a-scope", scope=["pkg/change.py"])
        self.reviewed("b-scope", scope=["pkg/nested/unit.py"])
        self.reviewed("c-scope", scope=["other/item.py"])
        self.f.repo.put("pkg/change.py", b"new content\n")
        (self.f.repo.root / "pkg/nested/unit.py").unlink()
        self.f.repo.git("add", "-A")
        self.f.repo.git("update-index", "--chmod=+x", "other/item.py")
        self.f.repo.git("commit", "-qm", "changed fixture")
        changed = self.f.repo.git("rev-parse", "HEAD")
        before = self.f.repo.git("status", "--porcelain")
        self.assertEqual(self.ids(self.report()), ["a-scope", "b-scope", "c-scope"])
        changed_result = self.report(revision=changed)
        self.assertEqual(self.ids(changed_result), [])
        self.assertEqual(changed_result["counts"]["stale"], 3)
        self.f.repo.put("tests/test_scope.py", b"dirty invalid source")
        dirty = self.f.repo.git("status", "--porcelain")
        self.assertEqual(self.ids(self.report()), ["a-scope", "b-scope", "c-scope"])
        self.assertEqual(self.f.repo.git("status", "--porcelain"), dirty)
        self.assertNotEqual(before, dirty)
        result = self.report(revision="1" * 40, code=4)
        self.assertEqual(result["suggestions"], [])

    def test_default_no_prose_include_text_never_cuts_four_field_card_and_counts_omissions(self):
        value = {"condition": "c" * 240, "action": "a" * 240, "exception": "e" * 120, "invalidate_on": "i" * 240}
        card = self.reviewed("a-text", **value)
        self.clone_reviewed(card, "b-text")
        self.clone_reviewed(card, "c-text")
        default = self.report()
        self.assertEqual(self.ids(default), ["a-text", "b-text", "c-text"])
        self.assertTrue(all("text" not in item for item in default["suggestions"]))
        shown = self.report(include=True)
        self.assertEqual(self.ids(shown), ["a-text"])
        self.assertEqual(shown["suggestions"][0]["text"], value)
        self.assertEqual(shown["counts"]["omitted_suggestions"], 2)
        unicode_card = self.clone_reviewed(card, "unicode-text", topic="unicode",
                                           condition="я" * 240, action="😀" * 240, exception="у" * 120,
                                           invalidate_on="ы" * 240)
        bounded = self.report(topic="unicode", include=True)
        for item in bounded["suggestions"]:
            self.assertEqual(item["text"], {key: unicode_card[key] for key in value})

    def test_work_cap_and_structural_caps_are_distinct_and_never_read_unknown_entries(self):
        original = self.reviewed("a-first")
        for i in range(13):
            self.clone_reviewed(original, f"case-{i:02}")
        result = self.report(code=4)
        self.assertEqual((result["counts"]["checked"], result["counts"]["omitted_checks"]), (12, 2))
        self.assertEqual(len(result["suggestions"]), 3)
        for i in range(64):
            self.clone_reviewed(original, f"extra-{i:02}")
        self.assertEqual(self.report(code=4)["suggestions"], [])
        for path in self.f.state.glob("lesson-extra-*.json"):
            path.unlink()
        for i in range(257):
            (self.f.state / f"unrelated-{i:03}.txt").write_bytes(b"not a lesson")
        self.assertEqual(self.report(code=4)["suggestions"], [])

    def test_capacity_warning_only_at_exact_confirmed_card_limit_even_without_matches(self):
        original = self.reviewed("a-reviewed")
        retired = self.clone_reviewed(original, "retired-card")
        self.f.call("retire", *self.c.pinned(retired), "--reason", "Superseded.", "--confirm-retire")
        for i in range(60):
            self.clone_pending(original, f"pending-{i:02}")
        # One original fixture candidate + one reviewed + one retired + 60 pending.
        below = self.report(topic="no-match")
        self.assertEqual((below["status"], below["integrity"], below["issue"], below["suggestions"]),
                         ("observed", "confirmed", None, []))
        self.assertEqual(tuple(below["counts"][key] for key in ("candidates", "reviewed", "retired", "pending", "matched")),
                         (63, 1, 1, 61, 0))
        self.assertNotIn("capacity_warning", below)
        at = {**original, "id": "at-limit", "subject": "at-limit"}
        added = self.f.call("add", *self.f.add_flags(at))
        self.assertNotIn("capacity_warning", added)
        with self.subTest(candidates=64):
            result = self.report(topic="no-match")
            self.assertEqual((result["status"], result["integrity"], result["issue"], result["suggestions"]),
                             ("observed", "confirmed", None, []))
            self.assertEqual(tuple(result["counts"][key] for key in ("candidates", "reviewed", "retired", "pending", "matched")),
                             (64, 1, 1, 62, 0))
            self.assertEqual(result.get("capacity_warning"), {"scope": "suggest_cards", "status": "limit_reached", "limit": 64})
            fresh = self.f.process(self.flags(topic="no-match"))
            self.assertEqual((fresh.returncode, fresh.stderr), (0, b""))
            self.assertEqual(json.loads(fresh.stdout), result)
        # This is not a storage/write cap: a 65th candidate can still be added,
        # inspected individually, and not selected by the bounded suggest command.
        over = {**original, "id": "over-limit", "subject": "over-limit"}
        added = self.f.call("add", *self.f.add_flags(over))
        self.assertEqual(added["status"], "candidate")
        self.assertNotIn("capacity_warning", added)
        status = self.f.call("status", *self.c.pinned(over))
        self.assertEqual(status["status"], "candidate")
        self.assertNotIn("capacity_warning", status)
        shown = self.f.call("show", "--id", over["id"])
        self.assertEqual(shown["card"], over)
        self.assertNotIn("capacity_warning", shown)
        before = {p.name: p.read_bytes() for p in self.f.state.iterdir()}
        failed = self.report(topic="no-match", code=4)
        self.assertEqual((failed["status"], failed["integrity"], failed["issue"], failed["counts"], failed["suggestions"]),
                         ("unconfirmed", "unconfirmed", "candidate_cap", None, []))
        self.assertNotIn("capacity_warning", failed)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.f.state.iterdir()})

    def test_exact_capacity_warning_coexists_with_conflict_and_evidence_cap_and_output_bounds(self):
        text = {"condition": "c" * 240, "action": "a" * 240, "exception": "e" * 120, "invalidate_on": "i" * 240}
        original = self.reviewed("a-first", **text)
        conflict = self.clone_reviewed(original, "b-conflict", subject=original["subject"])
        for i in range(13):
            self.clone_reviewed(original, f"case-{i:02}")
        self.clone_reviewed(original, "unicode-case", topic="unicode", condition="я" * 240, action="😀" * 240,
                            exception="у" * 120, invalidate_on="ы" * 240)
        for i in range(47):
            self.clone_pending(original, f"pending-{i:02}")
        warning = {"scope": "suggest_cards", "status": "limit_reached", "limit": 64}
        result = self.report(code=4)
        self.assertEqual((result["status"], result["integrity"], result["issue"]), ("incomplete", "confirmed", "conflict_and_evidence_cap"))
        self.assertEqual(tuple(result["counts"][key] for key in ("candidates", "conflict_subjects", "conflict_claims", "checked", "omitted_checks")),
                         (64, 1, 2, 12, 2))
        self.assertEqual(self.ids(result), ["case-00", "case-01", "case-02"])
        self.assertTrue(all("text" not in item for item in result["suggestions"]))
        with self.subTest(issue="conflict_and_evidence_cap"):
            self.assertEqual(result.get("capacity_warning"), warning)
        shown = self.report(topic="local-io", include=True, code=4)
        self.assertEqual(self.ids(shown), ["case-00"])
        self.assertEqual(shown["suggestions"][0]["text"], text)
        self.assertEqual(shown["counts"]["omitted_suggestions"], 11)
        self.assertLessEqual(sum(len(value) for item in shown["suggestions"] for value in item["text"].values()), 1500)
        with self.subTest(issue="text_limit"):
            self.assertEqual(shown.get("capacity_warning"), warning)
        bounded = self.report(topic="unicode", include=True, code=4)
        self.assertEqual(bounded["issue"], "conflicting_subjects")
        self.assertEqual((bounded["counts"]["eligible"], bounded["counts"]["omitted_suggestions"], bounded["suggestions"]), (1, 1, []))
        with self.subTest(issue="conflict_only_with_byte_limit"):
            self.assertEqual(bounded.get("capacity_warning"), warning)
        self.f.call("retire", *self.c.pinned(conflict), "--reason", "Superseded.", "--confirm-retire")
        capped = self.report(code=4)
        self.assertEqual((capped["issue"], capped["counts"]["candidates"], capped["counts"]["conflict_subjects"]),
                         ("evidence_cap", 64, 0))
        self.assertEqual(self.ids(capped), ["a-first", "case-00", "case-01"])
        with self.subTest(issue="evidence_cap_only"):
            self.assertEqual(capped.get("capacity_warning"), warning)

    def test_exact_card_count_with_invalid_member_or_changed_listing_never_warns(self):
        original = self.reviewed("a-first")
        for i in range(62):
            self.clone_pending(original, f"pending-{i:02}")
        confirmed = self.report()
        self.assertEqual((confirmed["counts"]["candidates"], self.ids(confirmed)), (64, ["a-first"]))
        member = self.f.state / "lesson-a-first.review.json"
        prior = member.read_bytes()
        member.write_bytes(b"not a review")
        try:
            failed = self.report(code=4)
            self.assertEqual((failed["status"], failed["integrity"], failed["counts"], failed["suggestions"]),
                             ("unconfirmed", "unconfirmed", None, []))
            self.assertNotIn("capacity_warning", failed)
        finally:
            member.write_bytes(prior)
        confirm = lesson_selector._confirm_scan
        ordinary = self.f.state / "new-note.txt"

        def changed(*args):
            ordinary.write_bytes(b"ordinary new note while reading")
            return confirm(*args)

        with patch.object(lesson_selector, "_confirm_scan", side_effect=changed) as traced:
            failed = self.report(code=4)
        traced.assert_called_once()
        self.assertEqual((failed["issue"], failed["integrity"], failed["counts"], failed["suggestions"]),
                         ("registry_changed", "unconfirmed", None, []))
        self.assertNotIn("capacity_warning", failed)

    def test_orphan_corrupt_pending_and_unconfirmed_evidence_never_return_partial_suggestions(self):
        a = self.reviewed("a-good")
        self.reviewed("b-good")
        unknown = self.f.state / "ordinary.txt"
        unknown.write_text("PRIVATE-unknown", encoding="utf-8")
        self.assertEqual(self.ids(self.report()), ["a-good", "b-good"])
        for name in ("lesson-orphan.review.json", "lesson-BAD.json", "lesson-invalid.bak", ".pc-plan-pending.tmp"):
            path = self.f.state / name
            path.write_bytes(b"not a lesson")
            with self.subTest(name=name):
                self.assertEqual(self.report(code=4)["suggestions"], [])
            path.unlink()
        sidecar = self.f.state / "lesson-a-good.review.json"
        original = sidecar.read_bytes()
        altered = json.loads(original)
        altered["fix_tree"] = "1" * 40
        sidecar.write_bytes(fixtures.canonical(altered))
        self.assertEqual(self.report(code=4)["suggestions"], [])
        sidecar.write_bytes(original)
        with patch.object(LocalGit, "blob", return_value=b"wrong bytes"):
            self.assertEqual(self.report(code=4)["suggestions"], [])
        self.f.call("retire", *self.c.pinned(a), "--reason", "No longer used.", "--confirm-retire")
        self.assertEqual(self.ids(self.report()), ["b-good"])
        sidecar.write_bytes(b"corrupt")
        self.assertEqual(self.report(code=4)["suggestions"], [])

    def test_last_sidecar_snapshot_replacement_or_new_entry_is_unconfirmed_no_partial(self):
        card = self.reviewed("a-good")
        old = lessons._observe_sidecars
        # Original fixture candidate and one reviewed card; select after its second snapshot.
        for name in ("lesson-project.json", f"lesson-{card['id']}.json", f"lesson-{card['id']}.review.json", "new-entry.txt"):
            target = self.f.state / name
            count = 0
            changed = False
            def replaced(binding, candidate, target=target):
                nonlocal count, changed
                result = old(binding, candidate)
                if candidate.card["id"] == card["id"]:
                    count += 1
                    if count == 2:
                        if target.exists():
                            temp = target.with_name("replacement.json")
                            temp.write_bytes(target.read_bytes())
                            if os.name != "nt":
                                temp.chmod(0o600)
                            temp.replace(target)
                        else:
                            target.write_text("new entry", encoding="utf-8")
                        changed = True
                return result
            with self.subTest(name=name), patch.object(lessons, "_observe_sidecars", side_effect=replaced):
                self.assertEqual(self.report(code=4)["suggestions"], [])
            self.assertTrue(changed)
            if name == "new-entry.txt":
                target.unlink()

    def test_header_and_git_identity_changed_during_final_member_confirmation(self):
        self.reviewed("a-good")
        self.assertEqual(self.ids(self.report()), ["a-good"])
        original = lesson_selector._confirm_members
        header = self.f.header
        header_data = header.read_bytes()
        for target in (header, self.f.repo.root, self.f.repo.root / ".git"):
            directory = target.is_dir()
            parked = target.with_name(target.name + "-parked")

            def changed(binding, records, target=target, directory=directory, parked=parked):
                if directory:
                    target.rename(parked)
                    shutil.copytree(parked, target)
                else:
                    target.write_bytes(b"corrupt header\n")
                return original(binding, records)

            with self.subTest(target=target.name):
                try:
                    with patch.object(lesson_selector, "_confirm_members", side_effect=changed) as traced:
                        result = self.report(code=4)
                    traced.assert_called_once()
                    self.assertEqual((result["status"], result["integrity"], result["counts"], result["suggestions"]),
                                     ("unconfirmed", "unconfirmed", None, []))
                finally:
                    if directory and parked.exists():
                        if target.exists():
                            target.rename(self.f.root / ("replacement-root" if target == self.f.repo.root else "replacement-admin"))
                        parked.rename(target)
                    elif not directory:
                        header.write_bytes(header_data)

    def test_malformed_args_fail_before_binding_and_never_echo_values(self):
        normal = self.flags()
        for command in (self.flags(revision="HEAD"), [*normal, "--revision", self.revision],
                        [*normal, "--path", "../PRIVATE.py"], [*normal, "--path", "pkg"],
                        [*normal, "--path", "pkg//"], [*normal, "--topic", "token"],
                        [*normal, "--topic", "x", "--topic", "y"], [*normal, "--include-text", "--include-text"],
                        [*normal, "--dispatch", "PRIVATE-value"]):
            with patch.object(LocalGit, "_check_root", side_effect=AssertionError("unexpected IO")):
                rc, out, err = run_cli(*command)
            self.assertEqual((rc, out), (2, ""))
            self.assertNotIn("PRIVATE", err)
