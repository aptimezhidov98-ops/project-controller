"""Public offline requests for independent CI observations, not attestations."""

import json
import subprocess
import sys
import unittest
from copy import deepcopy
from unittest.mock import patch

import test_change_set_result as changes
import test_gate_local as gate
from test_plan_local import run_cli
from test_quality_python import sha

from project_controller.git_change_inventory import LocalGit

_IDS = ("Build", "build", "тест")


def policy_pin(ids):
    return sha(json.dumps(sorted(ids), ensure_ascii=True, separators=(",", ":")).encode("ascii"))


@unittest.skipUnless(changes.git_fixture.GIT, "Git is required for exact CI request identity")
class ManualCICardTests(unittest.TestCase):
    def setUp(self):
        f = changes.ChangeSetResultTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        self.ids = _IDS
        f.a["inputs"]["ci_policy"] = policy_pin(self.ids)
        f.change((gate.CLEAR, gate.FORBIDDEN, gate.CLEAR))
        f.bind()
        self.accepted = deepcopy(f.a["review"])
        self.proof = {**f.ci["tasks"]["A"], "policy": f.a["inputs"]["ci_policy"],
                      "checks": dict.fromkeys(self.ids, "success")}
        f.a.pop("review")
        f.ci = None

    def flags(self, ids=None):
        flags = list(self.f.args())
        flags[flags.index("--assess-result")] = "--ci-card"
        for check in self.ids if ids is None else ids:
            flags.extend(("--ci-check-id", check))
        return flags

    def card(self, ids=None, *, code=0, flags=None):
        flags = self.flags(ids) if flags is None else flags
        rc, out, err = run_cli(*flags)
        self.assertEqual((rc, err), (code, ""), out)
        self.assertLessEqual(len(out.replace("\n", "\r\n").encode("utf-8")), 16 * 1024)
        self.assertNotIn(str(self.f.repo.root), out)
        self.assertNotIn(str(self.f.evidence_dir), out)
        card = json.loads(out)
        self.assertEqual(card["kind"], "manual_ci_card_v1")
        self.assertEqual((card["status"], card["acceptance"], card["authorization"]),
                         ("unknown", "not_evaluated", "not_evaluated"))
        if code != 0:
            self.assertIsNone(card["request"])
        return card

    def test_exact_card_for_produced_result_even_when_quality_is_blocked_and_no_ci_file(self):
        f = self.f
        flags = self.flags()
        before = {p.name: p.read_bytes() for p in f.evidence_dir.iterdir()}
        status = f.repo.git("status", "--porcelain")
        with (patch.object(LocalGit, "changes", autospec=True, side_effect=LocalGit.changes) as observations,
              patch("project_controller.github.read_public_github", side_effect=AssertionError("network not permitted"))):
            card = self.card(flags=flags)
        observations.assert_called_once()
        expected = {**self.proof, "checks": dict.fromkeys(self.ids, "unknown")}
        self.assertEqual(card["request"], expected)
        self.assertEqual(list(card["request"]["checks"]), sorted(self.ids))
        self.assertEqual((card["project"], card["task"], card["plan_sha256"]),
                         (f.plan["project"], "A", sha(before["plan.json"])))
        self.assertNotIn("schema_version", card)
        self.assertEqual(status, f.repo.git("status", "--porcelain"))
        self.assertEqual(before, {p.name: p.read_bytes() for p in f.evidence_dir.iterdir()})
        self.assertEqual(card, self.card(tuple(reversed(self.ids))))
        # The real executable also returns the exact bounded, read-only card.
        command = [sys.executable, "-B", "-m", "project_controller", *map(str, flags)]
        result = subprocess.run(command, capture_output=True, timeout=20, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(json.loads(result.stdout), card)

    def test_manifest_plan_result_revision_and_assignment_must_be_current(self):
        f = self.f
        task, entry = deepcopy(f.a), deepcopy(f.entry)
        alternate = f.repo.git("commit-tree", task["result"]["tree"], "-p", f.result, "-m", "same tree")
        for field, invalid in (("assignment_id", "old"), ("artifact_sha256", "0" * 64),
                               ("tree", "0" * 40), ("reference", f"https://github.com/{changes.REPO}/commit/{alternate}"),
                               ("input_revision", "0" * 64)):
            with self.subTest(field=field):
                f.a["result"] = {**task["result"], field: invalid}
                self.card(code=4)
        f.a["result"] = task["result"]
        for commit in (alternate, "0" * 40, None):
            f.entry["result_commit"] = commit
            self.card(code=4)
        f.entry.update(entry)
        for flag, pin in (("--reviewed-plan-sha256", "0" * 64), ("--required-quality-sha256", "0" * 64),
                          ("--input-revision", "0" * 64)):
            flags = self.flags()
            flags[flags.index(flag) + 1] = pin
            self.card(code=4, flags=flags)
        f.repo.put("pkg/extra.py", b"pass")
        f.entry["result_commit"] = f.repo.commit()
        self.card(code=4)
        f.entry.update(entry)
        f.policy.write_bytes(b"{}")
        self.card(code=4)

    def test_only_produced_unreviewed_tasks_and_exact_declared_check_set_have_a_card(self):
        f = self.f
        for ids in (("Build", "build"), (*self.ids, "extra"), ("BUILD", "build", "тест")):
            self.card(ids, code=4)
        f.a["review"] = self.accepted
        self.card(code=4)
        f.a.pop("review")
        f.a.pop("result")
        self.card(code=4)
        for field in ("ci_branch", "ci_repository", "ci_policy"):
            old = f.a["inputs"].pop(field)
            f.bind()
            f.a.pop("review")
            f.ci = None
            self.card(code=4)
            f.a["inputs"][field] = old

    def test_invalid_or_incompatible_cli_options_do_not_read_pinned_inputs(self):
        flags = self.flags()
        for extra in (("--ci-card", "A"), ("--review-card", "A"), ("--assess-result", "A"),
                      ("--draft-task", "A"), ("--reviewed-ci", "unused.json"),
                      ("--ci-repository", "unused"), ("--output-plan", "never.json"),
                      ("--record-review", "A"), ("--accept-result", "A"), ("--declare-assignment", "A"),
                      ("--coordination",), ("--ci-check-id", self.ids[0]), ("--ci-check-id", ""),
                      ("--ci-check-id", " x"), ("--ci-check-id", "x" * 129)):
            with (self.subTest(extra=extra),
                  patch("project_controller.manual_review._observe", side_effect=AssertionError("must fail before reads"))):
                code, out, err = run_cli(*flags, *extra)
                self.assertEqual((code, out), (2, ""))
        without = self.flags(())
        self.assertEqual(run_cli(*without)[:2], (2, ""))

    def test_oversize_or_sensitive_copyable_identity_is_not_published_even_partially(self):
        f = self.f
        ids = tuple(f"{n:02}" + "😀" * 120 for n in range(24))
        for checks in (ids, ("github_pat_synthetic_placeholder",)):
            with self.subTest(count=len(checks)):
                f.a["inputs"]["ci_policy"] = policy_pin(checks)
                f.bind()
                f.a.pop("review")
                f.ci = None
                card = self.card(checks, code=4)
                self.assertNotIn(checks[0], json.dumps(card, ensure_ascii=False))
                self.assertEqual(card["reason"], "ci_card_limit" if checks == ids else "ci_request_unconfirmed")
        self.assertEqual(f.repo.git("status", "--porcelain"), "")

    def test_card_and_unknown_request_are_never_reviewed_ci_but_independent_evidence_still_works(self):
        f = self.f
        f.change((gate.CLEAR, gate.CLEAR, gate.CLEAR))
        f.bind()
        accepted, genuine = f.a.pop("review"), deepcopy(f.ci)
        genuine["tasks"]["A"]["checks"] = dict.fromkeys(self.ids, "success")
        genuine["tasks"]["A"]["policy"] = f.a["inputs"]["ci_policy"]
        f.ci = None
        card = self.card()
        f.a["review"] = accepted
        f.ci = card
        f.report("draft", "B", code=4)
        f.ci = {"schema_version": 1, "project": "demo", "tasks": {"A": card["request"]}}
        f.report("draft", "B", code=4)
        f.ci = genuine
        f.report("draft", "B", code=0)
