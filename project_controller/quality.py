"""Check one mandatory rule on explicitly pinned local source files."""

import argparse
import hashlib
import json
import keyword
import os
import re
import stat
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PureWindowsPath

from .json_input import unambiguous_loads
from .plan import _check_depth, _read_plan, inspect_plan
from .python_imports import collect_imports

MAX_POLICY_BYTES = 16 * 1024
MAX_SOURCE_BYTES = 64 * 1024
MAX_LABEL_CHARS = 160
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_COMPONENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_OPTIONS = ("plan", "task", "input-revision", "policy", "label", "original", "candidate",
            "candidate-sha256")


class QualityError(ValueError):
    """The requested evidence or a trusted pin could not be established."""


@dataclass(frozen=True)
class Rule:
    id: str
    module: str


def _component(value):
    return _COMPONENT.fullmatch(value) is not None and not keyword.iskeyword(value)


def _label(value):
    return (len(value) <= MAX_LABEL_CHARS and value.endswith(".py")
            and all(_component(part) for part in value[:-3].split("/")))


def _read_pinned(path, expected, limit):
    # Reject remote paths and non-regular objects before opening. Use the
    # bytes read from the verified descriptor for both hashing and analysis.
    local_path = path.replace("\\", "/")
    if (local_path.startswith("//") or "://" in local_path
            or (os.name == "nt" and PureWindowsPath(path).is_reserved())):
        raise QualityError("Expected a local regular evidence file.")
    before = os.lstat(path)
    if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
        raise QualityError("Expected a local regular evidence file within the byte limit.")
    flags = getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as stream:
        opened = os.fstat(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened)
                or opened.st_size > limit):
            raise QualityError("Expected a local regular evidence file within the byte limit.")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if (len(data) > limit
            or (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
        raise QualityError("Evidence file exceeded its limit or changed during reading.")
    if hashlib.sha256(data).hexdigest() != expected:
        raise QualityError("Evidence file does not match its SHA-256 pin.")
    return data


def _read_rule(path, expected):
    data = _read_pinned(path, expected, MAX_POLICY_BYTES)
    _check_depth(data)
    policy = unambiguous_loads(data.decode("utf-8-sig"), reject_constants=True)
    if (not isinstance(policy, dict) or set(policy) != {"schema_version", "rule"}
            or type(policy["schema_version"]) is not int or policy["schema_version"] != 1):
        raise QualityError("Invalid v1 quality policy.")
    rule = policy["rule"]
    if (not isinstance(rule, dict) or set(rule) != {"id", "kind", "module"}
            or rule["kind"] != "python_forbidden_import" or not isinstance(rule["id"], str)
            or not _ID.fullmatch(rule["id"]) or not isinstance(rule["module"], str)
            or not all(_component(part) for part in rule["module"].split("."))):
        raise QualityError("Invalid v1 quality rule.")
    return Rule(rule["id"], rule["module"])


def _trusted_inputs(plan_path, task_id, expected_revision, label):
    plan = _read_plan(plan_path)
    report = inspect_plan(plan)
    row = next((row for row in report["tasks"] if row["id"] == task_id), None)
    if row is None or row["input_revision"] != expected_revision:
        raise QualityError("Task input revision is unavailable or does not match.")
    task = next(item for item in plan["tasks"] if item["id"] == task_id)
    if label not in task["scope"]:
        raise QualityError("File label is not an exact member of the task scope.")
    policy = task["inputs"].get("quality_policy")
    original = task["inputs"].get("quality_original")
    if not all(isinstance(pin, str) and _SHA256.fullmatch(pin) for pin in (policy, original)):
        raise QualityError("Task does not pin the policy and original file.")
    return policy, original


def _within_module(target, prefix):
    return target == prefix or target.startswith(prefix + ".")


def _evaluate(rule, source, label):
    imports, issues = collect_imports(source, label)
    hits = defaultdict(set)
    for item in imports:
        if _within_module(item.module, rule.module):
            hits[item.line].add(item.module)
            continue
        for member in item.members:
            if member == "*":
                if _within_module(rule.module, item.module):
                    issues.add("wildcard_import_unresolved")
            else:
                target = f"{item.module}.{member}"
                if _within_module(target, rule.module):
                    hits[item.line].add(target)
    return hits, issues


def _report(rule, args, policy_sha, original_sha, original, candidate):
    old_hits, old_issues = _evaluate(rule, original, args.label)
    new_hits, new_issues = _evaluate(rule, candidate, args.label)
    old_targets = {name for targets in old_hits.values() for name in targets}
    findings = [{"rule": rule.id, "file": args.label, "line": line,
                 "seen_in_original": True if new_hits[line] <= old_targets
                 else None if old_issues else False}
                for line in sorted(new_hits)]
    issues = [{"side": side, "code": code}
              for side, codes in (("original", old_issues), ("candidate", new_issues))
              for code in sorted(codes)]
    verdict = "rejected" if findings else "unverified" if issues else "clear"
    return {"schema_version": 1, "task": args.task, "input_revision": args.input_revision,
            "policy_sha256": policy_sha, "original_sha256": original_sha,
            "candidate_sha256": args.candidate_sha256, "file": args.label, "rule": rule.id,
            "verdict": verdict, "findings": findings, "issues": issues, "acceptance": "not_evaluated"}


class _QualityParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid quality arguments; see quality --help.")


def quality_command(argv):
    parser = _QualityParser(prog="project_controller quality", allow_abbrev=False,
                            description="Check one pinned Python import rule without executing source.")
    for name in _OPTIONS:
        parser.add_argument("--" + name, required=True, action="append")
    args = parser.parse_args(argv)
    for name, values in vars(args).items():
        if len(values) != 1:
            parser.error("ambiguous argument")
        setattr(args, name, values[0])
    try:
        if (not _ID.fullmatch(args.task) or not _SHA256.fullmatch(args.input_revision)
                or not _SHA256.fullmatch(args.candidate_sha256) or not _label(args.label)):
            raise QualityError("Invalid task identity, file label or SHA-256 pin.")
        policy_sha, original_sha = _trusted_inputs(args.plan, args.task, args.input_revision, args.label)
        rule = _read_rule(args.policy, policy_sha)
        original = _read_pinned(args.original, original_sha, MAX_SOURCE_BYTES)
        candidate = _read_pinned(args.candidate, args.candidate_sha256, MAX_SOURCE_BYTES)
        result = _report(rule, args, policy_sha, original_sha, original, candidate)
    except QualityError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local quality input.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(json.dumps(result, indent=2))
    return {"clear": 0, "rejected": 3, "unverified": 4}[result["verdict"]]
