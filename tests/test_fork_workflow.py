"""Scheduling contract of the reusable fork workflow.

A build job holds a runner queue slot (macOS can wait unassigned for a long
time), so a red merged-tree check must settle the run before any build is
scheduled; otherwise the caller's non-cancelling concurrency group stays held.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/fork.yml"
STATUS_FUNCTIONS = re.compile(r"\b(always|failure|cancelled|success)\(\)")


def needs_of(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def is_scheduled(jobs: dict, name: str, results: dict[str, str]) -> bool:
    """GitHub's rule for a job without a status function: every need succeeded."""
    condition = str(jobs[name].get("if", ""))
    if STATUS_FUNCTIONS.search(condition):
        raise AssertionError(
            f"{name} overrides the default success-only gate: {condition}"
        )
    return all(results.get(need) == "success" for need in needs_of(jobs[name]))


class ForkWorkflowSchedulingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]

    def test_unsuccessful_check_schedules_no_build(self) -> None:
        for outcome in ("failure", "cancelled", "skipped"):
            with self.subTest(check=outcome):
                results = {"plan": "success", "check": outcome}
                self.assertFalse(is_scheduled(self.jobs, "build", results))

    def test_successful_check_schedules_build(self) -> None:
        results = {"plan": "success", "check": "success"}
        self.assertTrue(is_scheduled(self.jobs, "build", results))


if __name__ == "__main__":
    unittest.main()
