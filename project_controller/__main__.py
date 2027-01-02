"""Command line entry point for Project Controller."""

import argparse
import json
import sys
from pathlib import Path

from .activity import activity_command
from .added_python import observe_added_python_command
from .claim import claim_command
from .coverage import branch_coverage
from .declared_model_policy import (
    DATA_CLASSES,
    VERSION_FIELD,
    DeclaredChoice,
    DeclaredPolicySelection,
)
from .dependency_links import dependency_links_command
from .dependency_map import dependency_map_command
from .dependency_runtime import dependency_observe_command
from .diagnostics import diagnose_failures
from .diff_coverage import diff_coverage_command
from .dispatch import dispatch_command
from .draft import draft_command
from .gate import gate_command
from .github import (
    GitHubError,
    StopReadsAfterRateLimit,
    branch_status,
    pull_request_status,
    read_public_github,
)
from .handoff import format_handoff
from .history import capture_baseline, compare_and_save
from .history_attempts import ATTEMPT_DETAILS
from .journal import journal_command
from .lessons import lessons_command
from .log_brief import log_brief_command
from .model_policy import (
    ModelPolicyLoadError,
    PolicyLimits,
    PolicyLimitsError,
    load_model_policy,
    parse_policy_limits,
)
from .next_action import next_action
from .plan import plan_command
from .quality import quality_command
from .recommendation import (
    EFFORT_ORDER,
    TASK_MINIMUM,
    ManualChoice,
    evaluate_policy,
    recommend,
)
from .recovery_view import recovery_view_command
from .reservation_snapshot import SnapshotSelection, observe_snapshot
from .resume import resume_command
from .summary import summarize_runs
from .symbol_source import symbol_source_command
from .task_plan import is_task_id
from .text_output import format_text
from .wait import InterruptedWait, WaitReport, wait_for_branch, wait_for_runs


def _parse_spent(value):
    if value == "unknown":
        return None
    if value.isascii() and value.isdecimal() and len(value) <= 4300:
        try:
            return int(value)
        except ValueError:
            pass  # The runtime may be configured with a smaller integer limit.
    raise argparse.ArgumentTypeError("expected non-negative ASCII digits or 'unknown'")


def _reported_amount(value):
    return "unknown" if value is None else value


def _paired_recommendation_text(result):
    message = (f"Work and review (worker minimum effort {result['worker_minimum_effort']}, "
               f"review minimum effort {result['review_minimum_effort']}, "
               f"requested review minimum {result['requested_review_minimum_effort']}). ")
    if result["status"] == "suggested":
        worker, reviewer = result["worker"], result["reviewer"]
        message += (f"Worker: {worker['model']} / {worker['effort']} (estimated cost {worker['estimated_cost']}); "
                    f"Reviewer: {reviewer['model']} / {reviewer['effort']} (estimated cost {reviewer['estimated_cost']}). ")
    else:
        message += "Manual selection; no pair suggested. "
    estimate = _reported_amount(result["minimum_combined_estimated_cost"])
    return (message + f"Minimum combined configured estimate: {estimate}. {result['reason']} "
            "Execution authorization: not evaluated. Independent review: not evaluated. Provider availability: not evaluated.")


def _declared_advisory_text(result):
    if result.get(VERSION_FIELD) != 2:
        return ""
    locations = ", ".join(result["allowed_locations"])
    text = (f" Declared policy v2; data class: {result['data_class']}; advisory locations: {locations}. "
            "Actual cost and capability quality: not evaluated.")
    pairs = (("Worker", result.get("worker")), ("Reviewer", result.get("reviewer"))) if (
        result.get("mode") == "work_and_review") else (("Pair", result.get("declared_pair")),)
    for role, pair in pairs:
        if isinstance(pair, dict):
            text += f" {role} declared level: {pair['declared_level']}; location: {pair['location']}."
    if result["reported_shortfall_scopes"]:
        text += f" Known shortfall scope(s): {', '.join(result['reported_shortfall_scopes'])}."
    if result["reported_overspent_scopes"]:
        text += f" Overspent scope(s): {', '.join(result['reported_overspent_scopes'])}."
    if result.get("compatibility_reason_code") not in (None, result["reason_code"]):
        text += f" Additional pair constraint: {result['compatibility_reason']}"
    if result.get("mode") != "work_and_review":
        text += " Provider availability: not evaluated. Independent review: not evaluated."
        if result.get("mode") != "manual_pair_check":
            text += " Execution authorization: not evaluated."
    return text


