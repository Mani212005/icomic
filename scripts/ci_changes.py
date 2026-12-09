#!/usr/bin/env python3
"""Decide which gated CI jobs a pull request must run, from the files it changes.

Every gated job in .github/workflows/ci.yml declares the paths it can read in JOB_INPUTS
below. A pull request runs a job when a changed file matches one of those inputs. Anything
this script cannot place runs everything, so a new directory, a renamed file, a failed
`git diff` or a non-PR event can never silently skip a check that guards behaviour:

- pushes to main and any non-pull_request event run every job;
- shared tooling (workflows, Makefile, scripts) runs every job;
- a changed path that matches no declared input and is not listed as inert runs every job.

`hermetic-guard` and `ci-success` are not gated: they run on every change.

Usage: ci_changes.py [--event NAME] [--base REF]  (prints one JSON object of job -> bool)
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import subprocess
import sys

# Entries ending in "/" match a directory prefix, a "*" glob matches a file name anywhere in
# the tree (case-insensitive), anything else is an exact path.
SHARED = (".github/", "Makefile", "scripts/", ".gitignore")

# Files that no gated job reads. Anything not listed here and not in JOB_INPUTS runs all jobs.
INERT = ("AGENTS.md",)

# The deployment-default test walks the whole repo for compose files and env templates.
REPO_WALK = ("*compose*.yml", "*compose*.yaml", "*env*.example", "*env*.sample", "*env*.template", "*env*.dist")

# Pieces of the frontend that the Python lettering and PDF code read at test and run time.
FRONTEND_FOR_PDF = (
    "frontend/src/lib/design/theme.css",
    "frontend/src/lib/lettering/",
    "frontend/static/fonts/",
)

JOB_INPUTS: dict[str, tuple[str, ...]] = {
    "service-images": ("backend/", "ai/"),
    "contracts": ("contracts/", "backend/", "ai/", "deploy/", "tests/"),
    "compose": ("deploy/", "ai/Dockerfile", "backend/Dockerfile", *REPO_WALK),
    "contract-models": (
        "contracts/",
        "backend/gen/",
        "backend/oapi-codegen.yaml",
        "ai/app/gen/",
        "ai/datamodel-codegen-overrides.json",
    ),
    "database": ("deploy/", "contracts/", "backend/internal/db/", "backend/cmd/migrate/"),
    "backend-realdb": ("backend/", "deploy/"),
    "backend": ("backend/", "ai/", "deploy/", "contracts/"),
    "ai-service": ("ai/", "contracts/", "deploy/", "tests/", *FRONTEND_FOR_PDF, *REPO_WALK),
    "frontend": (
        "frontend/",
        "docs/assets/",
        "README.md",
        "ai/tests/fixtures/lettering/",
        "ai/app/services/pdf.py",
        "backend/internal/api/request_limits.go",
    ),
    "e2e": ("backend/", "ai/", "deploy/", "contracts/", "tests/", *FRONTEND_FOR_PDF),
}


def matches(path: str, pattern: str) -> bool:
    if pattern.startswith("*"):
        return fnmatch.fnmatch(os.path.basename(path).lower(), pattern.lower())
    if pattern.endswith("/"):
        return path.startswith(pattern)
    return path == pattern


def matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    return any(matches(path, pattern) for pattern in patterns)


def select_jobs(changed: list[str] | None) -> dict[str, bool]:
    """Map every gated job to whether it must run; None means the change set is unknown."""
    if changed is None or not changed:
        return dict.fromkeys(JOB_INPUTS, True)
    selected = dict.fromkeys(JOB_INPUTS, False)
    for path in changed:
        if matches_any(path, SHARED):
            return dict.fromkeys(JOB_INPUTS, True)
        placed = matches_any(path, INERT)
        for job, inputs in JOB_INPUTS.items():
            if matches_any(path, inputs):
                selected[job] = True
                placed = True
        if not placed:
            return dict.fromkeys(JOB_INPUTS, True)
    return selected


def changed_files(base: str) -> list[str] | None:
    """Files the pull request changes against `base`; None if git cannot say."""
    result = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"git diff failed, running every job: {result.stderr.strip()}", file=sys.stderr)
        return None
    return [path for path in result.stdout.split("\0") if path]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--base", default="HEAD^1", help="merge-commit parent holding the base branch")
    args = parser.parse_args()
    changed = changed_files(args.base) if args.event == "pull_request" else None
    jobs = select_jobs(changed)
    print(json.dumps(jobs, separators=(",", ":")))
    print(f"event={args.event or 'unknown'} changed={len(changed) if changed is not None else 'unknown'}", file=sys.stderr)
    for job, run in jobs.items():
        print(f"  {'run ' if run else 'skip'} {job}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
