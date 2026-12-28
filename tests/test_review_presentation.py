"""Ordinary readonly rendering of exact repair stop and criterion observations."""

import unittest
from copy import deepcopy
from types import SimpleNamespace

from project_controller.change_set_report import empty_result_view
from project_controller.project_repair_view import repair_preview_text
from project_controller.project_review_receipt import review_receipt_text
from project_controller.project_review_view import result_observation_lines


def result_report():
    report = empty_result_view()
    report.update(task="A", verdict="blocked", reason="change_set_observed", review_status="changes_requested",
                  input_revision="a" * 64, artifact_sha256="b" * 64, tree="c" * 40,
                  base_commit="d" * 40, result_commit="e" * 40, policy_sha256="f" * 64,
                  ci={"status": "stop", "reason": "mandatory_ci_failed"}, rule="imports-v1",
                  files=[{"file": "pkg/beta.py", "verdict": "rejected", "reason": "rule_observed", "lines": [7],
                          "omitted": 0, "issues": [], "original_sha256": "1" * 64, "candidate_sha256": "2" * 64}],
                  repair_draft={"files": [{"file": "pkg/beta.py", "lines": [7], "omitted": 0}]})
    return report


def budget(limit, used):
    return {"limit": limit, "used": used, "remaining": limit - used,
            "scope": "selected_plan_lineage_only", "global_attempts": "not_evaluated"}


def criteria(status, values):
    return {"status": status, "total": len(values), "met": values.count("met"), "not_met": values.count("not_met"),
            "unknown": values.count("unknown"), "checks": [{"index": i, "status": value} for i, value in enumerate(values, 1)],
            "evidence": "reviewer_declared_not_verified"}


class ReviewPresentationTests(unittest.TestCase):
    def test_confirmed_exhaustion_shows_existing_checkpoint_without_new_attempt_advice(self):
        previous = result_report()
        previous["repair_budget"] = budget(1, 1)
        checkpoint = {"source_plan_sha256": "3" * 64, "task": "A", "definition_revision": "4" * 64,
                      "input_revision": previous["input_revision"], "assignment_id": "job-A",
                      **{key: previous[key] for key in ("artifact_sha256", "tree", "base_commit", "result_commit", "policy_sha256")},
                      "reasons": ["mandatory_quality_rejected", "mandatory_ci_failed", "review_changes_requested"]}
        report = {"task": "A", "repair_budget": budget(1, 1), "repair_checkpoint": checkpoint,
                  "previous_result": previous, "previous_context": "selected_source", "preparation": {"findings": []},
                  "handoff": None, "manual_repair": {"status": "blocked", "reason": "repair_limit_exhausted",
                  "source_pin": checkpoint["source_plan_sha256"], "assignment_id": None, "new_input_revision": None,
                  "confirmation_sha256": None, "prospective_sha256": None, "output_sha256": None}}
        before = deepcopy(report)
        for detailed in (False, True):
            text = repair_preview_text(SimpleNamespace(report=report, confirmation=None), detailed=detailed)
            self.assertIn("Лимит ручных исправлений исчерпан", text)
            self.assertIn("Использовано 1 из 1; осталось 0", text)
            self.assertIn("Точка продолжения", text)
            self.assertIn(checkpoint["source_plan_sha256"], text)
            self.assertIn("job-A", text)
            if detailed:
                for key in ("definition_revision", "input_revision", "artifact_sha256", "tree", "base_commit", "result_commit", "policy_sha256"):
                    self.assertIn(checkpoint[key], text)
            self.assertIn("pkg/beta.py", text)
            self.assertIn("строки: 7", text)
            self.assertNotIn("Нужны точный прежний результат", text)
            self.assertNotIn("Исправьте указанные строки", text)
            self.assertNotIn("confirmation_sha256", text)
        self.assertEqual(report, before)

    def test_result_budget_counts_preserve_legacy_diagnostics_and_only_suppress_new_attempt_at_zero(self):
        report = result_report()
        legacy = "\n".join(result_observation_lines(report, detailed=False))
        self.assertNotIn("Использовано", legacy)
        self.assertIn("Исправьте указанные строки", legacy)
        report["repair_budget"] = budget(2, 1)
        text = "\n".join(result_observation_lines(report, detailed=False))
        self.assertIn("Использовано 1 из 2; осталось 1", text)
        self.assertIn("Исправьте указанные строки", text)
        report["repair_budget"] = budget(0, 0)
        text = "\n".join(result_observation_lines(report, detailed=False))
        self.assertIn("Использовано 0 из 0; осталось 0", text)
        self.assertIn("pkg/beta.py", text)
        self.assertNotIn("Исправьте указанные строки", text)

    def test_incomplete_positive_review_shows_each_status_distinct_from_pin_mismatch(self):
        report = empty_result_view()
        report.update(task="A", criteria_review=criteria("response_observed", ["met", "not_met", "unknown"]),
                      manual_review={"status": "incomplete", "reason": "criteria_review_incomplete"})
        text = review_receipt_text(SimpleNamespace(report=report, confirmation=None), detailed=False)
        self.assertIn("Неполное заключение", text)
        self.assertIn("Дополните ответ", text)
        self.assertIn("выполнено 1, не выполнено 1, неизвестно 1", text)
        self.assertIn("Критерий №1: выполнен (met)", text)
        self.assertIn("Критерий №2: не выполнен (not_met)", text)
        self.assertIn("Критерий №3: неизвестно (unknown)", text)
        self.assertNotIn("совпадающие отпечатки", text)
        mismatch = {**report, "criteria_review": criteria("not_received", ["unknown", "unknown", "unknown"]),
                    "manual_review": {"status": "incomplete", "reason": "response_unconfirmed"}}
        text = review_receipt_text(SimpleNamespace(report=mismatch, confirmation=None), detailed=False)
        self.assertIn("совпадающие отпечатки", text)
        self.assertIn("Актуальное заключение не получено", text)
        self.assertNotIn("Дополните ответ", text)

    def test_current_declared_marks_and_unreceived_marks_differ_without_notes_or_legacy_change(self):
        report = result_report()
        legacy = "\n".join(result_observation_lines(report, detailed=True))
        self.assertNotIn("Критерий №", legacy)
        report["criteria_review"] = criteria("not_received", ["unknown", "unknown"])
        text = "\n".join(result_observation_lines(report, detailed=True))
        self.assertIn("Актуальное заключение не получено", text)
        self.assertIn("Критерий №1: нет актуальной отметки (unknown)", text)
        report["criteria_review"] = criteria("declared", ["met", "unknown"])
        text = "\n".join(result_observation_lines(report, detailed=True))
        self.assertIn("Заявлено проверяющим", text)
        self.assertIn("Критерий №1: выполнен (met)", text)
        self.assertIn("Критерий №2: неизвестно (unknown)", text)
        self.assertNotIn("Актуальное заключение не получено", text)
        self.assertNotIn("evidence_note", text)
