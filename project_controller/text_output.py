"""Render a compact report for interactive CLI use."""


def one_line(value):
    # GitHub names can contain terminal control characters.
    return "".join(char if char.isprintable() else " " for char in value)


def format_text(report):
    if "branch" in report:
        target = f"branch {one_line(report['branch'])}"
    else:
        target = f"PR #{report['pull_request']}"
    lines = [f"{report['repository']} {target} | {report['head_sha']} | {report['summary']}"]
    if "wait_reason" in report:
        lines.append(f"Wait result: {report['wait_reason']}")

    for run in report["workflow_runs"]:
        outcome = one_line(run["conclusion"] or run["status"])
        attempt = run["run_attempt"] or "unknown"
        lines.append(f"- {one_line(run['name'])} | {outcome} | "
                     f"attempt {attempt} | {one_line(run['url'])}")

    for entry in report.get("diagnostics", []):
        lines.append(f"Diagnostics for run {entry['run_id']} | {entry['status']}")
        if "reason" in entry:
            lines.append(f"  {one_line(entry['reason'])}")
        for job in entry.get("jobs", []):
            lines.append(f"  - {one_line(job['name'])} | {one_line(job['conclusion'])} | "
                         f"{one_line(job['url'])}")
            if job["step_status"] == "found":
                step = job["step"]
                lines.append(f"    Step {step['number']} {one_line(step['name'])} | "
                             f"{one_line(step['conclusion'])}")
            else:
                lines.append(f"    Step {job['step_status']}")
    return "\n".join(lines)
