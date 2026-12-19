"""Demonstrate local recovery without contacting GitHub or starting a task."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]


def local(*args):
    command = [sys.executable, "-B", "-m", "project_controller", *map(str, args)]
    result = subprocess.run(command, cwd=REPOSITORY, capture_output=True, check=True, encoding="utf-8", timeout=10)
    return json.loads(result.stdout)


def task(name, *deps):
    return {"id": name, "goal": "Rehearsal only", "criteria": ["Read the report"],
            "role": "engineer", "inputs": {}, "depends_on": list(deps),
            "scope": [f"{name}.txt"], "constraints": []}


def main():
    with tempfile.TemporaryDirectory() as directory:
        plan, log = (Path(directory) / name for name in ("plan.json", "simulation.json"))
        a = {**task("A"), "assignment_id": "plan-A"}
        snapshot = {"schema_version": 1, "project": "rehearsal", "tasks": [a, task("B", "A"), task("D")]}
        plan.write_text(json.dumps(snapshot), encoding="utf-8")

        before = local("plan", "--file", plan)
        rows = {row["id"]: row for row in before["tasks"]}
        print("plan:", {name: row["stage"] for name, row in rows.items()})

        read = ("journal", "--file", log)
        write = (*read, "--task-id", "A", "--input-revision", rows["A"]["input_revision"],
                 "--attempt-id", "demo-1", "--through")
        print("journal:", local(*write, "unknown")["status"])
        local(*write, "result_received")

        check = (*read, "--plan", plan, "--expect-attempt")
        same = local(*check, "demo-1")
        b = next(row for row in same["plan"]["tasks"] if row["id"] == "B")
        print("reopened:", same["journal"]["status"], same["journal"]["evidence_source"],
              "| alignment:", same["alignment"]["status"], "| B:", b["stage"],
              "| prepare:", same["preparation_candidates"])
        print("different expected attempt:", local(*check, "demo-2")["alignment"])


if __name__ == "__main__":
    main()
