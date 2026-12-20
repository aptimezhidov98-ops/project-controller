"""Render a compact report for interactive CLI use."""

from .history_attempts import ATTEMPT_DETAILS


def one_line(value):
    # GitHub names can contain terminal control characters.
    return "".join(char if char.isprintable() else " " for char in value)


def format_text(report):
    if "branch" in report:
        target = f"branch {one_line(report['branch'])}"
    else:
        target = f"PR #{report['pull_request']}"
    lines = [f"{report['repository']} {target} | {report['head_sha']} | {report['summary']}"]
    if "freshness" in report:
        lines.append(f"Freshness: {report['freshness']['status']} | {report['freshness']['reason']}")
    if "wait_reason" in report:
        lines.append(f"Wait result: {report['wait_reason']}")
    if report.get("wait_reason") == "attempt_conflict":
        lines.append("Unverified: GitHub returned contradictory outcomes for the same attempt.")

    if linkage := report.get("pr_link_uncertainty"):
        lines.append(f"Unverified: {linkage['ambiguous_runs']} ambiguous PR run(s); excluded from the summary.")

    for run in report["workflow_runs"]:
        outcome = one_line(run["conclusion"] or run["status"])
        attempt = run["run_attempt"] or "unknown"
        lines.append(f"- {one_line(run['name'])} | {outcome} | "
                     f"attempt {attempt} | {one_line(run['url'])}")

    lines.extend(format_diagnostics(report.get("diagnostics", [])))

    if "coverage" in report:
        lines.extend(format_coverage(report["coverage"]))
    comparison = report.get("comparison")
    if comparison:
        lines.extend(format_comparison(comparison, report["head_sha"]))
    if "next_action" in report:
        lines.append(format_next_action(report["next_action"]))
    return "\n".join(lines)


def format_diagnostics(entries):
    lines = []
    for entry in entries:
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
    return lines


def format_next_action(action):
    parts = [f"Next action: {one_line(action['message'])}", f"SHA {action['head_sha']}"]
    if "run_id" in action:
        parts.extend((f"run {action['run_id']}", f"attempt {action['run_attempt'] or 'unknown'}"))
        parts.append(one_line(action["url"]) if "url" in action else "No verified URL")
    return " | ".join(parts)


def format_coverage(coverage):
    lines = [f"Required check coverage: {coverage['status']}"]
    for source, reason in coverage["issues"].items():
        lines.append(f"  {source} | {one_line(reason)}")
    for item in coverage["requirements"]:
        app = f" (app {item['app_id']})" if item["app_id"] is not None else ""
        lines.append(f"  {one_line(item['context'])}{app} | {item['status']}")
    return lines


def format_comparison(comparison, head):
    lines = [f"History: {comparison['status']}"]
    detail = ATTEMPT_DETAILS.get(comparison.get("reason"))
    if detail is not None:
        lines.append(f"  {detail}")
    previous_head = comparison.get("previous_head_sha")
    if previous_head and previous_head != head:
        lines.append(f"  Previous SHA: {one_line(previous_head)}")
    if comparison["status"] == "changed":
        lines.append(f"  Previous summary: {one_line(comparison['previous_summary'])}")
        for label, key in (("Added", "added_runs"), ("Removed", "removed_runs")):
            for run in comparison[key]:
                lines.append(f"  {label} {one_line(run['name'])} | {one_line(run['url'])}")
        for change in comparison["changed_runs"]:
            run = change["run"]
            old = one_line(change["previous_conclusion"] or change["previous_status"])
            new = one_line(run["conclusion"] or run["status"])
            lines.append(f"  Changed {one_line(run['name'])} | "
                         f"attempt {change['previous_attempt']} -> {run['run_attempt']} | "
                         f"{old} -> {new} | {one_line(run['url'])}")
    if "next_step" in comparison:
        lines.append(f"Next: {comparison['next_step']}")
    return lines
