#!/usr/bin/env python3
"""Lint the GitHub workflows without network access (needs PyYAML).

Catches the mistakes that only show up as a red or silently skipped CI run: a job that
needs a job that does not exist, a required job missing from the `ci-success` gate, a
floating action reference, no explicit permissions, and `make` targets CI calls that the
Makefile does not define.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

from ci_changes import JOB_INPUTS

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_JOB = "ci-success"


def lint_workflow(name: str, workflow: dict, make_targets: set[str]) -> list[str]:
    problems = []
    # YAML 1.1 reads the bare key `on` as the boolean True.
    if "on" not in workflow and True not in workflow:
        problems.append(f"{name}: no trigger (`on`)")
    if "permissions" not in workflow:
        problems.append(f"{name}: no top-level `permissions`; default to read-only")
    jobs = workflow.get("jobs") or {}
    if not jobs:
        problems.append(f"{name}: no jobs")
    for job_id, job in jobs.items():
        if "runs-on" not in job and "uses" not in job:
            problems.append(f"{name}: job {job_id} has no `runs-on`")
        needs = job.get("needs", [])
        for needed in [needs] if isinstance(needs, str) else needs:
            if needed not in jobs:
                problems.append(f"{name}: job {job_id} needs unknown job {needed}")
        for step in job.get("steps", []):
            uses = step.get("uses")
            if uses and not uses.startswith("./") and not re.search(r"@(v?\d[\w.]*|[0-9a-f]{40})$", uses):
                problems.append(f"{name}: job {job_id} uses a floating action reference: {uses}")
            for target in re.findall(r"\bmake\s+([a-z][\w-]*)", step.get("run", "") or ""):
                if target not in make_targets:
                    problems.append(f"{name}: job {job_id} runs `make {target}`, which the Makefile lacks")
    return problems


def lint_gate(name: str, workflow: dict) -> list[str]:
    """Every other job must gate `ci-success`, or a red job could still merge."""
    jobs = workflow.get("jobs") or {}
    if GATE_JOB not in jobs:
        return []
    needs = jobs[GATE_JOB].get("needs", [])
    missing = sorted(set(jobs) - {GATE_JOB} - set(needs))
    return [f"{name}: job {job} is not in the {GATE_JOB} gate" for job in missing]


def lint_concurrency(name: str, workflow: dict) -> list[str]:
    """Cancel superseded PR runs, never cancel or skip main push validation."""
    problems = []
    triggers = workflow.get("on", workflow.get(True))
    trigger_map = triggers if isinstance(triggers, dict) else {}
    has_pr = "pull_request" in trigger_map or triggers == "pull_request" or (
        isinstance(triggers, list) and "pull_request" in triggers
    )
    has_push = "push" in trigger_map or triggers == "push" or (
        isinstance(triggers, list) and "push" in triggers
    )

    jobs = workflow.get("jobs") or {}
    if GATE_JOB in jobs:
        if not has_push:
            problems.append(f"{name}: workflow with {GATE_JOB} must trigger on push to main")
        else:
            push_cfg = trigger_map.get("push") or {}
            if isinstance(push_cfg, dict):
                branches = push_cfg.get("branches")
                if branches is not None and "main" not in branches:
                    problems.append(f"{name}: push trigger must include branch main")
                if push_cfg.get("paths") or push_cfg.get("paths-ignore"):
                    problems.append(f"{name}: push trigger must not path-filter main validation")

    concurrency = workflow.get("concurrency")
    if not isinstance(concurrency, dict) or not concurrency.get("group"):
        problems.append(f"{name}: missing top-level `concurrency.group`")
        return problems

    group = str(concurrency.get("group", ""))
    cancel = concurrency.get("cancel-in-progress")
    if cancel is None:
        problems.append(f"{name}: missing `concurrency.cancel-in-progress`")
        return problems

    pr_gated_cancel = isinstance(cancel, str) and bool(
        re.search(r"github\.event_name\s*==\s*['\"]pull_request['\"]", cancel)
    )
    if has_push:
        if cancel is True or (isinstance(cancel, str) and cancel.strip().lower() == "true"):
            problems.append(f"{name}: `concurrency.cancel-in-progress` must not cancel push runs on main")
        elif has_pr and not pr_gated_cancel:
            problems.append(
                f"{name}: `concurrency.cancel-in-progress` must cancel pull_request runs without cancelling push runs"
            )
        if not re.search(r"github\.(?:sha|run_id)\b", group):
            problems.append(
                f"{name}: `concurrency.group` must isolate push runs (e.g. via github.sha) so rapid merges on main are never cancelled"
            )
    elif has_pr and cancel is not True and not pr_gated_cancel:
        problems.append(f"{name}: pull_request workflow must enable `concurrency.cancel-in-progress`")
    return problems


def lint_path_filters(name: str, workflow: dict) -> list[str]:
    """The path filter must gate exactly the jobs ci_changes.py selects, and nothing else."""
    jobs = workflow.get("jobs") or {}
    if "changes" not in jobs:
        return []
    problems = []
    always = {"changes", GATE_JOB, "hermetic-guard"}
    gated = {job for job in jobs if job not in always}
    for job in sorted(gated - set(JOB_INPUTS)):
        problems.append(f"{name}: job {job} has no input paths in scripts/ci_changes.py JOB_INPUTS")
    for job in sorted(set(JOB_INPUTS) - gated):
        problems.append(f"{name}: scripts/ci_changes.py selects unknown job {job}")
    for job in sorted(gated & set(JOB_INPUTS)):
        needs = jobs[job].get("needs", [])
        condition = str(jobs[job].get("if", ""))
        if "changes" not in ([needs] if isinstance(needs, str) else needs):
            problems.append(f"{name}: job {job} must need the changes job")
        if f"needs.changes.outputs.run)['{job}']" not in condition:
            problems.append(f"{name}: job {job} must run `if` the path filter selects it")
    for job in sorted(always - {GATE_JOB} - {"changes"}):
        if job in jobs and jobs[job].get("if"):
            problems.append(f"{name}: job {job} must run on every change, not behind a condition")
    gate = jobs.get(GATE_JOB, {})
    if gate and str(gate.get("if", "")).strip() != "always()":
        problems.append(f"{name}: {GATE_JOB} must run with `if: always()` so skipped jobs cannot hide a failure")
    return problems


def make_targets_of(makefile: str) -> set[str]:
    return set(re.findall(r"^([a-z][\w-]*):", makefile, re.M))


def read_toolchains(root: Path) -> dict[str, str]:
    def match(path, pattern):
        result = re.search(pattern, (root / path).read_text(), re.M)
        if result is None:
            raise ValueError(f"Cannot derive a toolchain version from {path}")
        return result[1]

    go = match("backend/go.mod", r"^go (\d+\.\d+)(?:\.\d+)?$")
    python = match("ai/pyproject.toml", r'^requires-python\s*=\s*">=(\d+\.\d+)"$')
    locked_python = match("ai/uv.lock", r'^requires-python\s*=\s*">=(\d+\.\d+)"$')
    if python != locked_python:
        raise ValueError("ai/uv.lock and ai/pyproject.toml disagree on the Python floor")
    for path, pattern, version in (
        ("backend/Dockerfile", r"^FROM golang:(\d+\.\d+)", go),
        ("ai/Dockerfile", r"^FROM python:(\d+\.\d+)", python),
    ):
        if match(path, pattern) != version:
            raise ValueError(f"{path} does not use the source package's toolchain version {version}")

    # The private frontend package currently leaves engines unset. Its image
    # records the production Node major, and npm checks the locked engines in CI.
    package = json.loads((root / "frontend/package.json").read_text())
    node = match("frontend/Dockerfile", r"^FROM node:(\d+)")
    declared_node = re.fullmatch(r"(\d+)(?:\.x)?", package.get("engines", {}).get("node", ""))
    if declared_node and declared_node[1] != node:
        raise ValueError(f"frontend/package.json engines differs from Docker Node {node}")
    return {"go": go, "python": python, "node": node}


def lint_toolchains(name: str, workflow: dict, expected: dict[str, str]) -> list[str]:
    problems = []
    for job_id, job in workflow.get("jobs", {}).items():
        for step in job.get("steps", []):
            action = (step.get("uses") or "").partition("@")[0]
            prefix = "actions/setup-"
            if not action.startswith(prefix):
                continue
            language = action.removeprefix(prefix)
            if language not in expected:
                continue
            options = step.get("with", {})
            if language == "go":
                valid = options.get("go-version-file") == "backend/go.mod" and "go-version" not in options
                message = "Go setup must read backend/go.mod through go-version-file"
            else:
                valid = str(options.get(f"{language}-version", "")) == expected[language]
                message = f"{language} setup must use {expected[language]}"
            if not valid:
                problems.append(f"{name}: job {job_id}: {message}")
    return problems


def main() -> int:
    targets = make_targets_of((REPO_ROOT / "Makefile").read_text())
    problems = []
    try:
        toolchains = read_toolchains(REPO_ROOT)
    except ValueError as exc:
        print(f"Workflow toolchain lint failed: {exc}", file=sys.stderr)
        return 1
    files = sorted((REPO_ROOT / ".github" / "workflows").glob("*.y*ml"))
    if not files:
        problems.append("no workflows found")
    for path in files:
        workflow = yaml.safe_load(path.read_text())
        problems += lint_workflow(path.name, workflow, targets)
        problems += lint_gate(path.name, workflow)
        problems += lint_concurrency(path.name, workflow)
        problems += lint_path_filters(path.name, workflow)
        problems += lint_toolchains(path.name, workflow, toolchains)
    if problems:
        print("Workflow lint failed:", *problems, sep="\n  - ", file=sys.stderr)
        return 1
    print(f"{len(files)} workflows pass the lint.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
