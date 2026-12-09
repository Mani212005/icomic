#!/usr/bin/env python3
"""Decide whether the `ci-success` aggregate passes.

A job passes only when it succeeded. The one exception is a gated job that the `changes`
job deliberately skipped (`run` is false for it). A skipped job that was supposed to run, a
failed or cancelled job, or a failed `changes` job fails the gate, so a path filter can
never turn a red or missing check green.

Usage: ci_gate.py   (reads NEEDS, the `needs` context as JSON, and RUN, the `changes` job's
job-to-bool JSON, from the environment)
"""

from __future__ import annotations

import json
import os
import sys

CHANGES_JOB = "changes"


def evaluate(needs: dict, run: dict | None) -> list[str]:
    """Return one problem per job that stops the gate passing."""
    problems = []
    if needs.get(CHANGES_JOB, {}).get("result") != "success" or not isinstance(run, dict):
        return [f"{CHANGES_JOB}: path filter did not produce a result"]
    for job, info in sorted(needs.items()):
        if job == CHANGES_JOB:
            continue
        result = info.get("result")
        if result == "success":
            continue
        if result == "skipped" and run.get(job) is False:
            continue
        problems.append(f"{job}: result {result!r} (expected 'success')")
    for job in sorted(set(run) - set(needs)):
        problems.append(f"{job}: gated job is missing from the ci-success needs list")
    return problems


def main() -> int:
    try:
        needs = json.loads(os.environ.get("NEEDS", ""))
    except json.JSONDecodeError:
        print("NEEDS is not valid JSON", file=sys.stderr)
        return 1
    try:
        run = json.loads(os.environ.get("RUN", ""))
    except json.JSONDecodeError:
        run = None
    problems = evaluate(needs, run)
    for job, info in sorted(needs.items()):
        print(f"{job}: {info.get('result')}")
    if problems:
        print("CI run failed:", *problems, sep="\n  - ", file=sys.stderr)
        return 1
    print("All required CI jobs succeeded or were skipped by the path filter.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
