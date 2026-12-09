"""Hermetic tests for the workflow linter."""

from __future__ import annotations

import unittest

from check_workflows import lint_concurrency, lint_gate, lint_toolchains, lint_workflow, make_targets_of
from check_workflows import lint_path_filters

TARGETS = {"check", "test-e2e"}
GOOD = {
    True: {"push": None},
    "permissions": {"contents": "read"},
    "jobs": {
        "build": {"runs-on": "ubuntu-latest", "steps": [{"uses": "actions/checkout@v4"}]},
        "ci-success": {"runs-on": "ubuntu-latest", "needs": ["build"], "steps": []},
    },
}


def with_job(**job) -> dict:
    workflow = {**GOOD, "jobs": {**GOOD["jobs"]}}
    workflow["jobs"]["build"] = {"runs-on": "ubuntu-latest", **job}
    return workflow


class TestWorkflowLint(unittest.TestCase):
    def test_good_workflow_passes(self):
        self.assertEqual(lint_workflow("ci.yml", GOOD, TARGETS), [])
        self.assertEqual(lint_gate("ci.yml", GOOD), [])

    def test_unknown_need_is_reported(self):
        problems = lint_workflow("ci.yml", with_job(needs=["nope"]), TARGETS)
        self.assertEqual(problems, ["ci.yml: job build needs unknown job nope"])

    def test_floating_action_reference_is_reported(self):
        for floating in ("actions/checkout@main", "actions/checkout"):
            problems = lint_workflow("ci.yml", with_job(steps=[{"uses": floating}]), TARGETS)
            self.assertEqual(len(problems), 1, floating)
        pinned = with_job(steps=[{"uses": "actions/checkout@" + "a" * 40}])
        self.assertEqual(lint_workflow("ci.yml", pinned, TARGETS), [])

    def test_missing_make_target_is_reported(self):
        problems = lint_workflow("ci.yml", with_job(steps=[{"run": "make test-e2e\nmake gone"}]), TARGETS)
        self.assertEqual(problems, ["ci.yml: job build runs `make gone`, which the Makefile lacks"])

    def test_missing_permissions_trigger_and_runner_are_reported(self):
        workflow = {"jobs": {"build": {"steps": []}}}
        self.assertEqual(len(lint_workflow("ci.yml", workflow, TARGETS)), 3)

    def test_a_job_outside_the_gate_is_reported(self):
        workflow = {**GOOD, "jobs": {**GOOD["jobs"], "extra": {"runs-on": "ubuntu-latest"}}}
        self.assertEqual(lint_gate("ci.yml", workflow), ["ci.yml: job extra is not in the ci-success gate"])

    def test_make_targets_are_read_from_the_makefile(self):
        self.assertEqual(make_targets_of("all: check\n\ncheck: lint\n\t@true\n.PHONY: x\n"), {"all", "check"})

    def test_source_versions_are_applied_to_each_ci_environment(self):
        versions = {"go": "1.22", "python": "3.10", "node": "22"}
        steps = [
            {"uses": "actions/setup-go@v5", "with": {"go-version-file": "backend/go.mod"}},
            {"uses": "actions/setup-python@v5", "with": {"python-version": "3.10"}},
            {"uses": "actions/setup-node@v4", "with": {"node-version": "22"}},
        ]
        self.assertEqual(lint_toolchains("ci.yml", with_job(steps=steps), versions), [])
        steps[0]["with"] = {"go-version": "1.22"}
        steps[1]["with"] = {"python-version": "3.11"}
        steps[2]["with"] = {"node-version": "20"}
        errors = lint_toolchains("ci.yml", with_job(steps=steps), versions)
        self.assertEqual(len(errors), 3)
        self.assertIn("backend/go.mod", errors[0])
        self.assertIn("3.10", errors[1])
        self.assertIn("22", errors[2])

    def test_concurrency_cancels_pr_runs_and_never_cancels_main(self):
        good = {
            True: {"push": {"branches": ["main"]}, "pull_request": {"branches": ["main"]}},
            "concurrency": {
                "group": "${{ github.workflow }}-${{ github.event_name == 'pull_request' && github.ref || github.sha }}",
                "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
            },
            "jobs": GOOD["jobs"],
        }
        self.assertEqual(lint_concurrency("ci.yml", good), [])

        cancels_main = {
            **good,
            "concurrency": {
                "group": "${{ github.workflow }}-${{ github.ref }}",
                "cancel-in-progress": True,
            },
        }
        errors = lint_concurrency("ci.yml", cancels_main)
        self.assertEqual(len(errors), 2)
        self.assertIn("must not cancel push runs", errors[0])
        self.assertIn("must isolate push runs", errors[1])

        path_filtered_main = {
            **good,
            True: {"push": {"branches": ["main"], "paths": ["backend/**"]}, "pull_request": {"branches": ["main"]}},
        }
        self.assertEqual(
            lint_concurrency("ci.yml", path_filtered_main),
            ["ci.yml: push trigger must not path-filter main validation"],
        )

        no_push = {
            **good,
            True: {"pull_request": {"branches": ["main"]}},
        }
        self.assertEqual(
            lint_concurrency("ci.yml", no_push),
            ["ci.yml: workflow with ci-success must trigger on push to main"],
        )


    def test_path_filter_gates_exactly_the_selected_jobs(self):
        from ci_changes import JOB_INPUTS

        def gated(job):
            return {
                "runs-on": "ubuntu-latest",
                "needs": "changes",
                "if": "${{ fromJSON(needs.changes.outputs.run)['%s'] }}" % job,
            }

        jobs = {job: gated(job) for job in JOB_INPUTS}
        jobs |= {
            "changes": {"runs-on": "ubuntu-latest"},
            "hermetic-guard": {"runs-on": "ubuntu-latest"},
            "ci-success": {"runs-on": "ubuntu-latest", "if": "always()", "needs": list(jobs)},
        }
        self.assertEqual(lint_path_filters("ci.yml", {"jobs": jobs}), [])

        ungated = dict(jobs, backend={"runs-on": "ubuntu-latest"})
        errors = lint_path_filters("ci.yml", {"jobs": ungated})
        self.assertEqual(len(errors), 2)
        self.assertIn("backend must need the changes job", errors[0])

        unknown = dict(jobs, extra={"runs-on": "ubuntu-latest"})
        self.assertIn("extra has no input paths", lint_path_filters("ci.yml", {"jobs": unknown})[0])

        conditional_guard = dict(jobs, **{"hermetic-guard": {"runs-on": "ubuntu-latest", "if": "false"}})
        self.assertIn("must run on every change", lint_path_filters("ci.yml", {"jobs": conditional_guard})[0])

        weak_gate = dict(jobs, **{"ci-success": {"runs-on": "ubuntu-latest", "needs": []}})
        self.assertIn("if: always()", lint_path_filters("ci.yml", {"jobs": weak_gate})[0])

        self.assertEqual(lint_path_filters("other.yml", {"jobs": {"a": {"runs-on": "x"}}}), [])


if __name__ == "__main__":
    unittest.main()
