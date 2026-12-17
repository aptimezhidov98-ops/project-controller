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


class CoverageTests(unittest.TestCase):
    def observe(self, active_rules, checks, *, statuses=None, protection=None):
        def read(path, query=None):
            if path.endswith("/rules/branches/main"):
                return active_rules, False
            if path.endswith("/protection/required_status_checks"):
                if isinstance(protection, Exception):
                    raise protection
                return protection if protection is not None else {"checks": []}, False
            if path.endswith(f"/commits/{SHA}/check-runs"):
                return {"total_count": len(checks), "check_runs": checks}, False
            if path.endswith(f"/commits/{SHA}/statuses"):
                return statuses or [], False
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
        report = self.observe(rules(("build", 12)), [], statuses=[{"context": "build"}])
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["requirements"][0]["status"], "unknown")

    def test_matches_both_kinds_and_deduplicates_requirements(self):
        report = self.observe(rules(("build", None)), [check("build", 12)],
                              statuses=[{"context": "build"}],
                              protection={"checks": [], "contexts": ["build"]})
        self.assertEqual(report["status"], "complete")
        self.assertEqual(len(report["requirements"]), 1)
        self.assertEqual(report["requirements"][0]["observed_as"], ["check_run", "commit_status"])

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
