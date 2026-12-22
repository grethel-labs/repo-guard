"""Server and runner together: real HTTP between them, a real git server, Renovate and
the sandbox faked."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from fakes import FakeClock, FakeOsv, FakePlatform
from git_server import TOKEN, USERNAME, GitServer
from open_cage import OpenCage
from repo_guard.domain import AgentRole, ChangeState, JobKind, PlatformKind
from repo_guard.platforms.base import Credential
from repo_guard.runner.client import ServerClient
from repo_guard.runner.jobs import NO_CHECKS, Tools
from repo_guard.runner.main import Runner
from repo_guard.runner.sandbox import CommandResult
from repo_guard.secretbox import SecretBox, new_token, token_hash
from repo_guard.server.app import create_app
from repo_guard.server.state import AppState, Settings
from repo_guard.store import Store
from scripted_model import ScriptedModel, calls, says
from test_checks import FakeSandbox

FIXTURES = Path(__file__).parent / "fixtures"
BRANCH = "repo-guard/lodash-4.x"
APPROVE = {"decision": "approve", "summary": "Fine.", "findings": []}
PACKAGE = (
    '{"name": "demo", "scripts": {"test": "node --test"}, "dependencies": {"lodash": "4.18.1"}}\n'
)


class Lab:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.git = GitServer(tmp_path / "git-server")
        self.git.create(
            "demo",
            {
                "index.js": "module.exports = require('lodash').chunk;\n",
                "package.json": PACKAGE.replace("4.18.1", "4.17.20"),
                ".forgejo/workflows/ci.yml": "on: push\n",
            },
        )
        self.clock = FakeClock()
        self.store = Store(":memory:", self.clock)
        self.platform = FakePlatform()
        self.platform.clone_url = self.git.url("demo")
        self.platform.git_credential = Credential(USERNAME, TOKEN)
        self.platform.branch_head = lambda branch: self.git.head("demo", branch)
        self.model = ScriptedModel()
        self.state = AppState(
            self.store,
            SecretBox.from_file(tmp_path / "key"),
            self.clock,
            platforms=self.platform,
            models=lambda *_a, **_k: self.model,
            osv=FakeOsv(),
        )
        connection = self.store.create_connection(
            "forge", PlatformKind.FORGEJO, "https://git.example", "token"
        )
        self.state.set_connection_secret(connection, TOKEN)
        self.repo = self.store.create_repository(connection, "guard/demo")
        self.store.update_repository(self.repo, policy={"require_ci": "never"})
        model = self.store.create_model("gateway", "openai", "https://gw/v1", "qwen-4")
        self.state.save_settings(Settings(roles=dict.fromkeys(AgentRole, model)))
        self.app = create_app(self.state, tick_seconds=0, static_dir=tmp_path / "none")
        token = new_token("rgr")
        self.store.create_runner("local", token_hash(token))
        self.client = ServerClient(
            "http://rg.test", token, transport=httpx.ASGITransport(app=self.app)
        )
        self.sandbox = FakeSandbox()
        self.seen = tmp_path / "renovate-seen.jsonl"
        monkeypatch.setenv("FAKE_RENOVATE_SEEN", str(self.seen))
        monkeypatch.setenv(
            "FAKE_RENOVATE_REPORT", str(FIXTURES / "renovate" / "update-report.json")
        )
        self.runner = Runner(
            self.client,
            tmp_path / "work",
            Tools(
                cage=OpenCage(Path("relay")),
                renovate=[sys.executable, str(FIXTURES / "bin" / "fake_renovate.py")],
                sandbox=lambda: self.sandbox,
                sbom=None,
                model=self.client.model,
            ),
        )

    async def run(self, kind: JobKind) -> None:
        queued = [job.kind for job in self.store.active_jobs(repository_id=self.repo)]
        # A revert goes first, whatever else waits.
        first = JobKind.REVERT if JobKind.REVERT in queued else queued[0]
        assert first is kind, queued
        assert await self.runner.run_once() is True

    def renovate_runs(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.seen.read_text().splitlines()]

    def log_of(self, kind: JobKind) -> str:
        return next(job.log for job in self.store.jobs() if job.kind is kind)


@pytest.fixture
async def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Lab]:
    # The fake Renovate is told where to write through the environment it inherits.
    made = Lab(tmp_path, monkeypatch)
    real = os.environ.copy()

    async def passthrough(*arguments: Any, **options: Any) -> Any:
        options["env"] = {**real, **options.get("env", {})}
        return await original(*arguments, **options)

    import asyncio

    original = asyncio.create_subprocess_exec
    monkeypatch.setattr("repo_guard.runner.cage.asyncio.create_subprocess_exec", passthrough)
    yield made
    await made.client.aclose()
    made.git.stop()
    made.store.close()


async def test_from_scan_to_merge_with_tests_written_by_the_agent(lab: Lab) -> None:
    await lab.app.state.pipeline.tick()
    assert await lab.runner.run_once() is True  # the scan

    repository = lab.store.repository(lab.repo)
    assert repository is not None
    assert repository.has_ci is True
    assert repository.last_error == ""  # the missing tool is a note, not an error
    scans = [
        event.text for event in lab.store.events(repository_id=lab.repo) if event.kind == "scan"
    ]
    assert any("no SBOM tool on this runner" in text for text in scans)
    assert [package.name for package in lab.store.packages(lab.repo)] == ["lodash"]

    # Renovate would now push its branch and open the pull request.
    lab.git.commit("demo", BRANCH, {"package.json": PACKAGE}, "Update dependency lodash")
    first = lab.git.head("demo", BRANCH)
    lab.platform.open_pull(1, BRANCH, first, "Update dependency lodash to v4.18.1")
    await lab.run(JobKind.UPDATE)

    runs = lab.renovate_runs()
    assert [run["config"].get("dryRun") for run in runs] == ["lookup", None]
    assert {run["token"] for run in runs} == {TOKEN}
    assert TOKEN not in lab.log_of(JobKind.UPDATE)
    assert "INFO: using token ***" in lab.log_of(JobKind.UPDATE)

    lab.model._replies.extend(
        [
            calls(("read_file", {"path": "index.js"})),
            calls(
                ("write_file", {"path": "index.js", "content": "module.exports = 0;\n"}),
                (
                    "write_file",
                    {"path": "test/chunk.test.js", "content": "// chunk still chunks\n"},
                ),
            ),
            calls(("run_checks", {})),
            says("Added a test for chunk, the one lodash function this code uses."),
            calls(("verdict", APPROVE)),
            calls(("verdict", APPROVE)),
            calls(("verdict", APPROVE)),
        ]
    )
    await lab.run(JobKind.AGENT)

    second = lab.git.head("demo", BRANCH)
    assert second != first
    assert lab.git.changed("demo", BRANCH) == ["test/chunk.test.js"]
    assert lab.git.show("demo", BRANCH, "index.js") == "module.exports = require('lodash').chunk;"
    author, subject = lab.git.log("demo", BRANCH)[0].split("|")
    assert author == "repo-guard agent <repo-guard-agent@users.noreply.invalid>"
    assert subject == "test: cover the update of lodash"
    # The tester's attempt to change product code was refused by the tool.
    assert lab.model.results(2)[0] == ("index.js: the tester may only write test files.", True)
    # Two test runs: the one the agent asked for and the one that decided.
    assert [command for command, _ in lab.sandbox.commands] == [
        "npm install --ignore-scripts",
        "npm rebuild",
        "npm test",
    ] * 2
    assert "written-by-tests" not in lab.git.changed("demo", BRANCH)

    # The platform would now show the pushed commit as the head of the pull request.
    change = lab.store.change_by_number(lab.repo, 1)
    assert change is not None
    assert (change.head_sha, change.tester_done, change.agent_commits) == (second, True, True)
    assert change.state is ChangeState.MERGED
    assert lab.platform.merged == [(1, second, "squash")]
    assert not list((lab.tmp_path / "work").glob("job-*"))
    log = lab.log_of(JobKind.AGENT)
    assert "tester: write_file(path=test/chunk.test.js" in log
    assert "own tests in docker.io/library/node:24" in log
    assert TOKEN not in log


async def test_failing_tests_go_to_the_fixer_whose_commit_is_tested_again(lab: Lab) -> None:
    lab.store.update_repository(lab.repo, policy={"require_ci": "never", "write_tests": False})
    await lab.app.state.pipeline.tick()
    await lab.run(JobKind.SCAN)
    lab.git.commit("demo", BRANCH, {"package.json": PACKAGE}, "Update dependency lodash")
    first = lab.git.head("demo", BRANCH)
    lab.platform.open_pull(1, BRANCH, first, "Update dependency lodash to v4.18.1")
    await lab.run(JobKind.UPDATE)

    lab.sandbox.results["npm test"] = CommandResult(1, "TypeError: chunk is not a function")
    await lab.run(JobKind.VERIFY)

    change = lab.store.change_by_number(lab.repo, 1)
    assert change is not None
    assert change.reason == "an agent repairs after own tests, round 1 of 3"

    del lab.sandbox.results["npm test"]
    lab.model._replies.extend(
        [
            calls(("replace_in_file", {"path": "index.js", "old": ".chunk", "new": ".chunk2"})),
            says("lodash renamed chunk; the code now calls the new name."),
            calls(("verdict", APPROVE)),
            calls(("verdict", APPROVE)),
            calls(("verdict", APPROVE)),
        ]
    )
    await lab.run(JobKind.AGENT)

    fixer_task = lab.model.requests[0].messages[0].text
    assert "What went wrong: own tests" in fixer_task
    assert "TypeError: chunk is not a function" in fixer_task
    assert lab.git.log("demo", BRANCH, "%s")[0] == "fix: adapt to lodash"
    assert lab.git.show("demo", BRANCH, "index.js") == "module.exports = require('lodash').chunk2;"
    assert lab.platform.merged == [(1, lab.git.head("demo", BRANCH), "squash")]


async def test_a_branch_that_moved_is_not_tested_under_the_old_name(lab: Lab) -> None:
    lab.store.update_repository(
        lab.repo, policy={"require_ci": "never", "write_tests": False, "review": "none"}
    )
    await lab.app.state.pipeline.tick()
    await lab.run(JobKind.SCAN)
    lab.git.commit("demo", BRANCH, {"package.json": PACKAGE}, "Update dependency lodash")
    lab.platform.branch_head = None
    lab.platform.open_pull(1, BRANCH, "0" * 40, "Update dependency lodash to v4.18.1")
    await lab.run(JobKind.UPDATE)

    await lab.run(JobKind.VERIFY)

    # The runner found another commit than the one it was asked to test: no result.
    assert lab.sandbox.commands == []
    assert lab.platform.merged == []
    change = lab.store.change_by_number(lab.repo, 1)
    assert change is not None
    assert lab.store.facts(change.id, "0" * 40).keys() <= {"comment"}


async def test_a_repository_nobody_knows_how_to_test_is_not_passed(lab: Lab) -> None:
    lab.git.create("plain", {"README.md": "docs only\n"})
    lab.platform.clone_url = lab.git.url("plain")
    lab.platform.branch_head = lambda branch: lab.git.head("plain", branch)
    lab.store.update_repository(
        lab.repo, policy={"require_ci": "never", "write_tests": False, "review": "none"}
    )
    await lab.app.state.pipeline.tick()
    await lab.run(JobKind.SCAN)
    lab.git.commit("plain", BRANCH, {"README.md": "x\n"}, "Update")
    lab.platform.open_pull(1, BRANCH, lab.git.head("plain", BRANCH))
    await lab.run(JobKind.UPDATE)

    await lab.run(JobKind.VERIFY)

    change = lab.store.change_by_number(lab.repo, 1)
    assert change is not None
    assert change.state is ChangeState.NEEDS_HUMAN
    assert NO_CHECKS in change.reason
    assert lab.platform.merged == []


async def test_a_crashing_renovate_is_a_failed_scan_with_its_last_words(lab: Lab) -> None:
    connection = lab.store.connections()[0].id
    broken = lab.store.create_repository(connection, "guard/broken")
    lab.store.update_repository(lab.repo, enabled=False)
    await lab.app.state.pipeline.tick()

    assert await lab.runner.run_once() is True

    repository = lab.store.repository(broken)
    assert repository is not None
    assert "left no report" in repository.last_error
    assert "repository guard/broken finished" in repository.last_error
    assert TOKEN not in repository.last_error
    assert await lab.runner.run_once() is False


async def test_a_failing_pipeline_after_the_merge_ends_in_a_pushed_revert(lab: Lab) -> None:
    lab.store.update_repository(
        lab.repo, policy={"require_ci": "never", "write_tests": False, "review": "none"}
    )
    await lab.app.state.pipeline.tick()
    await lab.run(JobKind.SCAN)
    lab.git.commit("demo", BRANCH, {"package.json": PACKAGE}, "Update dependency lodash")
    lab.platform.open_pull(1, BRANCH, lab.git.head("demo", BRANCH), "Update lodash")
    await lab.run(JobKind.UPDATE)
    await lab.run(JobKind.VERIFY)
    assert len(lab.platform.merged) == 1

    # The platform's squash merge, made here by hand, and a pipeline that fails on it.
    merged = lab.git.commit("demo", "main", {"package.json": PACKAGE}, "Update lodash (#1)")
    change = lab.store.change_by_number(lab.repo, 1)
    assert change is not None
    lab.store.update_change(change.id, merge_sha=merged)
    lab.platform.set_ci(merged, "failure")
    lab.clock.advance(minutes=6)
    await lab.app.state.pipeline.tick()
    await lab.run(JobKind.REVERT)

    assert "4.17.20" in lab.git.show("demo", "repo-guard/revert-1", "package.json")
    assert lab.platform.created[0][:2] == ("repo-guard/revert-1", "main")
    change = lab.store.change_by_number(lab.repo, 1)
    assert change is not None
    assert change.state is ChangeState.REVERT_PROPOSED
