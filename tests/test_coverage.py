import unittest
from unittest.mock import Mock

from project_controller.coverage import branch_coverage, collect_pages
from project_controller.github import GitHubError

SHA = "a" * 40
REPO = "example/repo"


def rules(*items):
    return [{"type": "required_status_checks", "parameters": {
        "required_status_checks": [
            {"context": name, **({"integration_id": app} if app else {})}
            for name, app in items
        ]
    }}]


def check(name, app, run_id=1):
    return {"id": run_id, "name": name, "app": {"id": app}, "head_sha": SHA}


def page_of(items, query):
    size = query["per_page"]
    end = query["page"] * size
    return items[end - size:end], end < len(items)


class CoverageTests(unittest.TestCase):
    def observe(self, active_rules, checks, *, statuses=None, protection=None,
                suite_count=1, suite_has_next=None):
        def read(path, query=None):
            if path.endswith("/rules/branches/main"):
                return active_rules, False
            if path.endswith("/protection/required_status_checks"):
                if isinstance(protection, Exception):
                    raise protection
                return protection if protection is not None else {"checks": []}, False
            if path.endswith(f"/commits/{SHA}/check-suites"):
                suites = [{"id": 1}] if suite_count else []
                has_next = suite_count > 1 if suite_has_next is None else suite_has_next
                return {"total_count": suite_count, "check_suites": suites}, has_next
            if path.endswith(f"/commits/{SHA}/check-runs"):
                page, has_next = page_of(checks, query)
                return {"total_count": len(checks), "check_runs": page}, has_next
            if path.endswith(f"/commits/{SHA}/statuses"):
                return page_of(statuses or [], query)
            self.assertEqual(path, f"repos/{REPO}/branches/main")
            return {"name": "main", "commit": {"sha": SHA}}, False

        return branch_coverage(REPO, "main", SHA, read=read)

    def test_inaccessible_protection_keeps_known_missing_check(self):
        report = self.observe(rules(("build", 12)), [],
                              protection=GitHubError("GitHub request failed (HTTP 401)."))
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["requirements"][0]["status"], "missing")
        self.assertIn("branch_protection", report["issues"])

    def test_wrong_app_does_not_cover_same_name(self):
        report = self.observe(rules(("build", 12), ("build", 34)), [check("build", 34)])
        self.assertEqual(report["status"], "missing")
        self.assertEqual([x["status"] for x in report["requirements"]], ["missing", "observed"])

    def test_status_without_app_identity_is_unknown_for_app_bound_rule(self):
        report = self.observe(rules(("build", 12)), [], statuses=[{"id": 1, "context": "BUILD"}])
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["requirements"][0]["status"], "unknown")
        self.assertEqual(report["requirements"][0]["observed_as"], [])

    def test_only_commit_statuses_match_without_regard_to_case(self):
        report = self.observe(rules(("Build", None)), [check("BUILD", 12)],
                              statuses=[{"id": 1, "context": "bUiLd"}])
        row = report["requirements"][0]
        self.assertEqual(row["context"], "Build")
        self.assertEqual(row["status"], "observed")
        self.assertEqual(row["observed_as"], ["commit_status"])

    def test_matches_both_kinds_and_deduplicates_requirements(self):
        report = self.observe(rules(("build", None)), [check("build", 12)],
                              statuses=[{"id": 2, "context": "build"}, {"id": 1, "context": "build"}],
                              protection={"checks": [{"context": "build", "app_id": -1}],
                                          "contexts": ["build"]})
        self.assertEqual(report["status"], "complete")
        self.assertEqual(len(report["requirements"]), 1)
        self.assertEqual(report["requirements"][0]["observed_as"], ["check_run", "commit_status"])

    def test_invalid_status_id_cannot_prove_a_requirement_is_missing(self):
        entries = [{"context": "other"}] + [
            {"id": value, "context": "other"} for value in (None, 0, -1, True, "1", 1.0)
        ]
        for entry in entries:
            with self.subTest(entry=entry):
                report = self.observe(rules(("build", None)), [], statuses=[entry])
                self.assertEqual(report["requirements"][0]["status"], "unknown")
                self.assertIn("commit_statuses", report["issues"])

    def test_duplicate_status_id_across_pages_invalidates_status_evidence(self):
        first_page = [{"id": i, "context": "other"} for i in range(1, 101)]
        for context in ("other", "build"):
            with self.subTest(context=context):
                statuses = first_page + [{"id": 1, "context": context}]
                report = self.observe(rules(("build", None)), [], statuses=statuses)
                self.assertEqual(report["requirements"][0]["status"], "unknown")
                self.assertIn("commit_statuses", report["issues"])

    def test_last_status_on_a_complete_full_tenth_page_counts(self):
        statuses = [{"id": i, "context": "other"} for i in range(1, 1000)]
        statuses.append({"id": 1000, "context": "build"})
        report = self.observe(rules(("build", None)), [], statuses=statuses)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["requirements"][0]["observed_as"], ["commit_status"])

    def test_tenth_plain_page_with_next_is_incomplete(self):
        read = Mock(side_effect=[([{}] * 100, True)] * 10)
        with self.assertRaises(GitHubError):
            collect_pages("statuses", read)

    def test_complete_full_tenth_check_page_preserves_observations(self):
        checks = [check("build", 12, i) for i in range(1, 1001)]
        report = self.observe(rules(("build", 12), ("other", 12)), checks, suite_count=1001)
        self.assertEqual(report["status"], "unknown")
        self.assertEqual([row["status"] for row in report["requirements"]], ["observed", "unknown"])
        self.assertIn("check_runs_scope", report["issues"])

    def test_legacy_protection_without_app_evidence_is_unknown(self):
        report = self.observe([], [check("build", 12)], protection={"contexts": ["build"]})
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["requirements"][0]["status"], "unknown")
        self.assertIn("branch_protection_source", report["issues"])

    def test_legacy_source_uncertainty_does_not_hide_ruleset_observation(self):
        report = self.observe(rules(("build", None)), [check("build", 12)],
                              protection={"contexts": ["build"]})
        self.assertEqual(report["status"], "unknown")
        by_source = {tuple(row["sources"]): row["status"] for row in report["requirements"]}
        self.assertEqual(by_source, {("rulesets",): "observed",
                                     ("branch_protection",): "unknown"})

    def test_unscoped_classic_check_with_explicit_app_id_is_known(self):
        report = self.observe([], [check("build", 12)], protection={
            "contexts": ["build"], "checks": [{"context": "build", "app_id": -1}],
        })
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["requirements"][0]["status"], "observed")

    def test_unobserved_requirement_is_unknown_if_check_suites_are_truncated(self):
        report = self.observe(rules(("build", 12)), [], suite_count=1001)
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["requirements"][0]["status"], "unknown")
        self.assertIn("check_runs_scope", report["issues"])

    def test_classic_check_without_app_id_does_not_imply_any_source(self):
        for entry in ({"context": "build"}, {"context": "build", "app_id": None}):
            with self.subTest(entry=entry):
                report = self.observe([], [check("build", 12)], protection={"checks": [entry]})
                self.assertEqual(report["status"], "unknown")
                self.assertEqual(report["requirements"][0]["status"], "unknown")
                self.assertIn("branch_protection_source", report["issues"])

    def test_contradictory_check_suite_page_does_not_prove_absence(self):
        for count, has_next in ((1, True), (2, False)):
            with self.subTest(count=count, has_next=has_next):
                report = self.observe(rules(("build", 12)), [],
                                      suite_count=count, suite_has_next=has_next)
                self.assertEqual(report["requirements"][0]["status"], "unknown")
                self.assertIn("check_runs_scope", report["issues"])

    def test_exact_check_suite_limit_keeps_known_missing_requirement(self):
        report = self.observe(rules(("build", 12)), [], suite_count=1000)
        self.assertEqual(report["status"], "missing")
        self.assertNotIn("check_runs_scope", report["issues"])

    def test_unobserved_requirement_is_unknown_if_suite_count_is_invalid(self):
        report = self.observe(rules(("build", 12)), [], suite_count=True)
        self.assertEqual(report["status"], "unknown")
        self.assertIn("check_runs_scope", report["issues"])

    def test_app_bound_commit_status_explains_unknown_source(self):
        report = self.observe(rules(("Build", 12)), [], statuses=[{"id": 1, "context": "build"}])
        self.assertEqual(report["requirements"][0]["status"], "unknown")
        self.assertIn("app_identity", report["issues"])

    def test_pagination_requires_stable_counts(self):
        read = Mock(side_effect=[
            ({"total_count": 2, "check_runs": [check("build", 12)]}, True),
            ({"total_count": 3, "check_runs": [check("test", 12, 2)]}, False),
        ])
        with self.assertRaises(GitHubError):
            collect_pages("checks", read, items_key="check_runs")

    def test_required_workflow_rules_make_coverage_unknown(self):
        report = self.observe([{"type": "workflows"}], [])
        self.assertEqual(report["status"], "unknown")
        self.assertIn("required_workflows", report["issues"])
