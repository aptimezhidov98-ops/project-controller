"""The opt-in risk selection shares exact local inventory and does not change mandatory conclusions."""

import json
import threading
import unittest
from unittest.mock import patch

import test_diff_assessment as assessment
import test_diff_coverage as inventory
import test_diff_indirect_imports as indirect
import test_gate_local as gate
from test_plan_local import run_cli
from test_quality_python import FILE

from project_controller import diff_coverage
from project_controller.advisory_syntax import AdvisorySyntax
from project_controller.git_change_inventory import LocalChangeSet, LocalGit

FLAGS = ("--compare-complexity", "--compare-duplicates", "--compare-tests",
         "--compare-module-calls", "--compare-default-calls")
BLOCKS = ("complexity", "duplication", "test_comparison", "module_calls", "default_calls")


@unittest.skipUnless(inventory.GIT, "Git is required for pinned risk review")
class RiskReviewCLI(inventory.LazyDiffRepository, unittest.TestCase):
    def invoke(self, base, result, *flags, code=0, repo=None):
        root = (repo or self.repo).root
        rc, output, error = run_cli("diff-coverage", "--repository", root, "--base", base, "--result", result, *flags)
        self.assertEqual((rc, error), (code, ""), output)
        self.assertNotIn(str(root), output)
        return json.loads(output)

    def without_advice(self, document):
        return {key: value for key, value in document.items() if key not in (*BLOCKS, "risk_review")}

    def test_docs_non_python_empty_and_bounded_manual_scope_need_no_optional_reads(self):
        self.repo.put("notes.txt", b"base")
        base = self.repo.commit()
        for index in range(24):
            self.repo.put(f"docs/{index:02d}-" + "x" * 170 + ".md", b"description")
        for path in ("app.pyw", "config.json", "secret/config.json"):
            self.repo.put(path, b"data")
        result = self.repo.commit()
        with (patch.object(LocalChangeSet, "read", wraps=LocalChangeSet.read) as read,
              patch.object(LocalGit, "blob", side_effect=AssertionError("unexpected source read")),
              patch.object(diff_coverage, "advisory_blocks", side_effect=AssertionError("unexpected advisory"))):
            observed = self.invoke(base, result, "--risk-review")
            self.assertEqual(read.call_count, 1)
            empty = self.invoke(result, result, "--risk-review")
        risk = observed.pop("risk_review")
        self.assertEqual(observed, self.invoke(base, result))
        self.assertEqual(risk["kind"], "risk_review_v1")
        self.assertEqual((risk["scope"], risk["authority"]), ("exact_changed_paths", "not_evaluated"))
        self.assertEqual(risk["change_count"], 27)
        self.assertIsNone(risk["optional_work"])
        self.assertEqual({row["selection"] for row in risk["checks"].values()}, {"not_applicable"})
        other = risk["manual"]["non_python"]
        self.assertEqual((other["status"], other["candidate_count"]), ("not_analyzed", 27))
        self.assertEqual(len(other["paths"]) + other["omitted"], 27)
        self.assertLessEqual(len(other["paths"]), 8)
        self.assertLessEqual(len(json.dumps(other["paths"], ensure_ascii=True)), 1026)
        self.assertNotIn("secret/config.json", json.dumps(risk))
        self.assertEqual(empty["risk_review"]["change_count"], 0)
        self.assertEqual(empty["risk_review"]["manual"], {})
        self.assertIsNone(empty["risk_review"]["optional_work"])

    def test_tests_only_detects_lexical_loss_but_unchanged_name_and_added_test_are_not_coverage(self):
        test = "tests/test_work.py"
        self.repo.put(test, b"def test_kept(): assert 1 == 1\n")
        self.repo.put("tests/conftest.py", b"def helper(): return 1\n")
        self.repo.put("pkg/test_nonstandard.py", b"def test_outside(): assert True\n")
        base = self.repo.commit()
        self.repo.put(test, b"def test_kept(): pass\n")
        self.repo.put("tests/conftest.py", b"def helper(): return 2\n")
        self.repo.put("pkg/test_nonstandard.py", b"pass\n")
        self.repo.put("tests/test_added.py", b"def test_extra(): pass\n")
        result = self.repo.commit()
        report = self.invoke(base, result, "--risk-review")
        risk = report.pop("risk_review")
        self.assertEqual(report, self.invoke(base, result, "--compare-tests"))
        self.assertEqual(report["test_comparison"]["removed"], [])
        self.assertEqual(risk["checks"]["test_comparison"]["status"], "measured")
        self.assertEqual(risk["checks"]["test_comparison"]["paths"], [test])
        self.assertEqual(risk["test_limit"], "lexically_removed_conventional_names_only_no_test_quality_or_coverage")
        self.assertEqual(risk["manual"]["tests"]["candidate_count"], 4)
        self.assertEqual(risk["manual"]["tests"]["next_step"], "review_test_behavior_and_run_trusted_tests")
        self.assertTrue(all(risk["checks"][key]["selection"] == "deferred" for key in BLOCKS if key != "test_comparison"))
        (self.repo.root / test).unlink()
        deletion = self.invoke(result, self.repo.commit(), "--risk-review")
        self.assertEqual(deletion["test_comparison"]["removed"], [{"file": test, "function": "test_kept", "line": 1}])
        self.assertIn(test, deletion["risk_review"]["manual"]["deleted_python"]["paths"])

    def test_mixed_paths_select_existing_advisers_once_and_label_their_real_scope(self):
        self.repo.put(FILE, b"def old(x): return x\n")
        self.repo.put("pkg/gone.py", b"def removed(): return 1\n")
        self.repo.put("tests/test_work.py", b"def test_old(): assert True\n")
        self.repo.put("tests/conftest.py", b"def fixture(): return 1\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"def new(x=f()):\n    if x: return 1\n    return 0\nf()\n")
        (self.repo.root / "pkg/gone.py").unlink()
        self.repo.put("tests/test_work.py", b"def test_other(): pass\n")
        self.repo.put("tests/conftest.py", b"def fixture(): return 2\n")
        self.repo.put("tests/test_added.py", b"def test_new(): pass\n")
        self.repo.put("config.json", b"{}")
        result = self.repo.commit()
        self.repo.put(FILE, b"uncommitted source must not be used")
        status = self.repo.git("status", "--porcelain")
        with (patch.object(LocalChangeSet, "read", wraps=LocalChangeSet.read) as inv,
              patch.object(diff_coverage, "advisory_blocks", wraps=diff_coverage.advisory_blocks) as advice):
            report = self.invoke(base, result, "--risk-review")
        self.assertEqual((inv.call_count, advice.call_count), (1, 1))
        risk = report.pop("risk_review")
        self.assertEqual(report, self.invoke(base, result, *FLAGS))
        self.assertEqual(self.repo.git("status", "--porcelain"), status)
        self.assertEqual(risk["change_count"], 6)
        all_python = sorted([FILE, "pkg/gone.py", "tests/test_work.py", "tests/conftest.py", "tests/test_added.py"])
        for key in ("complexity", "duplication"):
            self.assertEqual(risk["checks"][key]["paths"], all_python)
        for key in ("module_calls", "default_calls"):
            self.assertEqual(risk["checks"][key]["paths"], [p for p in all_python if p != "pkg/gone.py"])
        self.assertEqual(risk["checks"]["test_comparison"]["paths"], ["tests/test_work.py"])
        self.assertEqual({row["selection"] for row in risk["checks"].values()}, {"selected"})
        self.assertEqual(risk["manual"]["deleted_python"]["paths"], ["pkg/gone.py"])
        self.assertIn("pkg/gone.py", risk["manual"]["python_contracts"]["paths"])
        self.assertEqual(risk["manual"]["non_python"]["paths"], ["config.json"])
        self.assertGreater(risk["optional_work"]["blob_reads"], risk["optional_work"]["parser_runs"])
        self.assertGreater(risk["optional_work"]["hits"], 0)
        self.assertEqual(risk["optional_work"]["identity_mismatches"], 0)
        self.assertEqual(report["test_comparison"]["removed"][0]["function"], "test_old")
        self.assertTrue(report["module_calls"]["added"] and report["default_calls"]["added"])

    def test_required_verdicts_and_optional_reader_failure_preserve_entire_mandatory_report(self):
        for status, expected_code in (("blocked", 3), ("recheck", 4), ("verified_for_scope", 0)):
            with self.subTest(status=status):
                self.assert_required_verdict(status, expected_code)

    def assert_required_verdict(self, status, code):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        result = fixture.change_two(second=gate.FORBIDDEN if status == "blocked" else gate.CLEAR)
        if status == "blocked":
            pins = fixture.pin(fixture.evidence(result, assessment.SECOND, gate.FORBIDDEN, approved=False))
        else:
            evidence = [fixture.evidence(result, FILE, gate.CLEAR)]
            if status == "verified_for_scope":
                evidence.append(fixture.evidence(result, assessment.SECOND, gate.CLEAR))
            pins = fixture.pin(*evidence)
        args = (fixture.base, result, *pins, "--assess-change")
        plain = self.invoke(*args, code=code, repo=fixture.repo)
        report = self.invoke(*args, "--risk-review", code=code, repo=fixture.repo)
        self.assertEqual(self.without_advice(report), plain)
        self.assertEqual(plain["assessment"]["status"], status)
        self.assertEqual((plain["acceptance"], plain["authorization"]), ("not_evaluated", "not_evaluated"))
        self.assertEqual(bool(plain["assessment"]["repair_draft"]), status == "blocked")
        read = AdvisorySyntax.read
        failures = 0

        def fail_read(instance, *args, **kwargs):
            nonlocal failures
            failures += 1
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                return read(instance, *args, **kwargs)

        with patch.object(AdvisorySyntax, "read", new=fail_read):
            failed = self.invoke(*args, "--risk-review", code=code, repo=fixture.repo)
        self.assertGreater(failures, 0)
        self.assertEqual(self.without_advice(failed), plain)
        self.assertEqual(failed["risk_review"]["checks"]["complexity"]["status"], "partial")
        self.assertEqual(failed["risk_review"]["checks"]["module_calls"]["status"], "partial")
        self.assertEqual(failed["risk_review"]["optional_work"]["parser_runs"], 0)

    def test_stale_evidence_non_python_unsupported_and_unparseable_paths_stay_visible(self):
        fixture = assessment.DiffAssessmentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.repo.put("pkg/mode.py", b"pass\n")
        fixture.base = fixture.repo.commit()
        result = fixture.change_two()
        pins = fixture.pin(*(fixture.evidence(result, path, gate.CLEAR) for path in (FILE, assessment.SECOND)))
        fixture.repo.put("pkg/bad.py", b"def bad(:\n")
        fixture.repo.put("config.json", b"{}")
        fixture.repo.git("add", "-A")
        fixture.repo.git("update-index", "--chmod=+x", "pkg/mode.py")
        fixture.repo.git("commit", "--no-gpg-sign", "-qm", "next result")
        newer = fixture.repo.git("rev-parse", "HEAD")
        plain = self.invoke(fixture.base, newer, *pins, "--assess-change", code=4, repo=fixture.repo)
        report = self.invoke(fixture.base, newer, *pins, "--assess-change", "--risk-review", code=4, repo=fixture.repo)
        self.assertEqual(self.without_advice(report), plain)
        risk = report["risk_review"]
        self.assertEqual(risk["checks"]["complexity"]["status"], "partial")
        self.assertIn("pkg/mode.py", risk["manual"]["unsupported_python"]["paths"])
        self.assertIn("config.json", risk["manual"]["non_python"]["paths"])
        self.assertEqual(risk["manual"]["unverified_required"]["candidate_count"], len(plain["changes"]))

    def test_mismatched_optional_blob_is_not_returned_as_pinned_advice(self):
        self.repo.put(FILE, b"def f(): return 1\n")
        base = self.repo.commit()
        self.repo.put(FILE, b"def f(): return 2\n")
        result = self.repo.commit()
        original = LocalGit.blob
        calls = 0

        def altered(repo, oid, limit):
            nonlocal calls
            calls += 1
            data = original(repo, oid, limit)
            return data + b"# changed bytes\n" if calls == 1 else data

        with patch.object(LocalGit, "blob", new=altered):
            report = self.invoke(base, result, "--risk-review")
        risk = report.pop("risk_review")
        self.assertEqual(report, self.invoke(base, result))
        self.assertEqual(risk["optional_work"]["identity_mismatches"], 1)
        self.assertTrue(all(row["status"] == "unavailable" for row in risk["checks"].values() if row["selection"] == "selected"))
        self.assertEqual(risk["checks"]["complexity"]["observation_reason"], "source_identity_mismatch")

    def test_import_follow_is_never_implicit_and_explicit_behavior_is_identical(self):
        fixture = indirect.DiffIndirectImportsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        result, pins = fixture.change({indirect.BRIDGE: indirect.FORBIDDEN})
        args = (fixture.fixture.base, result, *pins, "--assess-change")
        for deep, code in (((), 0), (("--follow-local-imports",), 3)):
            with self.subTest(deep=deep):
                plain = self.invoke(*args, *deep, code=code, repo=fixture.repo)
                report = self.invoke(*args, *deep, "--risk-review", code=code, repo=fixture.repo)
                self.assertEqual(self.without_advice(report), plain)
                self.assertEqual(report["risk_review"]["import_follow"], "explicitly_requested" if deep else "not_requested")

    def test_added_tests_alone_are_not_analysed_and_deletion_only_keeps_consumer_review(self):
        self.repo.put("pkg/deleted.py", b"def gone(): return 1\n")
        base = self.repo.commit()
        self.repo.put("tests/test_new.py", b"def test_new(): pass\n")
        added = self.repo.commit()
        with patch.object(diff_coverage, "advisory_blocks", side_effect=AssertionError("unexpected advisory")):
            report = self.invoke(base, added, "--risk-review")
        risk = report["risk_review"]
        self.assertIsNone(risk["optional_work"])
        self.assertEqual(risk["manual"]["tests"]["paths"], ["tests/test_new.py"])
        self.assertEqual(risk["checks"]["test_comparison"]["selection"], "not_applicable")
        (self.repo.root / "pkg/deleted.py").unlink()
        deleted = self.repo.commit()
        report = self.invoke(added, deleted, "--risk-review")
        risk = report.pop("risk_review")
        self.assertEqual(report, self.invoke(added, deleted, "--compare-complexity", "--compare-duplicates"))
        self.assertEqual(risk["manual"]["deleted_python"]["next_step"], "review_consumers_and_compatibility")
        self.assertEqual(risk["checks"]["module_calls"]["selection"], "not_applicable")
        self.assertEqual(report["complexity"]["files"][0]["functions"][0]["change"], "removed")

    def test_advisory_output_limit_is_explicit_and_never_removes_inventory(self):
        def source(seed):
            return "".join(f"def function_with_deliberately_long_name_{i}(): return {seed}\n"
                           for i in range(55)).encode()
        paths = [f"pkg/module{i}.py" for i in range(5)]
        for path in paths:
            self.repo.put(path, source(1))
        base = self.repo.commit()
        for path in paths:
            self.repo.put(path, source(2))
        result = self.repo.commit()
        report = self.invoke(base, result, "--risk-review")
        self.assertEqual(self.without_advice(report), self.invoke(base, result))
        self.assertEqual(report["complexity"]["reason"], "output_limit")
        check = report["risk_review"]["checks"]["complexity"]
        self.assertEqual((check["status"], check["observation_reason"]), ("partial", "output_limit"))
        self.assertEqual(check["candidate_count"], 5)

    def test_same_relative_path_in_different_repositories_does_not_reuse_advice(self):
        other = inventory.new_diff_repository(self)
        self.repo.put(FILE, b"def same(x): return x\n")
        other.put(FILE, b"def same(x): return x\n")
        base = self.repo.commit()
        other_base = other.commit()
        self.repo.put(FILE, b"def same(x):\n    if x: return 1\n    return 0\n")
        other.put(FILE, b"def same(x):\n    for value in x:\n        if value: return value\n    return 0\n")
        result, other_result = self.repo.commit(), other.commit()
        first = self.invoke(base, result, "--risk-review")
        second = self.invoke(other_base, other_result, "--risk-review", repo=other)
        self.assertNotEqual(first["result_tree"], second["result_tree"])
        self.assertEqual([doc["complexity"]["files"][0]["functions"][0]["after"] for doc in (first, second)], [2, 3])
        self.assertEqual(self.invoke(base, result, "--risk-review"), first)
        self.assertEqual(first["risk_review"]["lifetime"], "current_query_only")
        self.assertEqual(second["risk_review"]["worktree"], "not_evaluated")

    def test_conflicting_modes_are_rejected_before_git(self):
        for flags in (("--risk-review",), ("--compare-complexity",), ("--advisory-parse-reuse", "on"),
                      ("--compare-advisory-parse-reuse",), ("--format", "context"), ("--with-direct-imports",),
                      ("--observe-added", "task", "a" * 64, FILE, "policy", "a" * 64),
                      ("--finding-locations", FILE), ("--compose-file-checks",), ("--follow-local-imports",),
                      ("--assess-change",), ("--reviewed-plan", "unread")):
            with self.subTest(flags=flags), patch("project_controller.git_change_inventory._run_git", side_effect=AssertionError("Git used")):
                code, out, error = run_cli("diff-coverage", "--repository", "unread", "--base", "a"*40,
                                           "--result", "b"*40, "--risk-review", *flags)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(error)