def _recommendation_text(result):
    tracked = "spent" in result
    if result.get("mode") == "work_and_review":
        message = _paired_recommendation_text(result)
    elif result.get("mode") == "manual_pair_check":
        estimate = _reported_amount(result["cost"])
        message = (f"Manual check: {result['model']} / {result['effort']}: {result['status']} "
                   f"(estimated cost {estimate}, minimum effort {result['minimum_effort']}). "
                   f"{result['reason']} Execution authorization: not evaluated.")
    elif result["status"] == "manual":
        message = f"Manual selection (minimum effort {result['minimum_effort']}). {result['reason']}"
    else:
        label = "estimated cost" if tracked else "cost"
        message = f"{result['model']} / {result['effort']} ({label} {result['cost']}). {result['reason']}"
    if "budgets" in result:
        for name, scope in result["budgets"].items():
            message += (f" {name.capitalize()} budget: {scope['budget']}; reported spent: {_reported_amount(scope['spent'])};"
                        f" remaining budget: {_reported_amount(scope['remaining_budget'])}.")
        message += f" Effective remaining budget: {_reported_amount(result['effective_remaining_budget'])}."
    elif tracked:
        spent = _reported_amount(result["spent"])
        remaining = _reported_amount(result["remaining_budget"])
        message += f" Total budget: {result['budget']}; reported spent: {spent}; remaining budget: {remaining}."
    if "reservation_snapshot" in result:
        snapshot = result["reservation_snapshot"]
        amounts = ", ".join(f"{kind}: {_reported_amount(value)}" for kind, value in snapshot["remaining"].items())
        message += (f" New simulated reservation at snapshot: {snapshot['status']} ({snapshot['reason']}); "
                    f"ledger balances: {amounts}. Nothing reserved.")
    return message + _declared_advisory_text(result)


def _manual_choice(parser: argparse.ArgumentParser, args: argparse.Namespace) -> ManualChoice | DeclaredChoice | None:
    requested = getattr(args, "check_pair", None)
    if requested is None:
        return None
    if len(requested) != 1 or not args.all_budgets:
        parser.error("--check-pair must be specified once with --all-budgets and --spent")
    try:
        return DeclaredChoice(*requested[0]) if args.declared_selection is not None else ManualChoice(*requested[0])
    except ValueError as error:
        parser.error(str(error))


def _snapshot_selection(parser: argparse.ArgumentParser, args: argparse.Namespace) -> SnapshotSelection | None:
    options = getattr(args, "reservation_snapshot", None)
    checkpoint = getattr(args, "checkpoint_dir", None)
    if checkpoint is not None and (options is None or len(checkpoint) != 1 or not checkpoint[0]):
        parser.error("--checkpoint-dir requires one directory and --reservation-snapshot")
    if options is None:
        return None
    if len(options) != 1 or args.choice is None:
        parser.error("--reservation-snapshot requires one scope and an explicit --check-pair")
    directory, project, task, period = options[0]
    if not directory or not all(map(is_task_id, (project, task, period))):
        parser.error("Provide a state directory and valid project, task and period IDs.")
    return SnapshotSelection(directory, project, task, period, checkpoint[0] if checkpoint is not None else None)


