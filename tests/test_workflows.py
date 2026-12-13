"""The release tests its commit once and waits for both read-only jobs."""

from pathlib import Path
from typing import Any

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def workflow(name: str) -> dict[str, Any]:
    result: dict[str, Any] = yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)
    return result


def test_main_runs_ci_once_before_the_image_is_published() -> None:
    ci = workflow("ci.yml")
    assert set(ci["on"]) == {"pull_request", "merge_group", "workflow_call"}
    jobs = workflow("release.yml")["jobs"]
    assert jobs["checks"]["uses"] == "./.github/workflows/ci.yml"
    assert jobs["plan"]["uses"] == "./.github/workflows/release-plan.yml"
    assert "needs" not in jobs["plan"]
    assert set(jobs["image"]["needs"]) == {"checks", "plan"}
    assert "image" in jobs["publish"]["needs"]


def test_reusable_checks_have_no_write_access() -> None:
    for name in ("checks.yml", "playwright.yml", "release-plan.yml"):
        shared = workflow(name)
        assert set(shared["on"]) == {"workflow_call"}
        assert set(shared["permissions"].values()) == {"read"}
        for job in shared["jobs"].values():
            assert "permissions" not in job
            assert job["steps"][0]["with"]["persist-credentials"] == "false"
