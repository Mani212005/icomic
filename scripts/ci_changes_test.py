#!/usr/bin/env python3
"""Hermetic tests for the CI path filter and the ci-success gate."""

from __future__ import annotations

import unittest

from ci_changes import JOB_INPUTS, select_jobs
from ci_gate import evaluate

ALL = set(JOB_INPUTS)


def running(*paths: str) -> set[str]:
    return {job for job, run in select_jobs(list(paths)).items() if run}


class TestSelectJobs(unittest.TestCase):
    def test_unknown_or_missing_change_set_runs_everything(self):
        self.assertEqual(running(), ALL)
        self.assertEqual({j for j, r in select_jobs(None).items() if r}, ALL)
        self.assertEqual(running("brand-new-dir/file.txt"), ALL)
        self.assertEqual(running("frontend/src/App.svelte", "brand-new-dir/file.txt"), ALL)

    def test_shared_tooling_runs_everything(self):
        for path in (".github/workflows/ci.yml", "Makefile", "scripts/check_hermetic.py", ".gitignore"):
            self.assertEqual(running(path), ALL, path)
        self.assertEqual(running("frontend/src/App.svelte", "scripts/loopback_only.sh"), ALL)

    def test_inert_files_run_no_gated_job(self):
        self.assertEqual(running("AGENTS.md"), set())

    def test_every_gated_job_reacts_to_its_own_inputs(self):
        for job, inputs in JOB_INPUTS.items():
            for pattern in inputs:
                path = pattern if not pattern.endswith("/") else pattern + "file.txt"
                if pattern.startswith("*"):
                    path = "deploy/" + pattern.replace("*", "x")
                self.assertIn(job, running(path), f"{job} must run for {path}")

    def test_backend_only_change_skips_ai_service_and_compose(self):
        jobs = running("backend/internal/api/handler.go")
        self.assertNotIn("ai-service", jobs)
        self.assertNotIn("compose", jobs)
        self.assertNotIn("contract-models", jobs)
        self.assertIn("backend", jobs)
        self.assertIn("backend-realdb", jobs)
        self.assertIn("e2e", jobs)

    def test_frontend_only_change_runs_only_the_frontend(self):
        self.assertEqual(running("frontend/src/lib/editor/ComicEditor.svelte"), {"frontend"})
        self.assertEqual(running("docs/assets/brand/mark.svg"), {"frontend"})
        self.assertEqual(running("README.md"), {"frontend"})

    def test_frontend_files_the_python_side_reads_still_run_it(self):
        for path in (
            "frontend/static/fonts/Anime-Ace.woff2",
            "frontend/src/lib/design/theme.css",
            "frontend/src/lib/lettering/geometry.js",
        ):
            jobs = running(path)
            self.assertTrue({"frontend", "ai-service", "e2e"} <= jobs, path)

    def test_deployment_templates_anywhere_run_the_repo_walking_test(self):
        for path in ("docker-compose.override.yml", "ops/.env.example", "frontend/compose.yaml"):
            self.assertIn("ai-service", running(path), path)

    def test_ai_change_does_not_skip_what_reads_ai(self):
        jobs = running("ai/app/services/pdf.py")
        self.assertTrue({"ai-service", "backend", "e2e", "service-images", "frontend"} <= jobs)

    def test_contract_change_runs_everything_that_reads_the_spec(self):
        jobs = running("contracts/openapi/ai-service.yaml")
        self.assertTrue({"contracts", "contract-models", "backend", "ai-service", "e2e", "database"} <= jobs)
        self.assertNotIn("frontend", jobs)


class TestGate(unittest.TestCase):
    def needs(self, **results: str) -> dict:
        base = {"changes": {"result": "success"}, "hermetic-guard": {"result": "success"}}
        base.update({job: {"result": result} for job, result in results.items()})
        return base

    def test_all_green_passes(self):
        run = {"backend": True, "frontend": True}
        self.assertEqual(evaluate(self.needs(backend="success", frontend="success"), run), [])

    def test_skipped_job_passes_only_when_the_filter_skipped_it(self):
        needs = self.needs(backend="skipped", frontend="success")
        self.assertEqual(evaluate(needs, {"backend": False, "frontend": True}), [])
        self.assertEqual(
            evaluate(needs, {"backend": True, "frontend": True}),
            ["backend: result 'skipped' (expected 'success')"],
        )

    def test_failed_cancelled_or_ungated_skipped_jobs_fail(self):
        run = {"backend": False}
        for result in ("failure", "cancelled"):
            self.assertEqual(len(evaluate(self.needs(backend=result), run)), 1, result)
        self.assertEqual(len(evaluate(self.needs(**{"hermetic-guard": "skipped"}), {})), 1)

    def test_broken_path_filter_fails_closed(self):
        needs = self.needs(backend="skipped")
        needs["changes"] = {"result": "failure"}
        self.assertEqual(len(evaluate(needs, {"backend": False})), 1)
        self.assertEqual(len(evaluate(self.needs(backend="success"), None)), 1)

    def test_gated_job_dropped_from_needs_fails(self):
        problems = evaluate(self.needs(backend="success"), {"backend": True, "frontend": True})
        self.assertEqual(len(problems), 1)
        self.assertIn("frontend", problems[0])


if __name__ == "__main__":
    unittest.main()