def _review_effort(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str | None:
    requested = getattr(args, "review_minimum_effort", None)
    if requested is None:
        return None
    if (len(requested) != 1 or not args.all_budgets or args.spent is None
            or getattr(args, "check_pair", None) is not None or getattr(args, "reservation_snapshot", None) is not None):
        parser.error("--review-minimum-effort requires one value, --all-budgets and --spent, without --check-pair or --reservation-snapshot")
    return requested[0]


def _add_policy_limits_argument(parser: argparse.ArgumentParser, argv: list[str]) -> None:
    if any(arg in ("-h", "--help", "--policy-limits") or arg.startswith("--policy-limits=") for arg in argv):
        parser.add_argument("--policy-limits", nargs=2, action="append", metavar=("BYTES", "DEPTH"),
                            help="explicit finite expanded policy bounds (default: 1048576 bytes, depth 128)")


def _policy_limits(parser: argparse.ArgumentParser, args: argparse.Namespace) -> PolicyLimits:
    selected = getattr(args, "policy_limits", None)
    if selected is None:
        return PolicyLimits()
    if len(selected) != 1:
        parser.error("--policy-limits may be given only once")
    try:
        return parse_policy_limits(selected[0])
    except PolicyLimitsError as error:
        parser.error(f"--policy-limits: {error}")


def _add_declared_policy_arguments(parser: argparse.ArgumentParser, argv: list[str]) -> None:
    # Add an option only on its explicit spelling (or help), preserving the
    # legacy help/error behavior for all ordinary invocations.
    if any(arg in ("-h", "--help", "--declared-policy") for arg in argv):
        parser.add_argument("--declared-policy", action="count", default=0,
                            help="use explicit version 2 model-pair declarations and all three balances")
    if any(arg in ("-h", "--help", "--data-class") or arg.startswith("--data-class=") for arg in argv):
        parser.add_argument("--data-class", choices=DATA_CLASSES, action="append",
                            help="declared-policy only; default unknown")
    if any(arg in ("-h", "--help", "--allow-cloud") for arg in argv):
        parser.add_argument("--allow-cloud", action="count", default=0,
                            help="declared-policy only; consider declared cloud pairs for public data")


def _declared_selection(parser: argparse.ArgumentParser, args: argparse.Namespace) -> DeclaredPolicySelection | None:
    version = getattr(args, "declared_policy", 0)
    data = getattr(args, "data_class", None)
    cloud = getattr(args, "allow_cloud", 0)
    if not version:
        if data is not None or cloud:
            parser.error("--data-class and --allow-cloud require --declared-policy")
        return None
    if (version != 1 or cloud > 1 or (data is not None and len(data) != 1)
            or not args.all_budgets or args.spent is None):
        parser.error("--declared-policy requires --all-budgets and --spent; each selection may occur only once")
    return DeclaredPolicySelection(data[0] if data is not None else "unknown", bool(cloud))


def _recommend_arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="project_controller recommend", description="Suggest a model from a local policy."
    )
    parser.add_argument("task", choices=TASK_MINIMUM)
    parser.add_argument("--policy", type=Path, required=True, metavar="FILE")
    parser.add_argument("--minimum-effort", choices=EFFORT_ORDER)
    _add_policy_limits_argument(parser, argv)
    _add_declared_policy_arguments(parser, argv)
    parser.add_argument("--format", choices=("json", "text"), default="json")
    # Keep old argument diagnostics byte-identical unless help or this option
    # was explicitly requested. In particular, --s is not an implicit opt-in.
    if any(arg in ("-h", "--help", "--spent") or arg.startswith("--spent=") for arg in argv):
        parser.add_argument("--spent", metavar="N|unknown", action="append", type=_parse_spent,
                            help="report spending already incurred for this task")
    if any(arg in ("-h", "--help", "--all-budgets") or arg.startswith("--all-budgets=") for arg in argv):
        parser.add_argument("--all-budgets", action="count", default=0,
                            help="also check project and period budgets (requires --spent)")
    if any(arg == "--check-pair" or arg.startswith("--check-pair=") for arg in argv):
        parser.add_argument("--check-pair", nargs=2, action="append", metavar=("MODEL", "EFFORT"),
                            help="check this exact pair against the local policy and all three balances")
    if "--reservation-snapshot" in argv:
        parser.add_argument("--reservation-snapshot", nargs=4, action="append",
                            metavar=("STATE_DIR", "PROJECT", "TASK", "PERIOD"))
    if any(arg in ("-h", "--help", "--checkpoint-dir") or arg.startswith("--checkpoint-dir=") for arg in argv):
        parser.add_argument("--checkpoint-dir", action="append", metavar="CHECKPOINT_DIR",
                            help="explicit independent checkpoint for a protected reservation snapshot")
    if any(arg in ("-h", "--help", "--review-minimum-effort") or arg.startswith("--review-minimum-effort=") for arg in argv):
        parser.add_argument("--review-minimum-effort", choices=EFFORT_ORDER, action="append",
                            help="estimate work and review together against all three reported balances")
    parser.set_defaults(all_budgets=0, spent=None)
    args = parser.parse_args(argv)
    if args.spent is not None and len(args.spent) != 1:
        parser.error("--spent may be given only once")
    if args.all_budgets > 1:
        parser.error("--all-budgets may be given only once")
    if args.all_budgets and args.spent is None:
        parser.error("--all-budgets requires --spent")
    args.review_effort = _review_effort(parser, args)
    args.declared_selection = _declared_selection(parser, args)
    args.choice = _manual_choice(parser, args)
    args.snapshot = _snapshot_selection(parser, args)
    args.limits = _policy_limits(parser, args)
    return args


