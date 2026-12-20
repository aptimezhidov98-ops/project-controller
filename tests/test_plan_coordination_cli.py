"""Task coordination is opt-in advice on one local, read-only plan."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_plan_local import graph, run_cli

from project_controller import plan as planner


def item(snapshot, task_id):
    return next(row for row in snapshot["tasks"] if row["id"] == task_id)


class PlanCoordinationTests(unittest.TestCase):
    def invoke(self, snapshot, *flags, code=0):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            payload = json.dumps(snapshot).encode()
            path.write_bytes(payload)
            before = path.stat().st_mtime_ns
            with patch.object(planner, "read_snapshot", wraps=planner.read_snapshot) as read, \
                 patch.object(planner, "inspect_plan", wraps=planner.inspect_plan) as inspect:
                status, out, err = run_cli("plan", "--file", path, *flags)
            self.assertEqual(status, code, err)
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(path.stat().st_mtime_ns, before)
            self.assertEqual(list(path.parent.iterdir()), [path])
            if code == 0:
                read.assert_called_once_with(str(path))
                inspect.assert_called_once()
                self.assertEqual(err, "")
                self.assertNotIn("PRIVATE", out)
                return json.loads(out)
            read.assert_not_called()
            inspect.assert_not_called()
            self.assertEqual(out, "")
            self.assertIn("Invalid plan arguments", err)

    def pin(self, snapshot, task_id):
        row = item(snapshot, task_id)
        row["assignment_id"] = f"{task_id}-job"
        base = self.invoke(snapshot)
        pins = next(task for task in base["tasks"] if task["id"] == task_id)
        row["result"] = {
            "input_revision": pins["input_revision"],
            "definition_revision": pins["definition_revision"],
            "assignment_id": row["assignment_id"],
            "artifact_sha256": "a" * 64,
            "tree": "b" * 40,
            "author": "PRIVATE-author",
        }
        return row

    def review(self, row, decision):
        fields = ("input_revision", "assignment_id", "artifact_sha256", "tree")
        row["review"] = {key: row["result"][key] for key in fields}
        row["review"].update(reviewer="PRIVATE-reviewer", decision=decision)

    def actions(self, snapshot):
        report = self.invoke(snapshot, "--coordination")
        return {row["id"]: (row["coordination"]["action"], row["coordination"]["reason"])
                for row in report["tasks"]}

    def test_opt_in_adds_only_advice_in_existing_order(self):
        snapshot = graph()
        default = self.invoke(snapshot)
        opt_in = self.invoke(snapshot, "--coordination")
        actions = {row["id"]: row.pop("coordination") for row in opt_in["tasks"]}
        self.assertEqual(opt_in, default)
        self.assertEqual(list(actions), ["A", "B", "C", "D"])
        self.assertEqual(actions, {
            "A": {"action": "prepare", "reason": "planning_only"},
            "B": {"action": "wait", "reason": "dependency_unaccepted"},
            "C": {"action": "wait", "reason": "dependency_unaccepted"},
            "D": {"action": "prepare", "reason": "planning_only"},
        })
        b_row = next(row for row in default["tasks"] if row["id"] == "B")
        self.assertIn({"code": "dependency_unaccepted", "dependency": "A"}, b_row["issues"])

    def test_assignment_and_review_do_not_confirm_dispatch_or_acceptance(self):
        snapshot = graph()
        item(snapshot, "A")["assignment_id"] = "A-job"
        self.assertEqual(self.actions(snapshot)["A"], ("recheck", "dispatch_unconfirmed"))
        row = self.pin(snapshot, "A")

        self.assertEqual(self.actions(snapshot)["A"], ("recheck", "acceptance_unconfirmed"))
        for decision, action in (
            ("reviewed", ("recheck", "acceptance_unconfirmed")),
            ("changes_requested", ("recheck", "changes_requested")),
            ("accepted", ("none", "accepted_in_plan")),
        ):
            with self.subTest(decision=decision):
                self.review(row, decision)
                actions = self.actions(snapshot)
                self.assertEqual(actions["A"], action)
                if decision == "accepted":
                    self.assertEqual(actions["B"], ("prepare", "planning_only"))
                else:
                    self.assertEqual(actions["B"], ("wait", "dependency_unaccepted"))
        row["review"]["reviewer"] = row["result"]["author"]
        self.assertEqual(self.actions(snapshot)["A"], ("recheck", "review_mismatch"))

    def test_own_uncertainty_precedes_dependency_wait(self):
        snapshot = graph()
        item(snapshot, "B")["inputs"]["contract"] = None
        self.assertEqual(self.actions(snapshot)["B"], ("recheck", "unknown_input"))
        item(snapshot, "B")["inputs"]["contract"] = "v1"
        a = self.pin(snapshot, "A")
        self.review(a, "accepted")
        self.pin(snapshot, "B")
        del a["review"]
        self.assertEqual(self.actions(snapshot)["B"], ("recheck", "result_unverified"))
        item(snapshot, "A")["inputs"]["contract"] = "v2"
        self.assertEqual(self.actions(snapshot)["B"], ("recheck", "stale_result"))

    def test_duplicate_coordination_flag_is_rejected_before_io(self):
        self.invoke(graph(), "--coordination", "--coordination", code=2)


if __name__ == "__main__":
    unittest.main()
