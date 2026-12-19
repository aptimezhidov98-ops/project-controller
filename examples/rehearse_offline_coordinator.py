"""Rehearse claim -> fake receipt reconciliation -> scoped review, entirely locally."""

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

_REPOSITORY = Path(__file__).resolve().parents[1]
_FILE = "pkg/core.py"
_TREE = "b" * 40  # A fixture label, not a claim about a real Git tree.


def _local(*args, expected=(0,)):
    command = [sys.executable, "-B", "-m", "project_controller", *map(str, args)]
    result = subprocess.run(command, cwd=_REPOSITORY, capture_output=True, check=False,
                            encoding="utf-8", timeout=10)
    if result.returncode not in expected:
        raise RuntimeError(f"Local {args[0]} returned {result.returncode}: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout else None


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _task(name, *dependencies):
    return {"id": name, "goal": "Offline rehearsal", "criteria": ["Review this fixture"],
            "role": "engineer", "inputs": {}, "depends_on": list(dependencies),
            "scope": [_FILE] if name == "A" else [], "constraints": []}


class RehearsalPlan:
    """A private synthetic project. No concurrent plan editor is part of this demo."""

    def __init__(self, directory):
        self.path = directory / "plan.json"
        self.state = directory / "claims"
        self.state.mkdir()
        self.policy = directory / "policy.json"
        self.original = directory / "original.py"
        self.candidate = directory / "candidate.py"
        self.policy.write_text(json.dumps({"schema_version": 1, "rule": {
            "id": "no-ui", "kind": "python_forbidden_import", "module": "pkg.ui",
        }}), encoding="utf-8")
        self.original.write_bytes(b"import math\n")
        self.candidate.write_bytes(b"import decimal\n")
        self.a = {**_task("A"), "assignment_id": "demo-assign-a",
                  "inputs": {"quality_policy": _sha(self.policy.read_bytes()),
                             "quality_original": _sha(self.original.read_bytes())}}
        self._save()

    def _save(self):
        data = json.dumps({"schema_version": 1, "project": "rehearsal",
                           "tasks": [self.a, _task("B", "A"), _task("D")]}).encode("utf-8")
        self.path.write_bytes(data)
        return _sha(data)

    def rows(self):
        return {row["id"]: row for row in _local("plan", "--file", self.path)["tasks"]}

    def record_a_review(self, *, reviewer):
        # Supplied by the caller in the fiction, not inferred from executor completion.
        a = self.rows()["A"]
        pins = {"input_revision": a["input_revision"], "assignment_id": self.a["assignment_id"],
                "artifact_sha256": _sha(self.candidate.read_bytes()), "tree": _TREE}
        self.a["result"] = {**pins, "definition_revision": a["definition_revision"], "author": "demo-author"}
        self.a["review"] = {**pins, "reviewer": reviewer, "decision": "accepted"}
        return self._save()

    def gate_a(self, receipt, reviewed_plan_sha):
        ticket = receipt.ticket
        return _local("gate", "--plan", self.path, "--task", ticket.task,
                      "--input-revision", ticket.revision, "--policy", self.policy, "--label", _FILE,
                      "--original", self.original, "--candidate", self.candidate,
                      "--candidate-sha256", receipt.artifact_sha,
                      "--reviewed-plan-sha256", reviewed_plan_sha, "--tree", _TREE,
                      "--with-coordination", expected=(0, 1, 3, 4))


class Ticket(NamedTuple):
    task: str
    revision: str
    attempt: str


class Receipt(NamedTuple):
    ticket: Ticket
    phase: str
    artifact_sha: str | None = None


class ReplyLost(Exception):
    """The fake accepted, but no reply reached the coordinator."""


class FakeExecutor:
    """In-memory only; recording a receipt performs no external operation."""

    def __init__(self):
        self.submissions = []
        self._receipts = {}
        self._hidden = set()

    def submit(self, ticket):
        self.submissions.append(ticket.task)
        receipt = self._receipts[ticket] = Receipt(ticket, "accepted")
        if ticket.task == "A":
            self._hidden.add(ticket)
            raise ReplyLost
        return receipt

    def lookup(self, ticket):
        return None if ticket in self._hidden else self._receipts.get(ticket)

    def reveal(self, ticket):
        self._hidden.discard(ticket)

    def complete(self, ticket, artifact_sha):
        if ticket not in self._receipts:
            raise ValueError("The fake cannot complete an unsubmitted task.")
        self._receipts[ticket] = Receipt(ticket, "completed", artifact_sha)


class Coordinator:
    """Use a local claim before calling the fake, never retry on absent evidence."""

    def __init__(self, plan, executor):
        self.plan = plan
        self.executor = executor
        self.tickets = {}
        self.observed = {}

    def _phase(self, ticket):
        receipt = self.observed.get(ticket)
        return receipt.phase if receipt is not None else "unknown"

    def observe(self, receipt):
        ticket, phase, artifact_sha = receipt
        if self.tickets.get(ticket.task) != ticket:
            return False
        previous = self.observed.get(ticket)
        if previous == receipt:
            return True
        if phase == "accepted" and artifact_sha is None and previous is None:
            self.observed[ticket] = receipt
            return True
        if (phase == "completed" and self._phase(ticket) == "accepted"
                and isinstance(artifact_sha, str) and len(artifact_sha) == 64
                and all(char in "0123456789abcdef" for char in artifact_sha)):
            self.observed[ticket] = receipt
            return True
        return False

    def reconcile(self, ticket):
        receipt = self.executor.lookup(ticket)
        if receipt is not None and receipt.ticket == ticket:
            self.observe(receipt)
        return self._phase(ticket)

    def _dependency_verified(self, reviewed_plan_sha):
        receipt = self.observed.get(self.tickets.get("A"))
        if not reviewed_plan_sha or receipt is None or receipt.phase != "completed":
            return False
        report = self.plan.gate_a(receipt, reviewed_plan_sha)
        if report is None or report["verdict"] != "verified_for_scope":
            return False
        b = next(row for row in report["coordination"]["tasks"] if row["id"] == "B")
        return b["action"] == "prepare" and b["quality_impact"] == "no_local_veto"

    def start(self, task, *, reviewed_plan_sha=None):
        row = self.plan.rows()[task]
        if row["stage"] not in ("ready", "assigned"):
            return "blocked"
        if task == "B" and not self._dependency_verified(reviewed_plan_sha):
            return "blocked"
        ticket = Ticket(task, row["input_revision"], f"demo-attempt-{task}")
        claim = _local("claim", "--state-dir", self.plan.state, "--task-id", ticket.task,
                       "--input-revision", ticket.revision, "--attempt-id", ticket.attempt, expected=(0, 3))
        if claim["status"] == "conflict":
            return "blocked"
        self.tickets[task] = ticket
        if claim["status"] == "already_reserved":
            # A missing receipt is not proof of no delivery. Only the newly reserved
            # branch can call submit; this example deliberately has no resend path.
            return self.reconcile(ticket)
        if claim["status"] != "reserved":
            raise RuntimeError("Unexpected local claim status.")
        try:
            receipt = self.executor.submit(ticket)
        except ReplyLost:
            return "unknown"
        if receipt.ticket == ticket:
            self.observe(receipt)
        return self._phase(ticket)


def main():
    with tempfile.TemporaryDirectory() as directory:
        plan = RehearsalPlan(Path(directory))
        fake = FakeExecutor()
        coordinator = Coordinator(plan, fake)
        lost = coordinator.start("A")
        no_receipt = coordinator.start("A")
        a = coordinator.tickets["A"]
        artifact_sha = _sha(plan.candidate.read_bytes())
        out_of_order = coordinator.observe(Receipt(a, "completed", artifact_sha))
        fake.reveal(a)
        reconciled = coordinator.start("A")
        late = coordinator.observe(Receipt(a._replace(attempt="old"), "completed", artifact_sha))
        coordinator.start("D")
        fake.complete(a, artifact_sha)
        coordinator.reconcile(a)
        before_review = coordinator.start("B")
        review = plan.record_a_review(reviewer="demo-auditor")
        after_review = coordinator.start("B", reviewed_plan_sha=review)
        coordinator.start("B", reviewed_plan_sha=review)
        print(json.dumps({"lost_reply": lost, "no_receipt": no_receipt, "reconciled": reconciled,
                          "out_of_order_applied": out_of_order, "late_applied": late,
                          "before_review": before_review, "after_review": after_review,
                          "submissions": fake.submissions}, indent=2))


if __name__ == "__main__":
    main()