def recommend_command(argv):
    args = _recommend_arguments(argv)
    try:
        policy = load_model_policy(args.policy, limits=args.limits)
        if args.spent is None:
            result = recommend(args.task, policy, args.minimum_effort)
        else:
            checked = evaluate_policy(args.task, policy, args.minimum_effort, spent=args.spent[0],
                                      all_budgets=bool(args.all_budgets), check_pair=args.choice,
                                      review_minimum_effort=args.review_effort, declared_selection=args.declared_selection)
            result = checked.report
            if args.snapshot is not None:
                result["reservation_snapshot"] = observe_snapshot(args.snapshot, checked)
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    except ModelPolicyLoadError as error:
        message = str(error)
        if error.reason in ("size", "depth"):
            message += (f" Selected bounds: {args.limits.max_bytes} bytes, depth {args.limits.max_depth}. "
                        "Choose --policy-limits BYTES DEPTH explicitly if needed.")
        print(f"project-controller: {message}", file=sys.stderr)
        return 1
    except MemoryError:
        print("project-controller: Insufficient resources to evaluate the selected policy.", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    if args.format == "json":
        print(json.dumps(result, indent=2))
    else:
        print(_recommendation_text(result))
    return 0


def _parse_ci_arguments():
    parser = argparse.ArgumentParser(
        description="List GitHub Actions runs for a pull request or branch revision.",
        epilog="Use 'recommend --help' to suggest a model from a local policy; 'draft --help' for an offline draft.",
    )
    parser.add_argument("repository", metavar="OWNER/REPO")
    parser.add_argument("pull_request", type=int, metavar="PR", nargs="?")
    parser.add_argument("--branch", help="Branch to check after a push")
    parser.add_argument("--sha", help="Expected branch HEAD, full commit SHA")
    parser.add_argument("--format", choices=("json", "text", "handoff"), default="json",
                        help="Output format (default: json)")
    parser.add_argument("--history", type=Path, metavar="DIR",
                        help="Compare and save observations in this local directory")
    parser.add_argument("--coverage", action="store_true",
                        help="Check visibility of required checks for a branch revision")
    parser.add_argument("--diagnose", action="store_true", help="Show failed jobs and steps")
    parser.add_argument("--next-action", action="store_true",
                        help="Suggest one next action from the sampled CI report")
    parser.add_argument("--wait", action="store_true", help="Wait for confirmed workflow results")
    parser.add_argument("--timeout", type=int, help="Wait limit in seconds (default 300)")
    args = parser.parse_args()
    if (args.pull_request is None) == (args.branch is None):
        parser.error("Choose either a pull request number or --branch")
    if (args.sha is None) != (args.branch is None):
        parser.error("--branch and --sha must be used together")
    if args.coverage and (args.branch is None or args.wait):
        parser.error("--coverage requires --branch and cannot be combined with --wait")
    if args.timeout is not None and (not args.wait or not 1 <= args.timeout <= 86400):
        parser.error("--timeout requires --wait and a value from 1 to 86400")
    return args


def _read_ci_target(args):
    if args.branch is not None:
        if args.wait:
            return wait_for_branch(args.repository, args.branch, args.sha, args.timeout or 300)
        return branch_status(args.repository, args.branch, expected_head=args.sha)
    if args.wait:
        return wait_for_runs(args.repository, args.pull_request, args.timeout or 300)
    return pull_request_status(args.repository, args.pull_request)


def _read_ci_with_history(args, baseline):
    try:
        return _read_ci_target(args)
    except InterruptedWait as error:
        if args.history is not None:
            report = error.report
            report["summary"] = summarize_runs(report["workflow_runs"])
            compare_and_save(args.history, report, baseline=baseline, conflicts_only=True,
                             terminal_observations=report.terminal_observations)
        raise


def _collect_ci_report(args):
    """Collect one CI report and indicate whether rate limiting blocked verification."""
    history_baseline = (
        capture_baseline(args.history, args.repository, args.pull_request, branch=args.branch)
        if args.history is not None else None
    )
    result = _read_ci_with_history(args, history_baseline)
    result["summary"] = summarize_runs(result["workflow_runs"])
    if result.get("wait_reason") == "attempt_conflict" and result["summary"] == "passed":
        result["summary"] = "inconclusive"
    optional_read = StopReadsAfterRateLimit(read_public_github)
    if args.diagnose and result.get("wait_reason", "completed") == "completed":
        result["diagnostics"] = diagnose_failures(result, read=optional_read)
    if args.coverage:
        result["coverage"] = branch_coverage(
            result["repository"], result["branch"], result["head_sha"], read=optional_read)
    unverified = optional_read.limited or result.get("wait_reason") == "rate_limited"
    if unverified:
        result["freshness"] = {
            "status": "unverified",
            "reason": "GitHub rate limit prevented final verification. Observations apply to the reported SHA.",
        }
        if result["summary"] == "passed":
            result["summary"] = "inconclusive"
    if args.history is not None:
        unverified = _compare_history(args.history, result, history_baseline, unverified)
    return result, unverified or bool(result.get("pr_link_uncertainty"))


def _compare_history(path, result, baseline, rate_limited):
    ambiguous = bool(result.get("pr_link_uncertainty"))
    conflicts_only = (rate_limited or ambiguous) and result.get("wait_reason") != "attempt_conflict"
    terminal = result.terminal_observations if isinstance(result, WaitReport) else ()
    comparison = compare_and_save(path, result, baseline=baseline, conflicts_only=conflicts_only,
                                  terminal_observations=terminal)
    if conflicts_only and comparison.get("reason") not in ATTEMPT_DETAILS:
        comparison = (
            {"status": "unavailable", "next_step": "Retry after the GitHub rate limit resets."}
            if rate_limited else
            {"status": "not_saved", "next_step": "Recheck the ambiguous PR run linkage."}
        )
    result["comparison"] = comparison
    unverified = comparison.get("reason") in ATTEMPT_DETAILS
    if unverified and result["summary"] == "passed":
        result["observed_summary"] = result["summary"]
        result["summary"] = "inconclusive"
    return rate_limited or unverified


def _run_budget_reserve(argv: list[str]) -> int:
    try:
        from .budget_reserve import budget_reserve_command
    except ImportError:
        print("project-controller: Local reservations require Python SQLite support.", file=sys.stderr)
        return 1
    return budget_reserve_command(argv)


def _run_budget_checkpoint(argv: list[str]) -> int:
    try:
        from .budget_checkpoint import budget_checkpoint_command
    except ImportError:
        print("project-controller: Local reservations require Python SQLite support.", file=sys.stderr)
        return 1
    return budget_checkpoint_command(argv)


def _run_automation_preview(argv):
    try:
        from .automation_editor import automation_preview_command
    except ImportError:
        print("project-controller: Local draft preview requires Python SQLite support.", file=sys.stderr)
        return 1
    return automation_preview_command(argv)


def _run_project_history(argv: list[str]) -> int:
    try:
        from .project_history import project_history_command
    except ImportError:
        print("project-controller: Local project history requires Python SQLite support.", file=sys.stderr)
        return 1
    return project_history_command(argv)


def _run_synthetic_quality(argv: list[str]) -> int:
    from .synthetic_quality import synthetic_quality_command

    return synthetic_quality_command(argv)


_LOCAL_COMMANDS = {
    "activity": activity_command,
    "automation-preview": _run_automation_preview,
    "budget-checkpoint": _run_budget_checkpoint,
    "budget-reserve": _run_budget_reserve,
    "claim": claim_command,
    "dependency-links": dependency_links_command,
    "dependency-map": dependency_map_command,
    "dependency-observe": dependency_observe_command,
    "diff-coverage": diff_coverage_command,
    "dispatch": dispatch_command,
    "draft": draft_command,
    "gate": gate_command,
    "journal": journal_command,
    "lessons": lessons_command,
    "log-brief": log_brief_command,
    "observe-added-python": observe_added_python_command,
    "plan": plan_command,
    "project-history": _run_project_history,
    "quality": quality_command,
    "recommend": recommend_command,
    "recovery-view": recovery_view_command,
    "resume": resume_command,
    "symbol-source": symbol_source_command,
    "synthetic-quality": _run_synthetic_quality,
}


def _render_ci_report(result: dict[str, object], output_format: str) -> str:
    if output_format == "text":
        return format_text(result)
    if output_format == "handoff":
        return format_handoff(result)
    return json.dumps(result, indent=2)


def _run_ci_command() -> int:
    args = _parse_ci_arguments()
    wants_action = args.next_action or args.format == "handoff"
    try:
        result, unverified = _collect_ci_report(args)
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    except GitHubError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    if wants_action:
        result["next_action"] = next_action(result)
        if "comparison" in result:
            # Keep the history facts, not a second recommendation.
            result["comparison"].pop("next_step", None)
    print(_render_ci_report(result, args.format))
    return 0 if not unverified and result.get("wait_reason", "completed") == "completed" else 3


def main() -> int:
    argv = sys.argv[1:]
    if argv and (command := _LOCAL_COMMANDS.get(argv[0])) is not None:
        return command(argv[1:])
    return _run_ci_command()


if __name__ == "__main__":
    raise SystemExit(main())
